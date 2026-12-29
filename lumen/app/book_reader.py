"""Book parser (.txt, .fb2, .epub), chunker, MP3 helpers, and spoiler-free search for Lumen v2.5.0."""
from __future__ import annotations

import html
import io
import os
import re
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from xml.etree import ElementTree as ET


SUPPORTED_BOOK_EXTS = (".txt", ".fb2", ".epub")
DEFAULT_SESSION_MINUTES = 20
CHARS_PER_MINUTE = 850  # Ukrainian Neural TTS ≈ 14 chars/sec
MAX_TTS_CHUNK_CHARS = 2400  # Safe per-request size for HA Cloud TTS


@dataclass
class ParsedBook:
    title: str
    author: str
    fmt: str
    text: str
    chapters: list[dict[str, Any]] = field(default_factory=list)

    @property
    def total_chars(self) -> int:
        return len(self.text)

    @property
    def estimated_minutes(self) -> int:
        return max(1, round(len(self.text) / CHARS_PER_MINUTE)) if self.text else 0


def detect_book_format(filename: str) -> str | None:
    ext = os.path.splitext(str(filename or "").strip().lower())[1]
    if ext in SUPPORTED_BOOK_EXTS:
        return ext.lstrip(".")
    return None


def _clean_paragraph(raw: str) -> str:
    txt = html.unescape(str(raw or ""))
    txt = txt.replace("\xa0", " ").replace("\r", " ").replace("\n", " ")
    txt = re.sub(r"[ \t]+", " ", txt).strip()
    return txt


def _build_text_and_chapters(
    blocks: list[tuple[str, str]],
) -> tuple[str, list[dict[str, Any]]]:
    """Build normalized text and chapter offsets from list of ('chapter'|'para', text)."""
    parts: list[str] = []
    chapters: list[dict[str, Any]] = []
    cur_len = 0
    for kind, raw in blocks:
        cleaned = _clean_paragraph(raw)
        if not cleaned:
            continue
        if parts:
            cur_len += 2  # "\n\n"
        if kind == "chapter":
            chapters.append({
                "index": len(chapters) + 1,
                "title": cleaned[:120],
                "offset": cur_len,
            })
        parts.append(cleaned)
        cur_len += len(cleaned)
    return "\n\n".join(parts), chapters


