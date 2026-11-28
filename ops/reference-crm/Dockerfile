# Synthetic reference CRM implementing the full Vlyntro package contract.
# Used only by automated tests; it holds no customer data.
ARG BASE=postgres:17-alpine
FROM ${BASE}
RUN apk add --no-cache python3
COPY app /app
# The checkout's file modes follow the builder's umask (0077 on the Mac worker); the app user must read its code.
RUN chmod -R a+rX,go-w /app
RUN adduser -D -H -u 10001 crm
USER 10001
WORKDIR /app
EXPOSE 8000
HEALTHCHECK --interval=5s --timeout=3s --retries=6 CMD ["python3", "/app/crm.py", "health"]
CMD ["python3", "/app/crm.py", "web"]
