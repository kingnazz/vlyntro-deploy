# Reference downloads service: website, authenticated downloads and an electron-updater feed. Standard library only.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
WORKDIR /app
COPY server.py ./
COPY www ./www
RUN install -d -m 0750 -o 10001 -g 10001 /data && chmod -R a+rX /app
USER 10001:10001
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data WWW_DIR=/app/www PORT=8080
EXPOSE 8080
CMD ["python", "server.py"]
