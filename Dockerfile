FROM python:3.13-slim

ENV PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        git \
        xvfb \
        libgtk-3-0 \
        libnss3 \
        libxss1 \
        libasound2 \
        libxrandr2 \
        libxkbcommon0 \
        libxdamage1 \
        libxcomposite1 \
        libxcursor1 \
        libxi6 \
        libxtst6 \
        libdrm2 \
        libgbm1 \
        libcairo2 \
        libpango-1.0-0 \
        libpangocairo-1.0-0 \
        libatk1.0-0 \
        libatspi2.0-0 \
        fonts-liberation \
        ca-certificates && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY entrypoint.sh /app/entrypoint.sh
COPY . /app

RUN pip install --upgrade pip && \
    pip install git+https://github.com/Stepan2222000/avito-library.git@main

RUN python -m playwright install chromium

ENTRYPOINT ["/app/entrypoint.sh"]
