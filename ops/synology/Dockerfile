# Vlyntro backup server for the Synology NAS: restic's rest-server plus the registrar that supervises it.
# Build context is the repository root:  docker build -f ops/synology/Dockerfile -t vlyntro-backup-server .
ARG BASE=restic/rest-server:0.14.0@sha256:d2aff06f47eb38637dff580c3e6bce4af98f386c396a25d32eb6727ec96214a5
FROM ${BASE}
RUN apk add --no-cache python3 py3-cryptography && mkdir -p /app /config /data /trust
COPY protocol.py backup_registrar.py /app/
# Same modes whatever umask the checkout was made with.
RUN chmod 0644 /app/protocol.py /app/backup_registrar.py
VOLUME ["/data", "/config", "/trust"]
EXPOSE 8000 8001 8002
HEALTHCHECK --interval=60s --timeout=5s --retries=3 CMD wget -q -O /dev/null http://127.0.0.1:8000/ 2>&1 | grep -q 401 || nc -z 127.0.0.1 8000
ENTRYPOINT ["python3", "-u", "/app/backup_registrar.py"]
CMD ["--config", "/config", "--data", "/data"]
