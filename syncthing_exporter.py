#!/usr/bin/env python3
"""
Minimal Prometheus exporter for Syncthing. Python 3.15, standard library only.

Purpose: alert the operator of a Syncthing server when devices they don't
control (e.g. the family's phones and laptops) stop backing up to it. The
metrics feed the rules in syncthing_alerts.yml.

It queries the Syncthing REST API in the background every COLLECT_INTERVAL
seconds (or on every scrape, with COLLECT_INTERVAL=0) and exposes:
  - per remote device: connected, paused, last seen
  - per folder x device: completion %, bytes/items the device still needs, remote state
  - per folder: state, error count, bytes the server itself still needs
  - global: Syncthing reachable, number of system errors

Configuration (environment variables):
  SYNCTHING_URL        default http://syncthing:8384; redirects are not followed
  SYNCTHING_API_KEY    required (Syncthing GUI -> Actions -> Settings -> API Key)
  SYNCTHING_INSECURE   "1" to skip TLS verification (self-signed GUI cert)
  LISTEN_ADDR          default 0.0.0.0
  LISTEN_PORT          default 9984
  REQUEST_TIMEOUT      seconds per API call, default 10
  MAX_PARALLEL_REQUESTS  per-folder API calls in flight at once, default 4
  COLLECT_INTERVAL     seconds between background collections, default 60;
                       0 queries Syncthing on every scrape instead
  COMPLETION_REFRESH_INTERVAL  seconds between full completion queries, default
                       3600; in between, completion comes from Syncthing's
                       events. 0 queries it on every collection instead

Structure: fetch raw API data (the only I/O), turn it into Samples with pure
functions, render the Samples as Prometheus text.
"""

import http.client
import json
import os
import re
import signal
import ssl
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import chain
from types import FrameType
from typing import Any, NamedTuple, TypedDict

# --- configuration -----------------------------------------------------------


@dataclass(frozen=True)
class Config:
    url: str
    api_key: str
    insecure: bool
    listen_addr: str
    listen_port: int
    timeout: float
    parallel: int
    interval: float
    refresh: float


def load_config(env: Mapping[str, str]) -> Config:
    return Config(
        url=env.get("SYNCTHING_URL", "http://syncthing:8384").rstrip("/"),
        api_key=env.get("SYNCTHING_API_KEY", ""),
        insecure=env.get("SYNCTHING_INSECURE", "0") == "1",
        listen_addr=env.get("LISTEN_ADDR", "0.0.0.0"),
        listen_port=int(env.get("LISTEN_PORT", "9984")),
        timeout=float(env.get("REQUEST_TIMEOUT", "10")),
        parallel=max(int(env.get("MAX_PARALLEL_REQUESTS", "4")), 1),
        interval=max(float(env.get("COLLECT_INTERVAL", "60")), 0.0),
        refresh=max(float(env.get("COMPLETION_REFRESH_INTERVAL", "3600")), 0.0),
    )


# --- Syncthing API responses -------------------------------------------------
#
# Only the fields the exporter reads. They describe current Syncthing, and
# tests/e2e.py checks them against a real one. Nothing is checked at runtime:
# the code below falls back to defaults for fields older versions don't send.


class SystemStatus(TypedDict):
    myID: str
    startTime: str


class DeviceConfig(TypedDict):
    deviceID: str
    name: str
    paused: bool


class FolderDevice(TypedDict):
    deviceID: str


class FolderConfig(TypedDict):
    id: str
    label: str
    paused: bool
    devices: list[FolderDevice]


class Connection(TypedDict):
    connected: bool


class Connections(TypedDict):
    connections: dict[str, Connection]  # by device ID


class DeviceStats(TypedDict):
    lastSeen: str


class SystemError(TypedDict):
    when: str
    message: str


class SystemErrors(TypedDict):
    errors: list[SystemError] | None


class FolderStatus(TypedDict):
    state: str
    errors: int
    pullErrors: int  # older name of errors
    needBytes: int
    globalBytes: int


class Completion(TypedDict):
    completion: float
    needBytes: int
    needItems: int
    needDeletes: int
    remoteState: str


class FolderCompletion(Completion):
    folder: str
    device: str


class CompletionEvent(TypedDict):
    id: int  # counts up by 1 from 1, restarts with Syncthing
    data: FolderCompletion


# --- metric model ------------------------------------------------------------

