FROM python:3.12-slim
# openssh-client: the controller's one-time VPS bootstrap. Nothing else is installed.
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py style.css brand.svg manrope.woff2 FONT-LICENSE.txt ./
RUN rm -f test_*.py testkit.py && mkdir /app/data && chown -R 10001:10001 /app
USER 10001:10001
ENV BIND_HOST=0.0.0.0 PORT=8080 DB_PATH=/app/data/deploy.db PYTHONDONTWRITEBYTECODE=1
EXPOSE 8080
CMD ["python", "app.py"]
