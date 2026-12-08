FROM python:3.11-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg nodejs ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py keep_alive_pinger.py ./
COPY src/ ./src/

ENV PYTHONUNBUFFERED=1 \
    PORT=10000 \
    HOST=0.0.0.0

EXPOSE 10000

CMD ["python", "bot.py"]