HELP = {
    "syncthing_up": "1 if the Syncthing API answered",
    "syncthing_system_errors": "Entries in Syncthing's system error list",
    "syncthing_device_connected": "1 if the remote device is connected",
    "syncthing_device_paused": "1 if the device is paused on this server",
    "syncthing_device_last_seen_timestamp_seconds": "Unix time the device was last seen (0 = never)",
    "syncthing_folder_paused": "1 if the folder is paused",
    "syncthing_folder_state": "Current folder state (1 = active state)",
    "syncthing_folder_errors": "Items that failed to sync in this folder",
    "syncthing_folder_need_bytes": "Bytes this server still needs to fetch",
    "syncthing_folder_global_bytes": "Total size of the folder (global state)",
    "syncthing_device_folder_completion_percent":
        "How in sync the remote device is with the folder (0-100)",
    "syncthing_device_folder_need_bytes": "Bytes the remote device still needs",
    "syncthing_device_folder_need_items": "Items the remote device still needs",
    "syncthing_device_folder_remote_state":
        "Whether the remote device shares the folder back (1 = active state)",
    "syncthing_exporter_scrape_duration_seconds": "Time spent querying Syncthing",
    "syncthing_exporter_last_collect_timestamp_seconds":
        "Unix time the served data was collected (background collection only)",
}

FOLDER_STATES = ("idle", "scanning", "scan-waiting", "sync-waiting", "sync-preparing",
                 "syncing", "cleaning", "clean-waiting", "error", "unknown")
REMOTE_STATES = ("valid", "paused", "notSharing", "unknown")


class Sample(NamedTuple):
    name: str
    value: float
    labels: tuple[tuple[str, str], ...] = ()


def sample(name: str, value: float, /, **labels: str) -> Sample:
    return Sample(name, float(value), tuple(labels.items()))


def flag(value: object) -> int:
    return 1 if value else 0


def one_hot(name: str, active: str, states: Iterable[str], /, **labels: str) -> list[Sample]:
    """One series per possible state, 1 for the active one."""
    return [sample(name, flag(s == active), state=s, **labels) for s in states]


# --- pure transformations: API data -> samples -------------------------------


def parse_ts(s: str | None) -> float:
    """Unix time of a Syncthing timestamp; 0 for missing, invalid or "never"."""
    if not s:
        return 0.0
    # Syncthing sends nanoseconds; fromisoformat takes at most microseconds.
    iso = re.sub(r"(\.\d{6})\d+", r"\1", s).replace("Z", "+00:00")
    try:
        return max(datetime.fromisoformat(iso).timestamp(), 0.0)  # never = 1970-01-01
    except ValueError:
        return 0.0


def device_names(devices: list[DeviceConfig], my_id: str) -> dict[str, str]:
    """Remote device ID -> display name (configured name or short ID)."""
    return {d["deviceID"]: d.get("name") or d["deviceID"][:7]
            for d in devices if d["deviceID"] != my_id}


def device_samples(devices: list[DeviceConfig], names: dict[str, str],
                   connections: dict[str, Connection],
                   stats: dict[str, DeviceStats]) -> list[Sample]:
    def for_device(d: DeviceConfig) -> list[Sample]:
        did = d["deviceID"]
        connection, seen = connections.get(did), stats.get(did)
        labels = dict(device_id=did, name=names[did])
        return [
            sample("syncthing_device_connected",
                   flag(connection and connection.get("connected")), **labels),
            sample("syncthing_device_paused", flag(d.get("paused")), **labels),
            sample("syncthing_device_last_seen_timestamp_seconds",
                   parse_ts(seen.get("lastSeen") if seen else None), **labels),
        ]
    return list(chain.from_iterable(for_device(d) for d in devices if d["deviceID"] in names))


def folder_labels(folder: FolderConfig) -> dict[str, str]:
    return dict(folder=folder["id"], folder_label=folder.get("label") or folder["id"])


def folder_status_samples(status: FolderStatus, labels: dict[str, str]) -> list[Sample]:
    return [
        *one_hot("syncthing_folder_state", status.get("state") or "unknown",
                 FOLDER_STATES, **labels),
        sample("syncthing_folder_errors",
               status.get("errors", status.get("pullErrors", 0)) or 0, **labels),
        sample("syncthing_folder_need_bytes", status.get("needBytes", 0), **labels),
        sample("syncthing_folder_global_bytes", status.get("globalBytes", 0), **labels),
    ]


