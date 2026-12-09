FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .

# Cache van ffprobe-resultaten (sqlite). Koppel hier een map van de NAS aan voor een blijvende cache.
ENV DATA_DIR=/data
RUN mkdir -p /data && chmod 777 /data

EXPOSE 8000
# waitress: production server without request timeout
CMD ["waitress-serve", "--listen=0.0.0.0:8000", "--threads=8", "app:app"]
