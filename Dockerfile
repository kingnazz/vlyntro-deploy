FROM python:3.12-slim
WORKDIR /app
COPY app.py dashboard.py inventory.py style.css ./
RUN mkdir /app/data && chown -R 10001:10001 /app
USER 10001:10001
ENV BIND_HOST=0.0.0.0 PORT=8080 DB_PATH=/app/data/deploy.db PYTHONDONTWRITEBYTECODE=1
EXPOSE 8080
CMD ["python", "app.py"]