def completion_samples(completion: Completion, labels: dict[str, str]) -> list[Sample]:
    return [
        sample("syncthing_device_folder_completion_percent",
               completion.get("completion", 0), **labels),
        sample("syncthing_device_folder_need_bytes", completion.get("needBytes", 0), **labels),
        sample("syncthing_device_folder_need_items",
               completion.get("needItems", 0) + completion.get("needDeletes", 0), **labels),
        *one_hot("syncthing_device_folder_remote_state",
                 completion.get("remoteState", "unknown"), REMOTE_STATES, **labels),
    ]


# --- rendering ---------------------------------------------------------------


def escape(v: str) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def render_line(s: Sample) -> str:
    labels = ",".join(f'{k}="{escape(v)}"' for k, v in s.labels)
    return f"{s.name}{{{labels}}} {s.value}" if labels else f"{s.name} {s.value}"


def render(samples: Iterable[Sample]) -> str:
    """Prometheus text format; all series of a metric grouped under one header,
    metrics in order of first appearance."""
    by_name: dict[str, list[Sample]] = {}
    for s in samples:
        by_name.setdefault(s.name, []).append(s)
    lines = chain.from_iterable(
        [f"# HELP {name} {HELP[name]}", f"# TYPE {name} gauge", *map(render_line, group)]
        for name, group in by_name.items())
    return "\n".join(lines) + "\n"


# --- I/O: Syncthing API ------------------------------------------------------


class Api:
    """The Syncthing API calls the exporter makes, with their response types."""

    def __init__(self, get: Callable[..., Any]):
        self._get = get

    def system_status(self) -> SystemStatus:
        return self._get("/rest/system/status")

    def devices(self) -> list[DeviceConfig]:
        return self._get("/rest/config/devices")

    def folders(self) -> list[FolderConfig]:
        return self._get("/rest/config/folders")

    def connections(self) -> Connections:
        return self._get("/rest/system/connections")

    def device_stats(self) -> dict[str, DeviceStats] | None:
        return self._get("/rest/stats/device")

    def system_errors(self) -> SystemErrors:
        return self._get("/rest/system/error")

    def folder_status(self, folder: str) -> FolderStatus:
        return self._get("/rest/db/status", folder=folder)

    def completion(self, folder: str, device: str) -> Completion:
        return self._get("/rest/db/completion", folder=folder, device=device)

    def completion_events(self, since: int) -> list[CompletionEvent]:
        """Buffered events with an ID above `since`, without waiting for new ones."""
        return self._get("/rest/events", events="FolderCompletion", since=str(since), timeout="0")


class ApiError(Exception):
    pass


