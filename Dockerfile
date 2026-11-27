FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    LISTEN_HOST=0.0.0.0 \
    LISTEN_PORT=8765 \
    OPEN_BROWSER=0 \
    DEVICES_FILE=/config/devices.json \
    PRESET_FILE=/data/presets.json

RUN pip install tinytuya==1.20.0 \
 && useradd --create-home --uid 10001 lights \
 && mkdir -p /data /config && chown lights /data

WORKDIR /app
COPY lights_web.py .

USER lights
EXPOSE 8765

HEALTHCHECK --interval=60s --timeout=5s --start-period=10s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/', timeout=4)"

CMD ["python", "lights_web.py"]