def _decode_text_bytes(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1251", "windows-1251"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def parse_txt(data: bytes, filename: str = "book.txt") -> ParsedBook:
    raw = _decode_text_bytes(data).replace("\r\n", "\n").replace("\r", "\n")
    blocks: list[tuple[str, str]] = []
    for chunk in re.split(r"\n{2,}", raw):
        cleaned = _clean_paragraph(chunk)
        if cleaned:
            blocks.append(("para", cleaned))
    if not blocks:
        # Fallback: single-newline separated lines
        for line in raw.split("\n"):
            cleaned = _clean_paragraph(line)
            if cleaned:
                blocks.append(("para", cleaned))
    text, chapters = _build_text_and_chapters(blocks)
    title = os.path.splitext(os.path.basename(filename or "Книга"))[0].strip() or "Книга"
    return ParsedBook(title=title, author="", fmt="txt", text=text, chapters=chapters)


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[1].lower() if "}" in tag else tag.lower()


def _elem_text(elem: ET.Element) -> str:
    return "".join(elem.itertext())


def parse_fb2(data: bytes, filename: str = "book.fb2") -> ParsedBook:
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        decoded = _decode_text_bytes(data)
        root = ET.fromstring(decoded.encode("utf-8"))

    title = ""
    authors: list[str] = []
    main_body: ET.Element | None = None

    for child in root:
        tag = _strip_ns(child.tag)
        if tag == "description":
            for desc_el in child.iter():
                dtag = _strip_ns(desc_el.tag)
                if dtag == "book-title" and not title:
                    title = _clean_paragraph(_elem_text(desc_el))
                elif dtag == "author":
                    fn = ""
                    ln = ""
                    for a_el in desc_el:
                        atag = _strip_ns(a_el.tag)
                        if atag == "first-name":
                            fn = _clean_paragraph(_elem_text(a_el))
                        elif atag == "last-name":
                            ln = _clean_paragraph(_elem_text(a_el))
                    full = f"{fn} {ln}".strip()
                    if full:
                        authors.append(full)
        elif tag == "body" and main_body is None:
            # Skip footnotes body
            if str(child.attrib.get("name") or "").lower() == "notes":
                continue
            main_body = child

    blocks: list[tuple[str, str]] = []
    if main_body is not None:
        def walk_section(node: ET.Element) -> None:
            for ch in node:
                ctag = _strip_ns(ch.tag)
                if ctag == "title":
                    t_parts = [_clean_paragraph(_elem_text(p)) for p in ch if _strip_ns(p.tag) == "p"]
                    t_str = " — ".join(p for p in t_parts if p) or _clean_paragraph(_elem_text(ch))
                    if t_str:
                        blocks.append(("chapter", t_str))
                elif ctag == "subtitle":
                    s = _clean_paragraph(_elem_text(ch))
                    if s:
                        blocks.append(("para", s))
                elif ctag in ("p", "v", "text-author"):
                    p = _clean_paragraph(_elem_text(ch))
                    if p:
                        blocks.append(("para", p))
                elif ctag in ("section", "epigraph", "poem", "stanza", "cite"):
                    walk_section(ch)

        walk_section(main_body)

    text, chapters = _build_text_and_chapters(blocks)
    if not title:
        title = os.path.splitext(os.path.basename(filename or "Книга"))[0].strip() or "Книга"
    dedup_authors: list[str] = []
    for a in authors:
        if a and a not in dedup_authors:
            dedup_authors.append(a)
    return ParsedBook(
        title=title,
        author=", ".join(dedup_authors[:3]),
        fmt="fb2",
        text=text,
        chapters=chapters,
    )


class _XhtmlBlockExtractor(HTMLParser):
    _SKIP_TAGS = {"script", "style", "head", "title"}
    _HEADING_TAGS = {"h1", "h2", "h3"}
    _BLOCK_TAGS = {"p", "div", "li", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[tuple[str, str]] = []
        self._skip_depth = 0
        self._cur_kind: str | None = None
        self._buf: list[str] = []

    def _flush(self) -> None:
        if not self._buf:
            return
        cleaned = _clean_paragraph("".join(self._buf))
        self._buf = []
        if cleaned:
            self.blocks.append((self._cur_kind or "para", cleaned))
        self._cur_kind = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if t in self._HEADING_TAGS:
            self._flush()
            self._cur_kind = "chapter"
        elif t in self._BLOCK_TAGS:
            self._flush()
            self._cur_kind = "para"
        elif t == "br":
            self._buf.append(" ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if t in self._HEADING_TAGS or t in self._BLOCK_TAGS:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        self._buf.append(data)

    def close(self) -> None:
        super().close()
        self._flush()


def _resolve_zip_path(base_dir: str, href: str) -> str:
    clean_href = href.split("#", 1)[0]
    if not base_dir:
        return clean_href.lstrip("/")
    joined = os.path.normpath(os.path.join(base_dir, clean_href)).replace("\\", "/")
    return joined.lstrip("/")


def parse_epub(data: bytes, filename: str = "book.epub") -> ParsedBook:
    title = ""
    authors: list[str] = []
    blocks: list[tuple[str, str]] = []

    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        names_set = set(zf.namelist())
        names_lower = {n.lower(): n for n in names_set}

        def read_zip(path: str) -> bytes | None:
            if path in names_set:
                return zf.read(path)
            alt = names_lower.get(path.lower())
            return zf.read(alt) if alt else None

        container_raw = read_zip("META-INF/container.xml")
        if not container_raw:
            raise ValueError("У файлі EPUB відсутній META-INF/container.xml")
        c_root = ET.fromstring(container_raw)
        opf_path = ""
        for el in c_root.iter():
            if _strip_ns(el.tag) == "rootfile":
                opf_path = str(el.attrib.get("full-path") or "").strip()
                if opf_path:
                    break
        if not opf_path:
            raise ValueError("У файлі EPUB не знайдено OPF-маніфест")

        opf_raw = read_zip(opf_path)
        if not opf_raw:
            raise ValueError("Не вдалося прочитати OPF-файл EPUB")
        opf_dir = os.path.dirname(opf_path).replace("\\", "/")
        opf_root = ET.fromstring(opf_raw)

        manifest: dict[str, tuple[str, str]] = {}
        spine_ids: list[str] = []
        for el in opf_root.iter():
            tag = _strip_ns(el.tag)
            if tag == "title" and not title:
                title = _clean_paragraph(_elem_text(el))
            elif tag == "creator":
                au = _clean_paragraph(_elem_text(el))
                if au:
                    authors.append(au)
            elif tag == "item":
                iid = str(el.attrib.get("id") or "")
                href = str(el.attrib.get("href") or "")
                mtype = str(el.attrib.get("media-type") or "")
                if iid and href:
                    manifest[iid] = (href, mtype)
            elif tag == "itemref":
                idref = str(el.attrib.get("idref") or "")
                if idref:
                    spine_ids.append(idref)

        for idref in spine_ids:
            entry = manifest.get(idref)
            if not entry:
                continue
            href, mtype = entry
            if "html" not in mtype.lower() and not href.lower().endswith((".xhtml", ".html", ".htm")):
                continue
            item_path = _resolve_zip_path(opf_dir, href)
            item_raw = read_zip(item_path)
            if not item_raw:
                continue
            extractor = _XhtmlBlockExtractor()
            extractor.feed(_decode_text_bytes(item_raw))
            extractor.close()
            blocks.extend(extractor.blocks)

    text, chapters = _build_text_and_chapters(blocks)
    if not title:
        title = os.path.splitext(os.path.basename(filename or "Книга"))[0].strip() or "Книга"
    return ParsedBook(
        title=title,
        author=", ".join(authors[:3]),
        fmt="epub",
        text=text,
        chapters=chapters,
    )


def parse_book(data: bytes, filename: str) -> ParsedBook:
    fmt = detect_book_format(filename)
    if fmt == "txt":
        book = parse_txt(data, filename)
    elif fmt == "fb2":
        book = parse_fb2(data, filename)
    elif fmt == "epub":
        book = parse_epub(data, filename)
    else:
        raise ValueError("Підтримуються лише файли .epub, .fb2 або .txt")
    if not book.text.strip():
        raise ValueError("Не вдалося витягнути текст із файлу книги.")
    return book


def snap_to_paragraph_start(text: str, offset: int) -> int:
    if not text:
        return 0
    pos = max(0, min(int(offset), len(text)))
    if pos == 0:
        return 0
    prev_break = text.rfind("\n\n", 0, pos)
    if prev_break == -1:
        return 0
    return min(len(text), prev_break + 2)


def find_chapter_for_offset(chapters: list[dict[str, Any]], offset: int) -> dict[str, Any] | None:
    if not chapters:
        return None
    best: dict[str, Any] | None = None
    for ch in chapters:
        if int(ch.get("offset", 0)) <= int(offset):
            best = ch
        else:
            break
    return best or chapters[0]


def slice_for_minutes(
    text: str,
    start_offset: int,
    minutes: int = DEFAULT_SESSION_MINUTES,
) -> tuple[str, int]:
    """Return (slice_text, new_end_offset) snapped cleanly to paragraph/sentence boundary."""
    n = len(text)
    start = max(0, min(int(start_offset), n))
    if start >= n:
        return "", n
    target_chars = max(500, int(minutes) * CHARS_PER_MINUTE)
    raw_end = min(n, start + target_chars)
    if raw_end >= n:
        return text[start:n].strip(), n

    # Prefer snapping to paragraph break within [0.75 * target, 1.15 * target]
    search_hi = min(n, start + int(target_chars * 1.15))
    search_lo = start + int(target_chars * 0.75)
    para_fwd = text.find("\n\n", raw_end, search_hi)
    if para_fwd != -1:
        end = para_fwd + 2
    else:
        para_bwd = text.rfind("\n\n", search_lo, raw_end)
        if para_bwd != -1:
            end = para_bwd + 2
        else:
            # Fallback to sentence boundary
            m = re.search(r"[.!?…]\s+", text[raw_end:search_hi])
            if m:
                end = raw_end + m.end()
            else:
                space_pos = text.rfind(" ", search_lo, raw_end)
                end = space_pos + 1 if space_pos != -1 else raw_end

    return text[start:end].strip(), end


def slice_by_chapter(
    text: str,
    chapters: list[dict[str, Any]] | None,
    start_offset: int,
    max_minutes: int = DEFAULT_SESSION_MINUTES,
    chapters_count: int = 1,
) -> tuple[str, int, str]:
    """Slice text strictly by chapter boundaries for `chapters_count` consecutive chapters.
    If no chapters exist (plain .txt), falls back to slice_for_minutes(max_minutes).
    If the selected chapter(s) exceed 45 min, cap cleanly at 45 min to stay safely under Telegram's 50 MB limit.
    Returns (slice_text, end_offset, chapter_label).
    """
    n = len(text)
    start = max(0, min(int(start_offset), n))
    if start >= n:
        return "", n, ""
    chs = sorted((chapters or []), key=lambda c: int(c.get("offset", 0)))
    cur_ch = find_chapter_for_offset(chs, start)
    ch_label = str(cur_ch.get("title") or "").strip()[:60] if cur_ch else ""
    if not chs:
        sl, end = slice_for_minutes(text, start, minutes=max_minutes)
        return sl, end, ch_label

    count = max(1, min(int(chapters_count or 1), 20))
    # Candidate chapter boundaries strictly after current start
    future_offsets = [int(c.get("offset", 0)) for c in chs if int(c.get("offset", 0)) > start + 20]
    if not future_offsets:
        # Last chapter -> read to end (or cap at 45 min if gigantic)
        hard_cap = 45 * CHARS_PER_MINUTE
        if n - start > hard_cap:
            sl, end = slice_for_minutes(text, start, minutes=45)
            return sl, end, ch_label
        return text[start:n].strip(), n, ch_label

    idx = min(count - 1, len(future_offsets) - 1)
    target_end = future_offsets[idx] if count <= len(future_offsets) else n
    if count > 1 and target_end > start:
        end_ch = find_chapter_for_offset(chs, max(start, target_end - 1))
        end_title = str(end_ch.get("title") or "").strip()[:25] if end_ch else ""
        if end_title and end_title != ch_label:
            ch_label = f"{ch_label[:25]}–{end_title}"

    # Safety cap only if insanely large (> 45 min)
    hard_cap_min = 45
    if target_end - start > hard_cap_min * CHARS_PER_MINUTE:
        sl, end = slice_for_minutes(text, start, minutes=hard_cap_min)
        return sl, end, ch_label

    sl = text[start:target_end].strip()
    return sl, target_end, ch_label


def split_tts_chunks(slice_text: str, max_chars: int = MAX_TTS_CHUNK_CHARS) -> list[str]:
    """Split text into TTS-friendly chunks respecting paragraph/sentence boundaries."""
    clean = str(slice_text or "").strip()
    if not clean:
        return []
    if len(clean) <= max_chars:
        return [clean]

    paragraphs = [p.strip() for p in re.split(r"\n{2,}", clean) if p.strip()]
    chunks: list[str] = []
    cur = ""

    def push_cur() -> None:
        nonlocal cur
        if cur.strip():
            chunks.append(cur.strip())
        cur = ""

    for para in paragraphs:
        if len(para) <= max_chars:
            if not cur:
                cur = para
            elif len(cur) + 2 + len(para) <= max_chars:
                cur = f"{cur}\n\n{para}"
            else:
                push_cur()
                cur = para
            continue

        # Long single paragraph -> split by sentences
        sentences = [s.strip() for s in re.split(r"(?<=[.!?…])\s+", para) if s.strip()]
        for sent in sentences:
            if len(sent) > max_chars:
                push_cur()
                words = sent.split()
                wbuf = ""
                for w in words:
                    if not wbuf:
                        wbuf = w
                    elif len(wbuf) + 1 + len(w) <= max_chars:
                        wbuf = f"{wbuf} {w}"
                    else:
                        chunks.append(wbuf)
                        wbuf = w
                if wbuf:
                    chunks.append(wbuf)
            elif not cur:
                cur = sent
            elif len(cur) + 1 + len(sent) <= max_chars:
                cur = f"{cur} {sent}"
            else:
                push_cur()
                cur = sent

    push_cur()
    return chunks


def strip_id3v2(mp3_bytes: bytes) -> bytes:
    """Strip leading ID3v2 header so concatenated MP3 chunks play cleanly without mid-stream tags."""
    if len(mp3_bytes) >= 10 and mp3_bytes[:3] == b"ID3":
        # Synchsafe 28-bit integer size in bytes 6..9
        size = (
            ((mp3_bytes[6] & 0x7F) << 21)
            | ((mp3_bytes[7] & 0x7F) << 14)
            | ((mp3_bytes[8] & 0x7F) << 7)
            | (mp3_bytes[9] & 0x7F)
        )
        end = 10 + size
        if end < len(mp3_bytes):
            return mp3_bytes[end:]
    return mp3_bytes


def concat_mp3_chunks(chunks: list[bytes]) -> bytes:
    if not chunks:
        return b""
    if len(chunks) == 1:
        return chunks[0]
    out = [chunks[0]]
    for part in chunks[1:]:
        out.append(strip_id3v2(part))
    return b"".join(out)


def extract_pcm_from_wav_or_raw(raw_bytes: bytes, default_rate: int = 24000) -> tuple[bytes, int]:
    """Extract pure signed 16-bit LE PCM from a WAV/RIFF container (stripping header AND trailing C2PA/INFO chunks).
    If raw_bytes is not a RIFF container, return (raw_bytes, default_rate) unchanged.
    """
    import struct

    if len(raw_bytes) < 12 or raw_bytes[:4] != b"RIFF" or raw_bytes[8:12] != b"WAVE":
        return raw_bytes, int(default_rate)
    pos = 12
    sample_rate = int(default_rate)
    pcm_data = b""
    total_len = len(raw_bytes)
    while pos + 8 <= total_len:
        chunk_id = raw_bytes[pos:pos + 4]
        chunk_size = struct.unpack_from("<I", raw_bytes, pos + 4)[0]
        payload_start = pos + 8
        payload_end = min(total_len, payload_start + chunk_size)
        if chunk_id == b"fmt " and payload_end - payload_start >= 8:
            sample_rate = struct.unpack_from("<I", raw_bytes, payload_start + 4)[0] or sample_rate
        elif chunk_id == b"data":
            pcm_data = raw_bytes[payload_start:payload_end]
            break
        # WAV chunks are word-aligned (padded to even length)
        pos = payload_start + chunk_size + (chunk_size % 2)
    if pcm_data:
        return pcm_data, int(sample_rate)
    return raw_bytes, int(sample_rate)


def pcm_to_wav(pcm_bytes: bytes, sample_rate: int = 24000, channels: int = 1, sampwidth: int = 2) -> bytes:
    """Wrap raw signed little-endian PCM (e.g. Gemini TTS audio/L16) in a valid WAV container."""
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def fade_pcm_edges(
    pcm_bytes: bytes,
    sample_rate: int = 24000,
    fade_ms: int = 25,
) -> bytes:
    """Apply short linear fade-in/fade-out on signed 16-bit LE mono PCM to eliminate clicks/pops at chunk joins."""
    import array

    if len(pcm_bytes) < 4:
        return pcm_bytes
    # Ensure even byte length (16-bit samples)
    aligned_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    samples = array.array("h")
    samples.frombytes(pcm_bytes[:aligned_len])
    n = len(samples)
    fade_n = min(int(sample_rate * fade_ms / 1000), n // 2)
    if fade_n <= 1:
        return samples.tobytes()
    for i in range(fade_n):
        gain = i / float(fade_n)
        samples[i] = int(samples[i] * gain)
        samples[n - 1 - i] = int(samples[n - 1 - i] * gain)
    return samples.tobytes()


def join_pcm_chunks(
    chunks: list[bytes],
    sample_rate: int = 24000,
    pause_ms: int = 220,
    fade_ms: int = 25,
) -> bytes:
    """Fade edges of each PCM chunk and join with gentle silence pauses."""
    if not chunks:
        return b""
    silence = b"\x00\x00" * max(0, int(sample_rate * pause_ms / 1000))
    out: list[bytes] = []
    for idx, ch in enumerate(chunks):
        if not ch:
            continue
        if idx > 0 and silence:
            out.append(silence)
        out.append(fade_pcm_edges(ch, sample_rate=sample_rate, fade_ms=fade_ms))
    return b"".join(out)


def pcm_to_mp3(
    pcm_bytes: bytes,
    sample_rate: int = 24000,
    channels: int = 1,
    bitrate: str = "48k",
    normalize: bool = True,
) -> bytes:
    """Encode raw signed 16-bit LE PCM to normalized compact MP3 using ffmpeg."""
    import subprocess

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-f", "s16le",
        "-ar", str(int(sample_rate)),
        "-ac", str(int(channels)),
        "-i", "pipe:0",
    ]
    if normalize:
        # Fast ARM-friendly loudness boost + rumble filter + hard limiter (no clipping, finishes in seconds)
        cmd.extend(["-af", "highpass=f=80,volume=2.2,alimiter=limit=0.95"])
    cmd.extend([
        "-codec:a", "libmp3lame",
        "-b:a", str(bitrate),
        "-f", "mp3",
        "pipe:1",
    ])
    proc = subprocess.run(
        cmd,
        input=pcm_bytes,
        capture_output=True,
        check=False,
        timeout=300,
    )
    if proc.returncode != 0 or not proc.stdout:
        err = (proc.stderr or b"").decode("utf-8", errors="replace")[:200]
        raise RuntimeError(f"ffmpeg PCM->MP3 failed (rc={proc.returncode}): {err}")
    return proc.stdout


def _normalize_tokens(raw_words: list[str]) -> list[str]:
    tokens: list[str] = []
    seen: set[str] = set()
    for w in raw_words:
        for tok in re.findall(r"[\w'’-]+", str(w or "").lower()):
            if len(tok) < 3:
                continue
            # Light prefix stem for inflected Ukrainian/Russian words
            stem = tok[:-2] if len(tok) >= 7 else (tok[:-1] if len(tok) >= 5 else tok)
            if stem not in seen:
                seen.add(stem)
                tokens.append(stem)
    return tokens


def search_book_passages(
    text: str,
    query: str = "",
    keywords: list[str] | None = None,
    chapters: list[dict[str, Any]] | None = None,
    max_offset: int | None = None,
    limit: int = 5,
    snippet_radius: int = 320,
) -> list[dict[str, Any]]:
    """Search book text for matching passages. If max_offset is set, NEVER reads past it (no spoilers)."""
    scope_end = len(text) if max_offset is None else max(0, min(int(max_offset), len(text)))
    haystack = text[:scope_end]
    if not haystack:
        return []

    raw_terms: list[str] = []
    if keywords:
        raw_terms.extend(str(k) for k in keywords if str(k).strip())
    if query.strip():
        raw_terms.append(query.strip())
    stems = _normalize_tokens(raw_terms)
    if not stems:
        return []

    hay_low = haystack.lower()
    # Collect hit positions across all stems
    hit_positions: list[tuple[int, str]] = []
    for st in stems:
        pos = 0
        found_for_stem = 0
        while found_for_stem < 60:
            idx = hay_low.find(st, pos)
            if idx == -1:
                break
            hit_positions.append((idx, st))
            pos = idx + len(st)
            found_for_stem += 1

    if not hit_positions:
        return []

    hit_positions.sort(key=lambda x: x[0])

    # Cluster nearby hits within 500 chars into candidate windows
    clusters: list[tuple[int, int, set[str], int]] = []
    cur_start, first_st = hit_positions[0]
    cur_end = cur_start
    cur_stems = {first_st}
    cur_count = 1
    for pos, st in hit_positions[1:]:
        if pos - cur_end <= 500:
            cur_end = pos
            cur_stems.add(st)
            cur_count += 1
        else:
            clusters.append((cur_start, cur_end, cur_stems, cur_count))
            cur_start = pos
            cur_end = pos
            cur_stems = {st}
            cur_count = 1
    clusters.append((cur_start, cur_end, cur_stems, cur_count))

    # Score: prioritize unique matching stems, then total hits
    clusters.sort(key=lambda c: (len(c[2]), c[3]), reverse=True)
    results: list[dict[str, Any]] = []
    for c_start, c_end, c_stems, c_count in clusters[: max(1, min(int(limit), 8))]:
        para_offset = snap_to_paragraph_start(haystack, c_start)
        snip_start = max(0, para_offset)
        snip_end = min(scope_end, max(c_end + snippet_radius, snip_start + snippet_radius * 2))
        snippet = haystack[snip_start:snip_end].strip()
        ch = find_chapter_for_offset(chapters or [], para_offset)
        results.append({
            "offset": para_offset,
            "approx_minute": round(para_offset / CHARS_PER_MINUTE),
            "chapter": ch["title"] if ch else "",
            "chapter_index": ch["index"] if ch else None,
            "matched_terms": len(c_stems),
            "hits": c_count,
            "snippet": snippet,
        })
    return results


def get_recent_context(text: str, offset: int, chars: int = 4500) -> str:
    """Return text immediately preceding current reading bookmark (strictly spoiler-free)."""
    end = max(0, min(int(offset), len(text)))
    start = max(0, end - max(500, int(chars)))
    if start > 0:
        start = snap_to_paragraph_start(text, start)
    return text[start:end].strip()
