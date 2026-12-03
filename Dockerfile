FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app/vault:/app/gatekeeper/api
WORKDIR /app
COPY requirements-prod.txt .
COPY gatekeeper/api/requirements.txt gatekeeper/api/requirements.txt
RUN pip install --no-cache-dir -r requirements-prod.txt
COPY vault vault
COPY gatekeeper gatekeeper
COPY edge edge
WORKDIR /app/gatekeeper/api
# One process (sign-in tokens live in memory), many threads.
CMD ["sh", "-c", "exec gunicorn -w 1 --threads 8 --timeout 60 -b 0.0.0.0:${PORT:-10000} wsgi:app"]
