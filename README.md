# syncthing-extended-exporter

A small Prometheus exporter for Syncthing, plus alert rules. It uses only the Python standard library.

It reads Syncthing's REST API in the background, every 60 seconds by default, so a scrape returns immediately however slow Syncthing is to answer. The alerts fire when a device stops connecting, a folder falls behind or reports errors, or Syncthing itself is unreachable.

## Files

| File | Purpose |
|---|---|
| `syncthing_exporter.py` | Exporter, serves `:9984/metrics` |
| `Dockerfile` | Image, published to `ghcr.io/jeujeus/syncthing-extended-exporter` |
| `syncthing_alerts.yml` | Prometheus alert rules |
| `grafana/syncthing-dashboard.json` | Grafana dashboard |
| `docker-compose.snippet.yml` | Compose service and Prometheus scrape config |
| `example.env` | Template for `.env` |
| `tests/` | End-to-end test and alert rule tests |

## Setup

1. Copy `example.env` to `.env` and set `SYNCTHING_API_KEY` to the key from the Syncthing GUI (Actions → Settings → API Key).
2. Add the service from `docker-compose.snippet.yml` to your compose file, on the same network as Syncthing and Prometheus.
3. Load `syncthing_alerts.yml` in Prometheus and add the scrape job (60s interval).
4. Optional: import `grafana/syncthing-dashboard.json` in Grafana (Dashboards → New → Import) and pick your Prometheus data source.

## Dashboard

`grafana/syncthing-dashboard.json` shows every metric the exporter has. You can filter it by job, instance, folder and device.

- **Overview**: Syncthing API up, devices connected and offline, folders in error, failed items, system errors, total folder size, bytes still to fetch
- **Devices**: a table with connection, paused, last seen, completion and bytes still needed, and a timeline of connected, offline and paused
- **Folders**: a table with state, failed items, size and bytes still to fetch, and a timeline of each folder's state
- **Sync progress**: completion, bytes and items per device and folder, bytes this server still needs, folder size, and shares that are not active
- **Exporter**: whether Prometheus reaches the exporter and the exporter reaches Syncthing, how old the data is, and how long a collection takes

The panels use the `job` label of the scrape job (`syncthing` in the compose snippet).

## Docker image

CI (`.github/workflows/docker.yml`) builds the image for `linux/amd64`, `linux/arm64` and `linux/arm/v7` and pushes it to GHCR. `main` is tagged `latest` and `main`, `v*` git tags become `1.2.3` and `1.2`, and every build also gets a `sha-…` tag. Pull requests build only and push nothing. Nothing is pushed unless the tests below and a vulnerability scan (no fixable High or Critical findings) pass. Pushed images carry an SBOM and build provenance.

Updates:

- Dependabot (`.github/dependabot.yml`) opens weekly PRs for the Python base image (pinned by digest) and the GitHub Actions (pinned to commit SHAs). When the build and tests pass, CI squash-merges the PR and publishes a new image from `main`.
- A scheduled weekly rebuild applies Alpine security fixes that land before a new base image does.

Hardening: the image runs as UID 65534, contains no pip or package manager, keeps its code read-only and works on a read-only root filesystem. `GET /healthz` answers without querying Syncthing and backs the image's `HEALTHCHECK`. The compose snippet also drops all capabilities and sets `no-new-privileges` and memory and process limits; the end-to-end test runs the exporter with the same restrictions.

```sh
docker run -d -p 9984:9984 --read-only --cap-drop ALL --security-opt no-new-privileges \
  -e SYNCTHING_URL=https://syncthing:8384 -e SYNCTHING_API_KEY=... -e SYNCTHING_INSECURE=1 \
  ghcr.io/jeujeus/syncthing-extended-exporter:latest
```

## Tests

Both run in CI on every build. Locally they need only Docker.

- `tests/e2e.py`: starts two real Syncthing instances that share a folder, plus the exporter image, and checks the scraped metrics: connected, offline and paused devices, sync completion, a folder the peer does not share back, a folder in error state, system errors, the unreachable-Syncthing case, and both background and on-scrape collection. Takes about 10 seconds.
- `tests/alerts_test.yml`: `promtool` unit tests that feed made-up metrics into `syncthing_alerts.yml` and check which alerts fire, and when.

```sh
docker build -t syncthing-extended-exporter:test .
python3 tests/e2e.py syncthing-extended-exporter:test

docker run --rm -v "$PWD":/w -w /w/tests --entrypoint promtool prom/prometheus test rules alerts_test.yml
```

## Configuration

| Variable | Default | |
|---|---|---|
| `SYNCTHING_URL` | `http://syncthing:8384` | Syncthing GUI/API address |
| `SYNCTHING_API_KEY` | – | Required |
| `SYNCTHING_INSECURE` | `0` | `1` accepts a self-signed certificate |
| `LISTEN_ADDR` / `LISTEN_PORT` | `0.0.0.0` / `9984` | Exporter address |
| `REQUEST_TIMEOUT` | `10` | Seconds per API call |
| `MAX_PARALLEL_REQUESTS` | `4` | Per-folder API calls (folder status, device completion) in flight at once; `1` runs them one by one |
| `COLLECT_INTERVAL` | `60` | Seconds between background collections; `0` queries Syncthing on every scrape instead |

With background collection, `/metrics` serves the result of the last collection, so values can be up to `COLLECT_INTERVAL` seconds old; `syncthing_exporter_last_collect_timestamp_seconds` says when it ran. Until the first collection finishes, `/metrics` waits up to `REQUEST_TIMEOUT` and then answers 503. Several Prometheus servers scraping the same exporter no longer multiply the load on Syncthing.

## Alerts

- **SyncthingDeviceNotSeen**: a device you haven't paused has not connected for 7 days
- **SyncthingFolderBehind**: the server still needs data from a folder after 24h
- **SyncthingDeviceOutOfSync**: a device is connected but stuck below 100% for 12h
- **SyncthingFolderNotShared**: the remote side no longer shares the folder
- **SyncthingFolderErrors** / **SyncthingFolderErrorState**: files fail to sync, or the folder is in error state
- **SyncthingSystemErrors**: Syncthing reports system errors
- **SyncthingDown** / **SyncthingExporterDown**: Syncthing or the exporter can't be reached
