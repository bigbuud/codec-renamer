FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .

EXPOSE 8000
# waitress: production server without request timeout (a scan of a big library can take minutes)
CMD ["waitress-serve", "--listen=0.0.0.0:8000", "--threads=4", "app:app"]
