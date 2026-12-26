FROM python:3.12-alpine
WORKDIR /srv
RUN apk add --no-cache tzdata ttf-dejavu ffmpeg
RUN pip install --no-cache-dir aiohttp==3.11.18 "telethon>=1.40,<2.0" "pillow>=11.0,<13.0"
COPY app/ /srv/app/
RUN python -m py_compile /srv/app/*.py
EXPOSE 8010
ENTRYPOINT ["python", "-u", "-m", "app.server"]
