FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./
COPY app ./app
COPY run.py ./

RUN pip install --no-cache-dir .

ENV HOST=0.0.0.0
ENV PORT=10000
ENV APP_AUTH_ENABLED=true
ENV DATA_DIR=/var/data/videogen
ENV DB_PATH=/var/data/videogen/pipeline.db
ENV CREDENTIALS_DIR=/var/data/videogen/credentials

EXPOSE 10000
CMD ["python", "run.py"]
