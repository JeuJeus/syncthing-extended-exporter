#!/usr/bin/env python3
"""
End-to-end test: real Syncthing instances, real exporter image, real scrape.

Setup (all containers on one private docker network):
  st-a       Syncthing the exporter watches
  st-b       Syncthing peer of st-a; shares folder "shared" both ways
  ghost      device known to st-a that never connects (made-up ID)
  parked     device known to st-a, paused
  exporter   the image under test, pointed at st-a
  exporter-down  the same image, pointed at nothing

st-a also offers folder "only-a" to st-b, which st-b never accepts, so st-a
sees st-b as "notSharing" for it. Folder "broken" on st-a is not writable
for Syncthing, so it cannot create the folder marker and goes into error state.

Usage: tests/e2e.py [IMAGE]   (default: syncthing-extended-exporter:test)
Needs docker. SYNCTHING_IMAGE overrides the Syncthing image.
"""

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import uuid

IMAGE = sys.argv[1] if len(sys.argv) > 1 else "syncthing-extended-exporter:test"
ST_IMAGE = os.environ.get("SYNCTHING_IMAGE", "syncthing/syncthing:latest")
RUN = "e2e-" + uuid.uuid4().hex[:8]
NET = RUN
KEY = "e2e-" + uuid.uuid4().hex
TIMEOUT = 120
# Same restrictions as docker-compose.snippet.yml: the image must work under them.
HARDENED = ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--memory", "64m", "--pids-limit", "64"]

failures = []


def sh(*args, check=True):
    r = subprocess.run(args, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} failed:\n{r.stdout}{r.stderr}")
    return r.stdout.strip()


def name(n):
    return f"{RUN}-{n}"


def host_port(container, port):
    # "127.0.0.1:49153" (possibly several lines, e.g. IPv6)
    out = sh("docker", "port", name(container), str(port)).splitlines()[0]
    return out.rsplit(":", 1)[1]


def http(url, method="GET", body=None, key=KEY):
    data = body.encode() if isinstance(body, str) else (
        json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"X-API-Key": key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {url}: {e.code} {e.read().decode(errors='replace')}") from e


class Syncthing:
    def __init__(self, short):
        self.short = short
        sh("docker", "run", "-d", "--name", name(short), "--network", NET,
           "--network-alias", short, "-e", f"STGUIAPIKEY={KEY}",
           "-p", "127.0.0.1::8384", ST_IMAGE)
        self.base = None

    def add(self, kind, *items):
        for item in items:
            self.api(f"/rest/config/{kind}", "POST", item)

    def api(self, path, method="GET", body=None):
        raw = http(self.base + path, method, body)
        return json.loads(raw) if raw else None

    def wait_ready(self):
        self.base = f"http://127.0.0.1:{host_port(self.short, 8384)}"
        wait(lambda: self.api("/rest/system/status")["myID"], f"{self.short} API")
        self.id = self.api("/rest/system/status")["myID"]

    def mkdir(self, path, writable=True):
        """Folder directory. A root-owned one keeps Syncthing from creating its
        .stfolder marker, which puts the folder in error state."""
        user = ["-u", "1000:1000"] if writable else []
        sh("docker", "exec", *user, name(self.short), "mkdir", "-p", path)


def wait(fn, what, timeout=TIMEOUT):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(0.5)
    raise RuntimeError(f"timed out waiting for {what}" + (f" (last error: {last})" if last else ""))


def generate_ids(n):
    """n fresh device IDs from one container run. The ID is only printed in
    the log (stdout or stderr, depending on version)."""
    script = "; ".join(f"syncthing generate --home /tmp/gen{i}" for i in range(n))
    r = subprocess.run(["docker", "run", "--rm", "--entrypoint", "sh", ST_IMAGE, "-c", script],
                       capture_output=True, text=True)
    ids = re.findall(r"[A-Z2-7]{7}(?:-[A-Z2-7]{7}){7}", r.stdout + r.stderr)
    if len(set(ids)) != n:
        raise RuntimeError(f"could not generate {n} device IDs:\n{r.stdout}{r.stderr}")
    return list(dict.fromkeys(ids))


def parse_metrics(text):
    """{(name, frozenset(labels)): value}"""
    out = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        m = re.match(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})? (\S+)$', line)
        if not m:
            raise AssertionError(f"unparseable metrics line: {line!r}")
        labels = dict(re.findall(r'(\w+)="((?:[^"\\]|\\.)*)"', m.group(2) or ""))
        out[(m.group(1), frozenset(labels.items()))] = float(m.group(3))
    return out


def get(metrics, metric, **labels):
    """Value of the one series of `metric` whose labels include `labels`."""
    hits = [v for (n, lbl), v in metrics.items()
            if n == metric and set(labels.items()) <= set(lbl)]
    if len(hits) != 1:
        raise AssertionError(f"{metric}{labels}: expected 1 series, found {len(hits)}")
    return hits[0]


