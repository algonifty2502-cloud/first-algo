FROM python:3.12-slim

# Install system dependencies needed by psycopg (PostgreSQL client)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq-dev \
    gcc \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies
COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy backend source
COPY backend/ .

# Expose port (Railway sets $PORT dynamically)
EXPOSE 8000

CMD sh -c "alembic upgrade head || alembic stamp head; exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"
