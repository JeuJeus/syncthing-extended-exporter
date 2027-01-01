# Base image pinned by digest; Dependabot updates tag and digest together.
FROM python:3.15-alpine@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b

LABEL org.opencontainers.image.title="syncthing-extended-exporter" \
      org.opencontainers.image.description="Alerts when devices stop backing up to your Syncthing server (Prometheus exporter)" \
      org.opencontainers.image.source="https://github.com/JeuJeus/syncthing-extended-exporter" \
      org.opencontainers.image.licenses="AGPL-3.0-only"

# Apply pending Alpine security fixes, then strip what the exporter never uses
# at runtime: pip/ensurepip, IDLE, pydoc, the test suite and the apk package
# manager itself.
# The build cache would keep an old upgrade for as long as the base image
# digest is unchanged, so CI passes the date: the upgrade reruns once a day.
ARG APK_UPGRADE_DATE
RUN echo "apk upgrade of ${APK_UPGRADE_DATE:-unset}" \
 && apk upgrade --no-cache \
 && rm -rf /usr/local/bin/pip* /usr/local/bin/idle* /usr/local/bin/pydoc* \
           /usr/local/lib/python3.*/site-packages/pip* \
           /usr/local/lib/python3.*/ensurepip \
           /usr/local/lib/python3.*/idlelib \
           /usr/local/lib/python3.*/pydoc_data \
           /usr/local/lib/python3.*/test \
 && apk del --no-cache apk-tools \
 && rm -rf /var/cache/apk /etc/apk \
 && install -d -m 0755 /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# Owned by root and read-only: the runtime user cannot modify the code.
COPY --chmod=0444 syncthing_exporter.py /app/syncthing_exporter.py

# nobody:nobody, numeric so runtimes can verify it is not root.
USER 65534:65534
EXPOSE 9984

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('LISTEN_PORT', '9984') + '/healthz', timeout=3)"]

ENTRYPOINT ["python", "/app/syncthing_exporter.py"]
