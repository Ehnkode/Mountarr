FROM python:3.12-alpine

LABEL org.opencontainers.image.title="Mountarr" \
      org.opencontainers.image.description="Mount an Xtream / Dispatcharr VOD catalog as a real file tree for Plex, Jellyfin and Emby" \
      org.opencontainers.image.source="https://github.com/Ehnkode/Mountarr" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 PORT=8899 DATA_DIR=/data
COPY app /app
RUN mkdir -p /data /strm
VOLUME /data
EXPOSE 8899
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD wget -q -O /dev/null "http://127.0.0.1:${PORT}/healthz" || exit 1
CMD ["python", "/app/main.py"]
