FROM python:3.12-slim
WORKDIR /srv
RUN apt-get update && apt-get install -y --no-install-recommends tzdata fonts-dejavu-core ffmpeg \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir \
    aiohttp==3.11.18 \
    "telethon>=1.40,<2.0" \
    "pillow>=11.0,<13.0" \
    "numpy>=1.26,<3.0" \
    "sherpa-onnx>=1.10"
COPY app/ /srv/app/
RUN python -m py_compile /srv/app/*.py
EXPOSE 8010
ENTRYPOINT ["python", "-u", "-m", "app.server"]
