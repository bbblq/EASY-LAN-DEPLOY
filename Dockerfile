FROM node:22-bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-venv python3-pip ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY server.py /app/server.py
COPY assets /app/assets

ENV LAN_DEPLOY_DATA=/data \
    PYTHONUNBUFFERED=1

VOLUME ["/data"]
EXPOSE 8787

CMD ["python3", "/app/server.py"]
