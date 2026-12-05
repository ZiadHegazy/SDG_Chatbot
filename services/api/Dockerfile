FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml /app/pyproject.toml
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir ".[test]"

COPY shared /app/shared
COPY gateway /app/gateway
COPY orchestrator /app/orchestrator

EXPOSE 8000 8080

CMD ["uvicorn", "gateway.main:app", "--host", "0.0.0.0", "--port", "8000"]
