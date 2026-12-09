FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MPLBACKEND=Agg

WORKDIR /app

# Create non-root user for security
RUN useradd -m -u 10001 botuser && mkdir -p /app/data && chown -R botuser:botuser /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot/ ./bot/
COPY config.yaml ./config.yaml

USER botuser

CMD ["python", "-m", "bot.main"]