def make_api(cfg: Config) -> Api:
    """Keeps connections open between calls: a new one per call, with its TLS
    handshake, costs Syncthing more than most of the calls themselves.
    Redirects are not followed, so the API key only ever goes to cfg.url."""
    url = urllib.parse.urlsplit(cfg.url)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError(f"SYNCTHING_URL must be http:// or https://host[:port]: {cfg.url}")
    ctx = ssl.create_default_context()
    if cfg.insecure:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    idle: list[http.client.HTTPConnection] = []  # at most cfg.parallel kept
    lock = threading.Lock()

    # An explicit port: given none, http.client reads one from an IPv6 host.
    host, port = url.hostname, url.port or (443 if url.scheme == "https" else 80)

    def connect() -> http.client.HTTPConnection:
        if url.scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=cfg.timeout, context=ctx)
        return http.client.HTTPConnection(host, port, timeout=cfg.timeout)

    def request(conn: http.client.HTTPConnection, target: str) -> Any:
        conn.request("GET", target, headers={"X-API-Key": cfg.api_key})
        r = conn.getresponse()
        body = r.read()
        if r.status != 200:
            where = f" to {r.getheader('Location')}" if 300 <= r.status < 400 else ""
            raise ApiError(f"HTTP {r.status} {r.reason}{where}")
        return json.loads(body or b"null")

    def on(conn: http.client.HTTPConnection, target: str) -> Any:
        """The answer, after which conn is idle again, or closed if there are enough."""
        try:
            result = request(conn, target)
        except BaseException:
            conn.close()
            raise
        with lock:
            if len(idle) < cfg.parallel:
                idle.append(conn)
                return result
        conn.close()
        return result

    def get(path: str, **params: str) -> Any:
        target = url.path + path + ("?" + urllib.parse.urlencode(params) if params else "")
        with lock:
            reused = idle.pop() if idle else None
        if reused is not None:
            try:
                return on(reused, target)
            except (ConnectionError, ssl.SSLError, http.client.HTTPException):
                pass  # Syncthing may have closed it while idle; a fresh one decides
        return on(connect(), target)
    return Api(get)


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def attempt(what: str, fn: Callable[[], list[Sample]]) -> list[Sample]:
    """Samples from fn, or none (logged) if one optional API call fails."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        log(f"{what}: {e}")
        return []


# --- completion, kept up to date by events -----------------------------------

type Share = tuple[str, str]  # folder ID, device ID


class Completions:
    """Completion per folder and device. Asking Syncthing for it is expensive:
    it compares the device's index with every file in the folder. Syncthing
    also publishes it as an event whenever it changes, so this keeps the last
    value and only asks when there is none it can trust."""

    def __init__(self, api: Api, refresh: float, clock: Callable[[], float] = time.monotonic):
        self._api, self._refresh, self._clock = api, refresh, clock
        self._lock = threading.Lock()  # scrapes can overlap with COLLECT_INTERVAL=0
        self._known: dict[Share, Completion] = {}
        self._connected: dict[str, bool] = {}
        self._start_time: str | None = None  # of the Syncthing process
        self._last_event = 0
        self._refreshed = 0.0
        self._version = 0  # changes with every update

    def update(self, start_time: str | None, connected: dict[str, bool],
               shares: set[Share]) -> None:
        """Applies new events and forgets what can no longer be trusted.
        Call once per collection, before `get`."""
        if not self._refresh:
            return
        with self._lock:
            self._version += 1
            if not self._apply_events(start_time) or self._refresh_due():
                self._known.clear()
                self._refreshed = self._clock()
            # No event is guaranteed when a device disconnects.
            self._known = {
                (fid, did): c for (fid, did), c in self._known.items()
                if (fid, did) in shares and connected.get(did) == self._connected.get(did)}
            self._connected = connected

    def _refresh_due(self) -> bool:
        return self._clock() - self._refreshed >= self._refresh

    def _apply_events(self, start_time: str | None) -> bool:
        """False if events may have been missed."""
        same_process = start_time is not None and start_time == self._start_time
        since = self._last_event if same_process else 0
        try:
            events = self._api.completion_events(since) or []
        except Exception as e:  # noqa: BLE001
            log(f"completion events: {e}")
            self._start_time = None  # start over next time
            return False
        self._start_time = start_time
        self._last_event = events[-1]["id"] if events else since
        # Syncthing only buffers the latest events; a gap means some are lost.
        if not same_process or self._last_event != since + len(events):
            return False
        for event in events:
            data = event["data"]
            self._known[data["folder"], data["device"]] = data
        return True

    def get(self, folder: str, device: str) -> Completion:
        with self._lock:
            known, version = self._known.get((folder, device)), self._version
        if known is not None:
            return known
        completion = self._api.completion(folder, device)
        with self._lock:
            # An overlapping scrape may have seen a newer event in the meantime.
            if self._refresh and version == self._version:
                self._known[folder, device] = completion
        return completion


type Task = Callable[[], list[Sample]]


def remote_devices(folder: FolderConfig, my_id: str) -> list[str]:
    return [d["deviceID"] for d in folder.get("devices", []) if d["deviceID"] != my_id]


def folder_tasks(api: Api, completions: Completions, folder: FolderConfig, my_id: str,
                 names: dict[str, str]) -> list[Task]:
    """The work for one folder as independent tasks: its status, and its
    completion per remote device. Each task never raises."""
    labels = folder_labels(folder)
    paused = sample("syncthing_folder_paused", flag(folder.get("paused")), **labels)
    if folder.get("paused"):
        return [lambda: [paused]]
    fid = folder["id"]

    def status() -> list[Sample]:
        return [paused, *attempt(f"folder {fid}", lambda: folder_status_samples(
            api.folder_status(fid), labels))]

    def completion(did: str) -> Task:
        return lambda: attempt(f"completion {fid}/{did[:7]}", lambda: completion_samples(
            completions.get(fid, did),
            dict(device_id=did, name=names.get(did, did[:7]), **labels)))

    return [status, *map(completion, remote_devices(folder, my_id))]


def run_parallel(tasks: list[Task], workers: int) -> list[Sample]:
    """Results of all tasks, in task order, with at most `workers` running at once."""
    def run(task: Task) -> list[Sample]:
        return task()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(chain.from_iterable(pool.map(run, tasks)))


def collect(api: Api, completions: Completions, parallel: int = 1) -> list[Sample]:
    start = time.time()
    try:
        system = api.system_status()
        my_id = system["myID"]
        devices = api.devices()
        folders = api.folders()
        connections = api.connections().get("connections", {})
        stats = api.device_stats() or {}
        errors = api.system_errors().get("errors") or []
    except Exception as e:  # noqa: BLE001
        log(f"scrape failed: {e}")
        return [sample("syncthing_up", 0)]

    names = device_names(devices, my_id)
    completions.update(
        system.get("startTime"),
        {did: bool(c.get("connected")) for did, c in connections.items()},
        {(f["id"], did) for f in folders if not f.get("paused")
         for did in remote_devices(f, my_id)})
    tasks = list(chain.from_iterable(
        folder_tasks(api, completions, f, my_id, names) for f in folders))
    return [
        sample("syncthing_up", 1),
        sample("syncthing_system_errors", len(errors)),
        *device_samples(devices, names, connections, stats),
        *run_parallel(tasks, parallel),
        sample("syncthing_exporter_scrape_duration_seconds", time.time() - start),
    ]


# --- background collection ---------------------------------------------------


class Collector:
    """Calls `collect` every `interval` seconds in a daemon thread and keeps
    the latest result, rendered, so scrapes never wait for Syncthing."""

    def __init__(self, collect: Callable[[], list[Sample]], interval: float):
        self._collect, self._interval = collect, interval
        self._latest: bytes | None = None
        self._ready = threading.Event()

    def start(self) -> Collector:
        threading.Thread(target=self._loop, name="collector", daemon=True).start()
        return self

    def _loop(self) -> None:
        while True:
            start = time.monotonic()
            self.run_once()
            time.sleep(max(self._interval - (time.monotonic() - start), 0))

    def run_once(self) -> None:
        # Nothing may escape: a dead thread would keep serving the last result,
        # syncthing_up 1 included, and silence every alert.
        try:
            samples = self._collect()
            self._latest = render(
                [*samples, sample("syncthing_exporter_last_collect_timestamp_seconds", time.time())]
            ).encode()
        except Exception as e:  # noqa: BLE001  keep serving the previous result
            log(f"collection failed: {e}")
            return
        self._ready.set()

    def latest(self, wait: float) -> bytes | None:
        """The last rendered result; before the first one, waits up to `wait` seconds."""
        self._ready.wait(wait)
        return self._latest


# --- HTTP server -------------------------------------------------------------

type Response = tuple[int, dict[str, str], bytes]
METRICS_TYPE = {"Content-Type": "text/plain; version=0.0.4"}


def make_handler(routes: Mapping[str, Callable[[], Response]]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            route = routes.get(self.path.split("?")[0], lambda: (404, {}, b""))
            code, headers, body = route()
            self.send_response(code)
            for k, v in {**headers, "Content-Length": str(len(body))}.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass
    return Handler


def on_scrape(collect_now: Callable[[], list[Sample]]) -> Callable[[], Response]:
    return lambda: (200, METRICS_TYPE, render(collect_now()).encode())


def from_collector(collector: Collector, wait: float) -> Callable[[], Response]:
    def metrics() -> Response:
        body = collector.latest(wait)
        if body is None:
            return 503, {}, b"first collection not finished yet\n"
        return 200, METRICS_TYPE, body
    return metrics


def routes(metrics: Callable[[], Response]) -> dict[str, Callable[[], Response]]:
    return {
        "/metrics": metrics,
        "/healthz": lambda: (200, {}, b""),  # liveness only; does not query Syncthing
    }


def exit_on_signal(_signum: int, _frame: FrameType | None) -> None:
    sys.exit(0)


def main() -> None:
    cfg = load_config(os.environ)
    if not cfg.api_key:
        sys.exit("SYNCTHING_API_KEY is not set")
    # As PID 1 in a container, SIGTERM is ignored unless handled.
    signal.signal(signal.SIGTERM, exit_on_signal)
    try:
        api = make_api(cfg)
    except ValueError as e:
        sys.exit(str(e))
    completions = Completions(api, cfg.refresh)

    def collect_now() -> list[Sample]:
        return collect(api, completions, cfg.parallel)

    if cfg.interval:
        metrics = from_collector(Collector(collect_now, cfg.interval).start(), cfg.timeout)
        mode = f"every {cfg.interval:g}s in the background"
    else:
        metrics, mode = on_scrape(collect_now), "on every scrape"
    log(f"serving on {cfg.listen_addr}:{cfg.listen_port}/metrics, querying {cfg.url} {mode}")
    ThreadingHTTPServer((cfg.listen_addr, cfg.listen_port),
                        make_handler(routes(metrics))).serve_forever()


if __name__ == "__main__":
    main()
