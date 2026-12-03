FROM python:3.12-slim

WORKDIR /app
COPY server/ /app/

ENV DB_PATH=/data/app.db
# Bawaan aman: pendaftaran tertutup (akun pertama tetap boleh dibuat
# lewat logika server) dan webhook ke loopback ditolak.
ENV ALLOW_REGISTRATION=0
ENV ALLOW_LOCAL_WEBHOOKS=0
EXPOSE 8791

CMD ["sh", "-c", "mkdir -p /data && exec python3 main.py"]
