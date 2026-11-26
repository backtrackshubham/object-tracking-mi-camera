FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates bash \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir numpy onnxruntime pyyaml pillow

WORKDIR /app

COPY go2rtc /usr/local/bin/go2rtc
COPY tracker.py /app/tracker.py
COPY yolo11n.onnx /app/yolo11n.onnx
COPY entrypoint.sh /app/entrypoint.sh
COPY supervisor.py /app/supervisor.py
COPY web.py /app/web.py
COPY web /app/web

RUN chmod 755 /usr/local/bin/go2rtc /app/entrypoint.sh

ENTRYPOINT ["/app/entrypoint.sh"]
