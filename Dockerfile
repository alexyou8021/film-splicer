FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY filmtool ./filmtool

# The person detector (~35 MB) is part of the image, so a restart doesn't download it again.
ENV FILMTOOL_MODELS=/app/models
RUN python -c "from filmtool.players import model_path; print(model_path())"

# Videos, uploads and the database live here; mount a persistent disk at /data.
ENV FILMTOOL_DATA=/data
RUN useradd --create-home filmtool && mkdir -p /data && chown filmtool /data
USER filmtool

# Hosts like Render set PORT. Startup fails without FILMTOOL_TOKEN.
CMD ["sh", "-c", "python -m filmtool serve --host 0.0.0.0 --port ${PORT:-8000}"]
