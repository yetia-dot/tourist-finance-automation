# Building Finance & Receipt Tracker: single-container deploy (web UI + Telegram
# listener + OCR worker in one process, SQLite + receipts on a volume at /data).
# NOTE: stay on Python 3.12; rapidocr-onnxruntime has no wheels for 3.13+.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATA_DIR=/data \
    WEB_HOST=0.0.0.0
# PORT is injected by Railway/Render; app falls back to 8000. Do not set WEB_PORT here:
# it would override the platform's PORT.

WORKDIR /app

# All native deps (onnxruntime, OpenCV, Pillow, numpy) ship as self-contained wheels and
# only need libc/libstdc++/zlib, already in python:3.12-slim, so no apt packages are needed.
# rapidocr-onnxruntime depends on the full opencv-python (needs libGL); swap it for the
# headless build of the exact same version to keep the image small and libGL-free.
COPY requirements.txt .
RUN pip install -r requirements.txt \
 && CV="$(pip show opencv-python | awk '/^Version:/{print $2}')" \
 && pip uninstall -y opencv-python \
 && pip install --no-deps "opencv-python-headless==${CV}"

RUN useradd --create-home --uid 10001 app \
 && mkdir -p /data && chown app:app /data

COPY app ./app
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
  CMD python -c "import os,urllib.request as u; u.urlopen('http://127.0.0.1:%s/healthz' % (os.getenv('WEB_PORT') or os.getenv('PORT') or '8000'), timeout=4)"

# Starts as root only to fix volume ownership, then drops to the unprivileged 'app' user.
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python", "-m", "app.serve"]
