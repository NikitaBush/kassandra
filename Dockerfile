FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DB_PATH=/data/kassandra.db \
    LLM_BACKEND=api

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

# БД — в томе /data (DB_PATH). claude CLI в образе нет: разбор сообщений идёт через API (LLM_BACKEND=api).
VOLUME ["/data"]
CMD ["python", "main.py"]
