FROM python:3.12-slim

WORKDIR /app
COPY server/ /app/

ENV DB_PATH=/data/app.db
ENV ALLOW_REGISTRATION=1
EXPOSE 8791

CMD ["sh", "-c", "mkdir -p /data && exec python3 main.py"]
