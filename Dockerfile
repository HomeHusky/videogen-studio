FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    fonts-dejavu-core \
    espeak-ng \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./
COPY app ./app
COPY run.py ./

RUN pip install --no-cache-dir . && mkdir -p /app/data/credentials

ENV HOST=0.0.0.0
ENV PORT=10000
ENV APP_AUTH_ENABLED=true
ENV DATA_DIR=/app/data
ENV DB_PATH=/app/data/pipeline.db
ENV CREDENTIALS_DIR=/app/data/credentials

EXPOSE 10000
CMD ["python", "run.py"]
