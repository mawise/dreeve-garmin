FROM python:3.12-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY sync.py /app/sync.py

RUN mkdir -p /data /var/www/watch

CMD ["python3", "/app/sync.py"]

