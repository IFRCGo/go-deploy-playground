# DREF Assist backend (FastAPI + Azure OpenAI GPT-4o/Whisper).
# Source: https://github.com/IFRCGo/DREF-Assist
#
# Builds straight from the app's own GitHub repo (no vendored copy here), same
# pattern as apps/semiautomateddisasterbriefs.
FROM python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1

# ffmpeg: the media-processor's video handler shells out to it for frame extraction.
# libgl1/libglib2.0-0: opencv-python (cv2) dynamically links these even when only
# used headlessly, and python:3.12-slim doesn't ship them.
RUN apt-get update && apt-get install -y --no-install-recommends \
      git ffmpeg libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --depth 1 --branch main \
      https://github.com/IFRCGo/DREF-Assist.git /src \
    && cp -r /src/backend/. /app \
    && rm -rf /src

RUN pip install --no-cache-dir -r requirements.txt

EXPOSE 8000

# AZURE_OPENAI_* secrets are injected at runtime from a Kubernetes Secret (see
# dref-assist.yaml) — never baked into the image or committed to this repo.
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
