FROM python:3.15-alpine

LABEL org.opencontainers.image.title="syncthing-extended-exporter" \
      org.opencontainers.image.description="Prometheus exporter for Syncthing" \
      org.opencontainers.image.licenses="AGPL-3.0-only"

ENV PYTHONUNBUFFERED=1

WORKDIR /app
COPY syncthing_exporter.py /app/syncthing_exporter.py

USER nobody
EXPOSE 9984

ENTRYPOINT ["python", "/app/syncthing_exporter.py"]
