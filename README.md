# syncthing-extended-exporter

A small Prometheus exporter for Syncthing, plus alert rules. It uses only the Python standard library.

It reads Syncthing's REST API on each scrape. The alerts fire when a device stops connecting, a folder falls behind or reports errors, or Syncthing itself is unreachable.

## Files

| File | Purpose |
|---|---|
| `syncthing_exporter.py` | Exporter, serves `:9984/metrics` |
| `syncthing_alerts.yml` | Prometheus alert rules |
| `docker-compose.snippet.yml` | Compose service and Prometheus scrape config |
| `example.env` | Template for `.env` |

## Setup

1. Copy `example.env` to `.env` and set `SYNCTHING_API_KEY` to the key from the Syncthing GUI (Actions → Settings → API Key).
2. Add the service from `docker-compose.snippet.yml` to your compose file, on the same network as Syncthing and Prometheus.
3. Load `syncthing_alerts.yml` in Prometheus and add the scrape job (60s interval).

## Configuration

| Variable | Default | |
|---|---|---|
| `SYNCTHING_URL` | `http://syncthing:8384` | Syncthing GUI/API address |
| `SYNCTHING_API_KEY` | – | Required |
| `SYNCTHING_INSECURE` | `0` | `1` accepts a self-signed certificate |
| `LISTEN_ADDR` / `LISTEN_PORT` | `0.0.0.0` / `9984` | Exporter address |
| `REQUEST_TIMEOUT` | `10` | Seconds per API call |

## Alerts

- **SyncthingDeviceNotSeen**: a device you haven't paused has not connected for 7 days
- **SyncthingFolderBehind**: the server still needs data from a folder after 24h
- **SyncthingDeviceOutOfSync**: a device is connected but stuck below 100% for 12h
- **SyncthingFolderNotShared**: the remote side no longer shares the folder
- **SyncthingFolderErrors** / **SyncthingFolderErrorState**: files fail to sync, or the folder is in error state
- **SyncthingSystemErrors**: Syncthing reports system errors
- **SyncthingDown** / **SyncthingExporterDown**: Syncthing or the exporter can't be reached