def check(desc, fn):
    try:
        ok = fn()
    except AssertionError as e:
        ok, desc = False, f"{desc}: {e}"
    print(("PASS " if ok else "FAIL ") + desc)
    if not ok:
        failures.append(desc)


def scrape(port):
    return http(f"http://127.0.0.1:{port}/metrics", key="").decode()


def main():
    sh("docker", "network", "create", NET)
    try:
        run()
    except Exception:
        for c in ("st-a", "st-b", "exporter", "exporter-down"):
            r = subprocess.run(["docker", "logs", "--tail", "30", name(c)],
                               capture_output=True, text=True)
            print(f"--- logs {c} ---\n{r.stdout}{r.stderr}", file=sys.stderr)
        raise
    finally:
        ids = sh("docker", "ps", "-aq", "--filter", f"name={RUN}-", check=False).split()
        if ids:
            sh("docker", "rm", "-f", *ids, check=False)
        sh("docker", "network", "rm", NET, check=False)
    if failures:
        print(f"\n{len(failures)} check(s) failed", file=sys.stderr)
        sys.exit(1)
    print("\nall checks passed")


def run():
    ghost_id, parked_id = generate_ids(2)
    a, b = Syncthing("st-a"), Syncthing("st-b")
    a.wait_ready()
    b.wait_ready()

    # Keep everything on the docker network and fast.
    opts = {"globalAnnounceEnabled": False, "localAnnounceEnabled": False,
            "relaysEnabled": False, "natEnabled": False, "urAccepted": -1,
            "reconnectionIntervalS": 2}
    for s in (a, b):
        s.api("/rest/config/options", "PATCH", opts)
    # Replace startup noise ("Failed to open browser") with one known error.
    a.api("/rest/system/error/clear", "POST")
    a.api("/rest/system/error", "POST", "e2e test error")

    a.add("devices",
        {"deviceID": b.id, "name": "st-b", "addresses": ["tcp://st-b:22000"]},
        {"deviceID": ghost_id, "name": "ghost", "addresses": ["tcp://192.0.2.1:22000"]},
        {"deviceID": parked_id, "name": "parked", "paused": True, "addresses": ["dynamic"]},
    )
    b.add("devices",
        {"deviceID": a.id, "name": "st-a", "addresses": ["tcp://st-a:22000"]},
    )

    for s in (a, b):
        s.mkdir("/var/syncthing/shared")
    a.mkdir("/var/syncthing/only-a")
    a.mkdir("/var/syncthing/broken", writable=False)
    a.add("folders",
        {"id": "shared", "label": "Shared", "path": "/var/syncthing/shared",
         "devices": [{"deviceID": b.id}, {"deviceID": ghost_id}], "rescanIntervalS": 5},
        {"id": "only-a", "label": "Only A", "path": "/var/syncthing/only-a",
         "devices": [{"deviceID": b.id}], "rescanIntervalS": 5},
        {"id": "broken", "label": "Broken", "path": "/var/syncthing/broken",
         "rescanIntervalS": 5},
    )
    b.add("folders",
        {"id": "shared", "label": "Shared", "path": "/var/syncthing/shared",
         "devices": [{"deviceID": a.id}], "rescanIntervalS": 5},
    )

    sh("docker", "run", "-d", "--name", name("exporter"), "--network", NET, *HARDENED,
       "-e", "SYNCTHING_URL=http://st-a:8384", "-e", f"SYNCTHING_API_KEY={KEY}",
       "-p", "127.0.0.1::9984", IMAGE)
    sh("docker", "run", "-d", "--name", name("exporter-down"), "--network", NET, *HARDENED,
       "-e", "SYNCTHING_URL=http://127.0.0.1:1", "-e", "SYNCTHING_API_KEY=x",
       "-p", "127.0.0.1::9984", IMAGE)

    port = wait(lambda: host_port("exporter", 9984), "exporter port")
    port_down = wait(lambda: host_port("exporter-down", 9984), "exporter-down port")

    # A file written on st-b must arrive on st-a.
    payload = "hello from st-b\n" * 1000
    sh("docker", "exec", "-u", "1000:1000", name("st-b"), "sh", "-c",
       f"printf '%s' '{payload}' > /var/syncthing/shared/hello.txt")
    b.api("/rest/db/scan?folder=shared", "POST")
    wait(lambda: subprocess.run(["docker", "exec", name("st-a"), "test", "-f",
                                 "/var/syncthing/shared/hello.txt"]).returncode == 0,
         "hello.txt to sync from st-b to st-a")

    expected = [
        ("syncthing_device_connected", dict(name="st-b"), 1),
        ("syncthing_device_folder_completion_percent", dict(name="st-b", folder="shared"), 100),
        ("syncthing_device_folder_remote_state",
         dict(name="st-b", folder="only-a", state="notSharing"), 1),
        ("syncthing_folder_state", dict(folder="shared", state="idle"), 1),
        ("syncthing_folder_need_bytes", dict(folder="shared"), 0),
        ("syncthing_folder_state", dict(folder="broken", state="error"), 1),
    ]

    def settled():
        m = parse_metrics(scrape(port))
        for metric, labels, value in expected:
            got = get(m, metric, **labels)
            if got != value:
                raise AssertionError(f"{metric}{labels} is {got}, want {value}")
        return m
    m = wait(settled, "exporter to report st-a and st-b in sync")

    print(f"scraped {len(m)} series from the exporter\n")
    check("syncthing_up is 1", lambda: get(m, "syncthing_up") == 1)
    check("system errors counted",
          lambda: get(m, "syncthing_system_errors") == len(a.api("/rest/system/error")["errors"])
          and get(m, "syncthing_system_errors") >= 1)
    check("own device is not listed",
          lambda: not any(n == "syncthing_device_connected" and ("device_id", a.id) in lbl
                          for n, lbl in m))
    check("st-b connected", lambda: get(m, "syncthing_device_connected", name="st-b") == 1)
    check("st-b last seen recently",
          lambda: time.time() - get(m, "syncthing_device_last_seen_timestamp_seconds",
                                    name="st-b") < 600)
    check("ghost not connected", lambda: get(m, "syncthing_device_connected", name="ghost") == 0)
    check("ghost never seen",
          lambda: get(m, "syncthing_device_last_seen_timestamp_seconds", name="ghost") == 0)
    check("ghost not paused", lambda: get(m, "syncthing_device_paused", name="ghost") == 0)
    check("parked paused", lambda: get(m, "syncthing_device_paused", name="parked") == 1)
    check("parked not connected",
          lambda: get(m, "syncthing_device_connected", name="parked") == 0)
    check("folder label exported",
          lambda: get(m, "syncthing_folder_paused", folder="shared",
                      folder_label="Shared") == 0)
    check("shared folder idle",
          lambda: get(m, "syncthing_folder_state", folder="shared", state="idle") == 1)
    check("exactly one active folder state",
          lambda: sum(v for (n, lbl), v in m.items()
                      if n == "syncthing_folder_state" and ("folder", "shared") in lbl) == 1)
    check("folder without marker is in error state",
          lambda: get(m, "syncthing_folder_state", folder="broken", state="error") == 1
          and get(m, "syncthing_folder_state", folder="broken", state="idle") == 0)
    check("shared folder has no errors",
          lambda: get(m, "syncthing_folder_errors", folder="shared") == 0)
    check("shared folder needs nothing",
          lambda: get(m, "syncthing_folder_need_bytes", folder="shared") == 0)
    check("shared folder global size includes the synced file",
          lambda: get(m, "syncthing_folder_global_bytes", folder="shared") >= len(payload))
    check("st-b 100% on shared",
          lambda: get(m, "syncthing_device_folder_completion_percent",
                      name="st-b", folder="shared") == 100)
    check("st-b needs nothing on shared",
          lambda: get(m, "syncthing_device_folder_need_bytes", name="st-b", folder="shared") == 0
          and get(m, "syncthing_device_folder_need_items", name="st-b", folder="shared") == 0)
    check("st-b shares shared back",
          lambda: get(m, "syncthing_device_folder_remote_state",
                      name="st-b", folder="shared", state="valid") == 1)
    check("st-b does not share only-a",
          lambda: get(m, "syncthing_device_folder_remote_state",
                      name="st-b", folder="only-a", state="notSharing") == 1)
    check("ghost has completion series on shared",
          lambda: get(m, "syncthing_device_folder_remote_state",
                      name="ghost", folder="shared", state="valid") == 0)
    check("scrape duration exported",
          lambda: get(m, "syncthing_exporter_scrape_duration_seconds") > 0)

    down = wait(lambda: parse_metrics(scrape(port_down)), "exporter-down to answer")
    check("unreachable Syncthing gives syncthing_up 0", lambda: get(down, "syncthing_up") == 0)
    check("unreachable Syncthing exports nothing else", lambda: len(down) == 1)

    check("unknown path is 404", lambda: status(f"http://127.0.0.1:{port}/") == 404)
    check("/healthz is 200", lambda: status(f"http://127.0.0.1:{port_down}/healthz") == 200)
    check("container healthcheck reports healthy",
          lambda: wait(lambda: sh("docker", "inspect", "-f", "{{.State.Health.Status}}",
                                  name("exporter")) == "healthy", "healthcheck", 30))
    check("docker stop exits cleanly and fast", lambda: stops_cleanly("exporter"))


def stops_cleanly(container):
    start = time.time()
    sh("docker", "stop", "-t", "5", name(container))
    code = sh("docker", "inspect", "-f", "{{.State.ExitCode}}", name(container))
    return code == "0" and time.time() - start < 3


def status(url):
    try:
        urllib.request.urlopen(url, timeout=5)
        return 200
    except urllib.error.HTTPError as e:
        return e.code


if __name__ == "__main__":
    main()
