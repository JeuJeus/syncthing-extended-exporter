#!/usr/bin/env python3
"""
Minimal Prometheus exporter for Syncthing. Python standard library only.

It asks the Syncthing REST API on every scrape and exposes:
  - per remote device: connected, paused, last seen
  - per folder x device: completion %, bytes/items the device still needs, remote state
  - per folder: state, error count, bytes the server itself still needs
  - global: Syncthing reachable, number of system errors

Configuration (environment variables):
  SYNCTHING_URL        default http://syncthing:8384
  SYNCTHING_API_KEY    required (Syncthing GUI -> Actions -> Settings -> API Key)
  SYNCTHING_INSECURE   "1" to skip TLS verification (self-signed GUI cert)
  LISTEN_ADDR          default 0.0.0.0
  LISTEN_PORT          default 9984
  REQUEST_TIMEOUT      seconds per API call, default 10
"""

import json
import os
import re
import signal
import ssl
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

URL = os.environ.get("SYNCTHING_URL", "http://syncthing:8384").rstrip("/")
API_KEY = os.environ.get("SYNCTHING_API_KEY", "")
INSECURE = os.environ.get("SYNCTHING_INSECURE", "0") == "1"
LISTEN_ADDR = os.environ.get("LISTEN_ADDR", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "9984"))
TIMEOUT = float(os.environ.get("REQUEST_TIMEOUT", "10"))

_ssl_ctx = ssl.create_default_context()
if INSECURE:
    _ssl_ctx.check_hostname = False
    _ssl_ctx.verify_mode = ssl.CERT_NONE


def api(path, **params):
    url = URL + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"X-API-Key": API_KEY})
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=_ssl_ctx) as r:
        return json.loads(r.read() or b"null")


def parse_ts(s):
    """Syncthing timestamps carry nanoseconds; Python handles at most micro."""
    if not s:
        return 0.0
    s = re.sub(r"(\.\d{6})\d+", r"\1", s).replace("Z", "+00:00")
    try:
        ts = datetime.fromisoformat(s).timestamp()
    except ValueError:
        return 0.0
    return max(ts, 0.0)  # "never seen" is 1970-01-01


def esc(v):
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class Metrics:
    def __init__(self):
        self.lines = []
        self.declared = set()

    def add(self, name, help_, value, /, **labels):
        if name not in self.declared:
            self.lines.append(f"# HELP {name} {help_}")
            self.lines.append(f"# TYPE {name} gauge")
            self.declared.add(name)
        lbl = ",".join(f'{k}="{esc(v)}"' for k, v in labels.items())
        self.lines.append(f"{name}{{{lbl}}} {float(value)}" if lbl else f"{name} {float(value)}")

    def text(self):
        return "\n".join(self.lines) + "\n"


FOLDER_STATES = ["idle", "scanning", "scan-waiting", "sync-waiting", "sync-preparing",
                 "syncing", "cleaning", "clean-waiting", "error", "unknown"]
REMOTE_STATES = ["valid", "paused", "notSharing", "unknown"]


def collect():
    m = Metrics()
    start = time.time()
    try:
        my_id = api("/rest/system/status")["myID"]
        devices = api("/rest/config/devices")
        folders = api("/rest/config/folders")
        conns = api("/rest/system/connections").get("connections", {})
        dstats = api("/rest/stats/device") or {}
        syserr = (api("/rest/system/error") or {}).get("errors") or []
    except Exception as e:  # noqa: BLE001
        print(f"scrape failed: {e}", file=sys.stderr)
        m.add("syncthing_up", "1 if the Syncthing API answered", 0)
        return m.text()

    m.add("syncthing_up", "1 if the Syncthing API answered", 1)
    m.add("syncthing_system_errors", "Entries in Syncthing's system error list", len(syserr))

    names = {}
    for d in devices:
        did = d["deviceID"]
        if did == my_id:
            continue
        name = d.get("name") or did[:7]
        names[did] = name
        c = conns.get(did, {})
        m.add("syncthing_device_connected", "1 if the remote device is connected",
              1 if c.get("connected") else 0, device_id=did, name=name)
        m.add("syncthing_device_paused", "1 if the device is paused on this server",
              1 if d.get("paused") else 0, device_id=did, name=name)
        m.add("syncthing_device_last_seen_timestamp_seconds",
              "Unix time the device was last seen (0 = never)",
              parse_ts(dstats.get(did, {}).get("lastSeen")), device_id=did, name=name)

    for f in folders:
        fid, label = f["id"], f.get("label") or f["id"]
        fl = dict(folder=fid, folder_label=label)
        m.add("syncthing_folder_paused", "1 if the folder is paused", 1 if f.get("paused") else 0, **fl)
        if f.get("paused"):
            continue
        try:
            st = api("/rest/db/status", folder=fid)
            state = st.get("state") or "unknown"
            for s in FOLDER_STATES:
                m.add("syncthing_folder_state", "Current folder state (1 = active state)",
                      1 if s == state else 0, state=s, **fl)
            m.add("syncthing_folder_errors", "Items that failed to sync in this folder",
                  st.get("errors", st.get("pullErrors", 0)) or 0, **fl)
            m.add("syncthing_folder_need_bytes", "Bytes this server still needs to fetch",
                  st.get("needBytes", 0), **fl)
            m.add("syncthing_folder_global_bytes", "Total size of the folder (global state)",
                  st.get("globalBytes", 0), **fl)
        except Exception as e:  # noqa: BLE001
            print(f"folder {fid}: {e}", file=sys.stderr)

        for fd in f.get("devices", []):
            did = fd["deviceID"]
            if did == my_id:
                continue
            dl = dict(device_id=did, name=names.get(did, did[:7]), **fl)
            try:
                comp = api("/rest/db/completion", folder=fid, device=did)
            except Exception as e:  # noqa: BLE001
                print(f"completion {fid}/{did[:7]}: {e}", file=sys.stderr)
                continue
            m.add("syncthing_device_folder_completion_percent",
                  "How in sync the remote device is with the folder (0-100)",
                  comp.get("completion", 0), **dl)
            m.add("syncthing_device_folder_need_bytes", "Bytes the remote device still needs",
                  comp.get("needBytes", 0), **dl)
            m.add("syncthing_device_folder_need_items", "Items the remote device still needs",
                  comp.get("needItems", 0) + comp.get("needDeletes", 0), **dl)
            rs = comp.get("remoteState", "unknown")
            for s in REMOTE_STATES:
                m.add("syncthing_device_folder_remote_state",
                      "Whether the remote device shares the folder back (1 = active state)",
                      1 if s == rs else 0, state=s, **dl)

    m.add("syncthing_exporter_scrape_duration_seconds", "Time spent querying Syncthing",
          time.time() - start)
    return m.text()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/healthz":  # liveness only; does not query Syncthing
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path != "/metrics":
            self.send_response(404)
            self.end_headers()
            return
        body = collect().encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    if not API_KEY:
        sys.exit("SYNCTHING_API_KEY is not set")
    # As PID 1 in a container, SIGTERM is ignored unless handled.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    print(f"serving on {LISTEN_ADDR}:{LISTEN_PORT}/metrics, querying {URL}", file=sys.stderr)
    ThreadingHTTPServer((LISTEN_ADDR, LISTEN_PORT), Handler).serve_forever()
