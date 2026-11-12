# --- Stage 1: fetch swgoh-comlink (used only for SWGOH roster checks) -----------------
# The release is a single statically linked Linux x64 program, so it runs inside the bot's
# image with nothing else installed. To update Comlink, change the version and checksum
# (both are on https://github.com/swgoh-utils/swgoh-comlink/releases) and rebuild.
FROM python:3.12-slim AS comlink
ARG COMLINK_VERSION=4.5.0
ARG COMLINK_SHA256=3fe6799699bb61e31adec9146d64f83b124167d1ae79664ffdd96c174872a44d
ENV COMLINK_VERSION=${COMLINK_VERSION} COMLINK_SHA256=${COMLINK_SHA256}
COPY docker/fetch_comlink.py /fetch_comlink.py
RUN python /fetch_comlink.py

# --- Stage 2: the bot ---------------------------------------------------------------
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DB_PATH=/data/bot.db
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --from=comlink /out/swgoh-comlink /usr/local/bin/swgoh-comlink
COPY bot ./bot
VOLUME /data
CMD ["python", "-m", "bot"]
