"""Async Streamable HTTP MCP client for Silpo MCP (https://mcp.silpo.ua/mcp) with OAuth 2.1 auto-refresh."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import time
import urllib.parse
from typing import Any

import aiohttp


class SilpoMcpClient:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        seed_path: str = "/config/silpo_auth.json",
        runtime_path: str = "/data/silpo_tokens.json",
    ) -> None:
        self.session = session
        self.seed_path = seed_path
        self.runtime_path = runtime_path
        self.auth: dict[str, Any] = {}
        self.enabled = False
        self._lock = asyncio.Lock()
        self._mcp_session_id: str | None = None
        self._req_id = 1
        self._tools_cache: list[dict[str, Any]] | None = None

    def load(self) -> bool:
        path = self.runtime_path if os.path.isfile(self.runtime_path) else self.seed_path
        if not os.path.isfile(path):
            print("LUMEN_SILPO disabled: silpo_auth.json not found", flush=True)
            return False
        # If seed is newer than runtime (e.g. re-authenticated), refresh runtime from seed
        if os.path.isfile(self.seed_path) and os.path.isfile(self.runtime_path):
            if os.path.getmtime(self.seed_path) > os.path.getmtime(self.runtime_path):
                shutil.copy2(self.seed_path, self.runtime_path)
                os.chmod(self.runtime_path, 0o600)
                path = self.runtime_path
        elif not os.path.isfile(self.runtime_path) and os.path.isfile(self.seed_path):
            os.makedirs(os.path.dirname(self.runtime_path), exist_ok=True)
            shutil.copy2(self.seed_path, self.runtime_path)
            os.chmod(self.runtime_path, 0o600)
            path = self.runtime_path

        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict) or not data.get("access_token"):
            return False
        self.auth = data
        self.enabled = True
        print("LUMEN_SILPO MCP client enabled", flush=True)
        return True

    def _save_tokens(self) -> None:
        tmp = self.runtime_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.auth, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.runtime_path)

    async def _refresh_token(self) -> None:
        refresh_tok = str(self.auth.get("refresh_token") or "")
        token_ep = str(self.auth.get("token_endpoint") or "https://mcp.silpo.ua/token")
        client_id = str(self.auth.get("client_id") or "")
        client_secret = str(self.auth.get("client_secret") or "")
        method = str(self.auth.get("token_endpoint_auth_method") or "none")
        if not refresh_tok or not client_id:
            raise RuntimeError("Silpo refresh_token unavailable; run tools/silpo_auth.py")

        form: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_tok,
            "client_id": client_id,
            "resource": str(self.auth.get("mcp_url") or "https://mcp.silpo.ua/mcp"),
        }
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
        if client_secret:
            if method == "client_secret_basic":
                b64 = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
                headers["Authorization"] = f"Basic {b64}"
            else:
                form["client_secret"] = client_secret

        async with self.session.post(
            token_ep,
            data=urllib.parse.urlencode(form),
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            raw = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"Silpo token refresh HTTP {resp.status}: {raw[:200]}")
            tok = json.loads(raw)
        self.auth["access_token"] = tok["access_token"]
        if tok.get("refresh_token"):
            self.auth["refresh_token"] = tok["refresh_token"]
        self.auth["expires_at"] = int(time.time()) + int(tok.get("expires_in") or 3600)
        self._save_tokens()
        print("LUMEN_SILPO token refreshed", flush=True)

    async def _ensure_valid_token(self) -> str:
        if time.time() >= float(self.auth.get("expires_at") or 0) - 60:
            await self._refresh_token()
        return str(self.auth["access_token"])

    @staticmethod
    def _parse_mcp_body(content_type: str, raw: str) -> dict[str, Any]:
        if "text/event-stream" in content_type.lower():
            # Extract last JSON-RPC data line from SSE stream
            last_obj: dict[str, Any] | None = None
            for line in raw.splitlines():
                if line.startswith("data:"):
                    chunk = line[5:].strip()
                    if chunk:
                        try:
                            obj = json.loads(chunk)
                            if isinstance(obj, dict):
                                last_obj = obj
                        except json.JSONDecodeError:
                            pass
            if last_obj is not None:
                return last_obj
            raise RuntimeError("Empty SSE response from Silpo MCP")
        return json.loads(raw)

    async def _rpc(self, method: str, params: dict[str, Any] | None = None, retry_auth: bool = True) -> Any:
        token = await self._ensure_valid_token()
        url = str(self.auth.get("mcp_url") or "https://mcp.silpo.ua/mcp")
        req_id = self._req_id
        self._req_id += 1
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            body["params"] = params
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._mcp_session_id:
            headers["Mcp-Session-Id"] = self._mcp_session_id

        async with self.session.post(url, json=body, headers=headers, timeout=aiohttp.ClientTimeout(total=25)) as resp:
            if resp.status == 401 and retry_auth:
                await self._refresh_token()
                self._mcp_session_id = None
                return await self._rpc(method, params, retry_auth=False)
            sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
            if sid:
                self._mcp_session_id = sid
            raw = await resp.text()
            if resp.status < 200 or resp.status >= 300:
                raise RuntimeError(f"Silpo MCP HTTP {resp.status}: {raw[:200]}")
            if not raw.strip():
                return {}
            parsed = self._parse_mcp_body(resp.headers.get("Content-Type", ""), raw)
            if "error" in parsed:
                err = parsed["error"]
                raise RuntimeError(f"Silpo MCP error {err.get('code')}: {err.get('message')}")
            return parsed.get("result")

    async def _ensure_initialized(self) -> None:
        if self._mcp_session_id is not None:
            return
        await self._rpc("initialize", {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "lumen-gemini", "version": "1.2.0"},
        })

    async def list_tools(self, query: str = "") -> dict[str, Any]:
        async with self._lock:
            if not self.enabled:
                return {"error": "Silpo MCP не підключений"}
            if self._tools_cache is None:
                await self._ensure_initialized()
                res = await self._rpc("tools/list", {})
                self._tools_cache = list((res or {}).get("tools") or [])
            q = query.strip().lower()
            out = []
            for t in self._tools_cache:
                name = str(t.get("name") or "")
                desc = str(t.get("description") or "")
                if q and q not in f"{name} {desc}".lower():
                    continue
                schema = t.get("inputSchema") or {}
                props = list((schema.get("properties") or {}).keys())
                req = list(schema.get("required") or [])
                out.append({
                    "name": name,
                    "description": desc[:220],
                    "params": props,
                    "required": req,
                })
            return {"count": len(out), "tools": out}

    async def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> Any:
        async with self._lock:
            if not self.enabled:
                return {"error": "Silpo MCP не підключений"}
            await self._ensure_initialized()
            res = await self._rpc("tools/call", {
                "name": tool_name,
                "arguments": arguments if isinstance(arguments, dict) else {},
            })
            # Extract compact text/structured content for Gemini
            if isinstance(res, dict):
                if "structuredContent" in res:
                    sc = res["structuredContent"]
                    if tool_name in ("silpo_get_my_offline_orders", "silpo_get_my_online_orders") and isinstance(sc, dict):
                        compact_orders = []
                        for o in (sc.get("orders") or [])[:10]:
                            if not isinstance(o, dict):
                                continue
                            prods = [
                                {
                                    "name": p.get("name"),
                                    "qty": p.get("quantity"),
                                    "unit": p.get("unit"),
                                    "price": p.get("price"),
                                }
                                for p in (o.get("products") or [])
                                if isinstance(p, dict)
                            ]
                            compact_orders.append({
                                "createdAt": o.get("createdAt"),
                                "filialName": o.get("filialName"),
                                "sumReg": o.get("sumReg"),
                                "products": prods,
                            })
                        return {"success": sc.get("success", True), "summary": sc.get("summary"), "orders": compact_orders}
                    return sc
                content = res.get("content")
                if isinstance(content, list):
                    texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
                    joined = "\n".join(texts).strip()
                    if len(joined) > 12000:
                        joined = joined[:12000] + "\n...[truncated]"
                    return {"text": joined, "isError": bool(res.get("isError", False))}
            return res
