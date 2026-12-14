# rclone für das Datei-Backup (app/file_backup.py): statisches Programm aus dem offiziellen Image
ARG RCLONE_VERSION=1.69.1
FROM rclone/rclone:${RCLONE_VERSION} AS rclone

FROM python:3.12-slim
COPY --from=rclone /usr/local/bin/rclone /usr/local/bin/rclone
RUN apt-get update \
    && apt-get install -y --no-install-recommends git openssh-client sshpass \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ ./app/
ARG APP_BUILD=""
ENV APP_BUILD=$APP_BUILD
RUN useradd -u 1000 -m app && mkdir /data && chown -R app:app /app /data
COPY --chmod=755 docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
VOLUME /data
EXPOSE 8080
HEALTHCHECK CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz')"
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
