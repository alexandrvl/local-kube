FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl unzip \
    && curl -fsSL -o /tmp/rclone.zip https://github.com/rclone/rclone/releases/download/v1.69.2/rclone-v1.69.2-linux-amd64.zip \
    && unzip -q /tmp/rclone.zip -d /tmp \
    && mv /tmp/rclone-v1.69.2-linux-amd64/rclone /usr/local/bin/rclone \
    && chmod 755 /usr/local/bin/rclone \
    && rm -rf /tmp/rclone.zip /tmp/rclone-v1.69.2-linux-amd64 \
    && apt-get purge -y curl unzip \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 65532 --no-create-home --shell /usr/sbin/nologin app

WORKDIR /app
COPY main.py rclone.conf.template ./
USER 65532
ENTRYPOINT ["python3", "-u", "/app/main.py"]
