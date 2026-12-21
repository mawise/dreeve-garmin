FROM python:3.12-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY sync.py /app/sync.py

RUN adduser -D -u 10001 appuser && mkdir -p /data /var/www/watch && chown -R appuser:appuser /app /data /var/www/watch
USER appuser

CMD ["python3", "/app/sync.py"]

