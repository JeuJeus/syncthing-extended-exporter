# syncthing-extended-exporter

[![Build](https://github.com/JeuJeus/syncthing-extended-exporter/actions/workflows/docker.yml/badge.svg?branch=main)](https://github.com/JeuJeus/syncthing-extended-exporter/actions/workflows/docker.yml)
[![Image on GHCR](https://img.shields.io/badge/image-ghcr.io-2496ED?logo=docker&logoColor=white)](https://github.com/JeuJeus/syncthing-extended-exporter/pkgs/container/syncthing-extended-exporter)
![Platforms](https://img.shields.io/badge/platforms-amd64%20%7C%20arm64%20%7C%20arm%2Fv7-informational)
![Python](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)
[![Type checked: pyright strict](https://img.shields.io/badge/types-pyright%20strict-brightgreen)](pyrightconfig.json)
[![License: AGPL-3.0](https://img.shields.io/github/license/JeuJeus/syncthing-extended-exporter)](LICENSE)

Get alerted when a device stops backing up to your Syncthing server.

## Why this exists

Syncthing works well as a backup server for a family: everyone's phone and laptop syncs its folders to one machine at home. But the person running that server doesn't control those devices. A phone gets replaced, the battery optimiser kills the app, someone removes a folder, a laptop stays in a drawer. The backup stops, and usually nobody notices until the files are needed.

Syncthing shows most of this in its GUI, but only if you go and look. This project turns it into alerts, using the Prometheus, Alertmanager and Grafana stack you may already run. Nothing has to be installed on the family's devices.

## What you get alerted about

| What went wrong | Fires after | Alert |
|---|---|---|
| A device has stopped connecting, or never has (devices you paused are ignored) | 7 days | `SyncthingDeviceNotSeen` |
| A device no longer shares a folder with the server, or never accepted it | 1 hour | `SyncthingFolderNotShared` |
| The server is still missing data from a folder | 24 hours | `SyncthingFolderBehind` |
| A device is connected but stuck below 100% | 12 hours | `SyncthingDeviceOutOfSync` |
| Files in a folder fail to sync | 30 minutes | `SyncthingFolderErrors` |
| A folder has stopped with an error, such as a full disk or wrong permissions | 10 minutes | `SyncthingFolderErrorState` |
| Syncthing reports system errors | 10 minutes | `SyncthingSystemErrors` |
| Syncthing or the exporter can't be reached | 5 minutes | `SyncthingDown`, `SyncthingExporterDown` |
| The exporter keeps answering but its data stopped updating | 15 minutes | `SyncthingExporterStale` |

The long delays are deliberate: phones and laptops are offline all the time, and that alone is not a problem. Adjust them in `syncthing_alerts.yml`.

**What it can't see:** the alerts rely on what Syncthing knows. If a device connects normally but a directory was never added to Syncthing, or the app can't read it, the server has no way to tell that files are missing.

## How it works

```mermaid
flowchart LR
    D[Family devices] -->|sync| S[Syncthing server]
    S -->|REST API| E[This exporter]
    E -->|metrics| P[Prometheus + alert rules]
    P -->|alerts| A[Alertmanager]
    A --> N[Email, chat, push]
    P --> G[Grafana dashboard]
```

This repository provides the exporter, the alert rules and the dashboard. You bring Syncthing, Prometheus, Alertmanager and, optionally, Grafana.

The exporter uses only the Python standard library. It reads Syncthing's REST API in the background, every 60 seconds by default, so a scrape returns immediately however slow Syncthing is to answer.

Asking Syncthing how complete a device is takes seconds for folders with hundreds of thousands of files. The exporter therefore asks once and then follows Syncthing's `FolderCompletion` events. It asks again when a device connects or disconnects, when Syncthing restarts or events were missed, and once an hour as a safety net.

## Why not Syncthing's own metrics?

Syncthing has a built-in [`/metrics` endpoint](https://docs.syncthing.net/users/metrics.html). It covers the server's side well: throughput, scans, folder state and which devices are connected right now. It does not say when a device was last seen, whether you paused it, how complete each device is per folder, or whether the device still shares the folder. The alerts above need those values, and this exporter reads them from the REST API.

If you want performance metrics, use the built-in endpoint. The two work side by side.

## Files

| File | Purpose |
|---|---|
| `syncthing_exporter.py` | Exporter, serves `:9984/metrics` |
| `Dockerfile` | Image, published to `ghcr.io/jeujeus/syncthing-extended-exporter` |
| `syncthing_alerts.yml` | Prometheus alert rules |
| `grafana/syncthing-dashboard.json` | Grafana dashboard |
| `docker-compose.snippet.yml` | Compose service and Prometheus config |
| `example.env` | Template for `.env` |
| `tests/` | End-to-end test, unit tests and alert rule tests |
| `pyrightconfig.json`, `package.json` | Strict type checking for the Python files (development only) |

## Setup

1. Copy `example.env` to `.env` and set `SYNCTHING_API_KEY` to the key from the Syncthing GUI (Actions → Settings → API Key).
2. Add the service from `docker-compose.snippet.yml` to your compose file, on the same network as Syncthing and Prometheus.
3. Load `syncthing_alerts.yml` in Prometheus and add the scrape job (60s interval).
4. Point Prometheus at your Alertmanager and give Alertmanager a [receiver](https://prometheus.io/docs/alerting/latest/configuration/), such as email or a chat webhook. Without this, alerts only show up in the Prometheus UI.
5. Optional: import `grafana/syncthing-dashboard.json` in Grafana (Dashboards → New → Import) and pick your Prometheus data source.

## Dashboard

`grafana/syncthing-dashboard.json` shows every metric the exporter has. You can filter it by job, instance, folder and device.

![Dashboard with example data: two devices are offline, one folder is in error and one is syncing](grafana/screenshots/dashboard-full-dark.png)

- **Overview**: Syncthing API up, devices connected and offline, folders in error, failed items, system errors, total folder size, bytes still to fetch
- **Devices**: a table with connection, paused, last seen, completion and bytes still needed, and a timeline of connected, offline and paused
- **Folders**: a table with state, failed items, size and bytes still to fetch, and a timeline of each folder's state
- **Sync progress**: completion, bytes and items per device and folder, bytes this server still needs, folder size, and shares that are not active
- **Exporter**: whether Prometheus reaches the exporter and the exporter reaches Syncthing, how old the data is, and how long a collection takes

The panels use the `job` label of the scrape job (`syncthing` in the compose snippet).

## Docker image

CI (`.github/workflows/docker.yml`) builds the image for `linux/amd64`, `linux/arm64` and `linux/arm/v7` and pushes it to GHCR. `main` is tagged `latest` and `main`, `v*` git tags become `1.2.3` and `1.2`, and every build also gets a `sha-…` tag. Pull requests build only and push nothing. Nothing is pushed unless the tests below and a vulnerability scan (no fixable High or Critical findings) pass. Pushed images carry an SBOM and build provenance.

Updates:

- Dependabot (`.github/dependabot.yml`) opens weekly PRs for the Python base image (pinned by digest), the GitHub Actions (pinned to commit SHAs) and the type checker. When the build and tests pass, CI squash-merges the PR and publishes a new image from `main`.
- GitHub does not allow the workflow to merge changes to workflow files, so PRs that update GitHub Actions wait for a manual merge.
- A scheduled weekly rebuild applies Alpine security fixes that land before a new base image does.

Hardening: the image runs as UID 65534, contains no pip or package manager, keeps its code read-only and works on a read-only root filesystem. `GET /healthz` answers without querying Syncthing and backs the image's `HEALTHCHECK`. The compose snippet also drops all capabilities and sets `no-new-privileges` and memory and process limits; the end-to-end test runs the exporter with the same restrictions.

```sh
docker run -d -p 9984:9984 --read-only --cap-drop ALL --security-opt no-new-privileges \
  -e SYNCTHING_URL=https://syncthing:8384 -e SYNCTHING_API_KEY=... -e SYNCTHING_INSECURE=1 \
  ghcr.io/jeujeus/syncthing-extended-exporter:latest
```

## Tests

All of these run in CI on every build. Locally the end-to-end and alert rule tests need Docker, and the Python tests need Python 3.12 or newer. The type check needs Node.js.

- `tests/e2e.py`: starts two real Syncthing instances that share a folder, plus the exporter image, and checks the scraped metrics: connected, offline and paused devices, sync completion, a folder the peer does not share back, a folder in error state, system errors, the unreachable-Syncthing case, and both background and on-scrape collection. It also compares the real response of every Syncthing API call the exporter makes with the type declared for it, so a change in Syncthing's API fails the test. Finally it checks that a quiet collection makes no completion calls, and that a peer that stops sharing a folder is noticed, also after Syncthing restarts. Takes about 20 seconds.
- `tests/completions_test.py`: unit tests for when the exporter trusts events and when it asks Syncthing again.
- `tests/alerts_test.yml`: `promtool` unit tests that feed made-up metrics into `syncthing_alerts.yml` and check which alerts fire, and when.
- Type check: Pyright in strict mode, configured in `pyrightconfig.json`. Pylance in VS Code uses the same file.

```sh
docker build -t syncthing-extended-exporter:test .
python3 tests/e2e.py syncthing-extended-exporter:test

python3 tests/completions_test.py

docker run --rm -v "$PWD":/w -w /w/tests --entrypoint promtool prom/prometheus test rules alerts_test.yml

npm ci && npx pyright
```

## Configuration

| Variable | Default | |
|---|---|---|
| `SYNCTHING_URL` | `http://syncthing:8384` | Syncthing GUI/API address; redirects are not followed, so use `https://` if the GUI requires it |
| `SYNCTHING_API_KEY` | – | Required |
| `SYNCTHING_INSECURE` | `0` | `1` accepts a self-signed certificate |
| `LISTEN_ADDR` / `LISTEN_PORT` | `0.0.0.0` / `9984` | Exporter address |
| `REQUEST_TIMEOUT` | `10` | Seconds per API call |
| `MAX_PARALLEL_REQUESTS` | `4` | Per-folder API calls (folder status, device completion) in flight at once; `1` runs them one by one |
| `COLLECT_INTERVAL` | `60` | Seconds between background collections; `0` queries Syncthing on every scrape instead. `SyncthingExporterStale` fires after 10 minutes without one, so raise its threshold if you set this near that |
| `COMPLETION_REFRESH_INTERVAL` | `3600` | Seconds between full completion queries, with events in between; `0` queries completion on every collection, which is expensive for large folders |

With background collection, `/metrics` serves the result of the last collection, so values can be up to `COLLECT_INTERVAL` seconds old; `syncthing_exporter_last_collect_timestamp_seconds` says when it ran. Until the first collection finishes, `/metrics` waits up to `REQUEST_TIMEOUT` and then answers 503. Several Prometheus servers scraping the same exporter no longer multiply the load on Syncthing.
