FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl unzip ca-certificates \
 && curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh -s -- -y \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -U -r requirements.txt
COPY server.py .
ENV PORT=10000
# Mỗi lần khởi động, cập nhật yt-dlp lên bản mới nhất vì các nền tảng thay đổi thường xuyên.
CMD pip install -U --no-cache-dir "yt-dlp[default]" ; uvicorn server:app --host 0.0.0.0 --port ${PORT}
