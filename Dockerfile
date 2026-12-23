FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# yt-dlp runs YouTube's player JavaScript in deno; without a runtime it warns that
# extraction is deprecated and some formats go missing.
RUN curl -L https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip -o /tmp/deno.zip \
    && python -c "import zipfile; zipfile.ZipFile('/tmp/deno.zip').extractall('/usr/local/bin')" \
    && chmod 755 /usr/local/bin/deno && rm /tmp/deno.zip && deno --version

# The server runs as an unprivileged user. yt-dlp lives in a folder that user owns
# so it can still update itself at start.
RUN useradd --uid 1000 --create-home app \
    && mkdir -p /opt/yt-dlp /app/downloads /app/state \
    && curl -L https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_linux \
        -o /opt/yt-dlp/yt-dlp && chmod +x /opt/yt-dlp/yt-dlp \
    && chown -R app:app /opt/yt-dlp /app
ENV PATH=/opt/yt-dlp:$PATH

# Speech detection for trimming music off the ends of episodes (MUSIC_TRIM_WINDOW):
# Silero VAD's ONNX model, run with onnxruntime; the package itself would pull in torch.
RUN pip install --no-cache-dir onnxruntime==1.32.0 \
    && pip download --no-cache-dir --no-deps silero-vad==6.3 -d /tmp/silero \
    && python -c "import glob, zipfile; open('/opt/silero_vad.onnx', 'wb').write(zipfile.ZipFile(glob.glob('/tmp/silero/*.whl')[0]).read('silero_vad/data/silero_vad.onnx'))" \
    && rm -rf /tmp/silero

COPY rss_downloader.py tasks.py auth.py notify.py pocketcasts.py pcmirror.py artwork.jpg ./
USER app

ENV PORT=8080 \
    DOWNLOAD_DIR=/app/downloads \
    STATE_DIR=/app/state \
    POLL_INTERVAL_SECONDS=3600 \
    PUBLIC_BASE_URL=http://localhost:5757

EXPOSE 8080

# The server updates yt-dlp itself at start and then once a day (YTDLP_UPDATE_HOURS).
CMD ["python", "rss_downloader.py"]
