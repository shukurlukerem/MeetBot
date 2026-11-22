# SABAH Meetbot STT: open-source Whisper (faster-whisper / CTranslate2) behind a tiny HTTP API.
# CPU by default; `--build-arg GPU=1` (docker-compose.gpu.yml) adds the CUDA 12 / cuDNN 9 libraries.
FROM python:3.12-slim

ARG GPU=0
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/models \
    LD_LIBRARY_PATH=/usr/local/lib/python3.12/site-packages/nvidia/cublas/lib:/usr/local/lib/python3.12/site-packages/nvidia/cudnn/lib

WORKDIR /srv
RUN useradd --create-home --uid 1000 stt && mkdir -p /models && chown stt:stt /models

COPY requirements.txt requirements-gpu.txt ./
RUN pip install -r requirements.txt \
    && if [ "$GPU" = "1" ]; then pip install -r requirements-gpu.txt; fi

COPY transcribe.py server.py convert-model.sh ./
USER stt
EXPOSE 8000

# start-period covers the first model download (~3 GB for large-v3).
HEALTHCHECK --interval=30s --timeout=5s --start-period=600s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/healthz', timeout=4)"

# One process: the model lives in memory once; STT_CONCURRENCY sets how many utterances run at a time.
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-access-log"]
