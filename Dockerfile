# restic for the controller's maintenance, self-backup and secondary copies: the static binary from the
# official image, pinned by digest (no download at build time).
FROM restic/restic:0.18.1@sha256:39d9072fb5651c80d75c7a811612eb60b4c06b32ffe87c2e9f3c7222e1797e76 AS restic

FROM python:3.12-slim
# openssh-client: the controller's one-time VPS bootstrap. Nothing else is installed.
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client \
 && rm -rf /var/lib/apt/lists/*
COPY --from=restic /usr/bin/restic /usr/local/bin/restic
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py style.css brand.svg manrope.woff2 FONT-LICENSE.txt ./
RUN rm -f test_*.py testkit.py provider_mocks.py && install -d -m 0700 -o 10001 -g 10001 /app/data /state /control && chown -R 10001:10001 /app
USER 10001:10001
ARG DEPLOY_VERSION
ARG DEPLOY_REVISION
LABEL org.opencontainers.image.source="https://github.com/kingnazz/vlyntro-deploy" \
      org.opencontainers.image.version="${DEPLOY_VERSION}" \
      org.opencontainers.image.revision="${DEPLOY_REVISION}"
ENV BIND_HOST=0.0.0.0 PORT=8080 DB_PATH=/app/data/deploy.db PYTHONDONTWRITEBYTECODE=1
ENV DEPLOY_VERSION=${DEPLOY_VERSION} DEPLOY_REVISION=${DEPLOY_REVISION}
EXPOSE 8080
CMD ["python", "app.py"]
