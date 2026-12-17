FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY filmtool ./filmtool

# Videos, uploads and the database live here; mount a persistent disk at /data.
ENV FILMTOOL_DATA=/data
RUN useradd --create-home filmtool && mkdir -p /data && chown filmtool /data
USER filmtool

# Hosts like Render set PORT. Startup fails without FILMTOOL_TOKEN.
CMD ["sh", "-c", "python -m filmtool serve --host 0.0.0.0 --port ${PORT:-8000}"]
