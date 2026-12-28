FROM python:3.13-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir aiohttp==3.14.5 blinkpy==0.26.2
WORKDIR /app
COPY app.py index.html login.html ./
CMD ["python", "-u", "app.py"]
