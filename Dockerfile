FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py access.py control.py dashboard.py inventory.py management.py style.css brand.svg ./
RUN mkdir /app/data && chown -R 10001:10001 /app
USER 10001:10001
ENV BIND_HOST=0.0.0.0 PORT=8080 DB_PATH=/app/data/deploy.db PYTHONDONTWRITEBYTECODE=1
EXPOSE 8080
CMD ["python", "app.py"]
