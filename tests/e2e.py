#!/usr/bin/env python3
"""
End-to-end test: real Syncthing instances, real exporter image, real scrape.

Setup (all containers on one private docker network):
  st-a           Syncthing the exporter watches
  st-b           Syncthing peer of st-a; shares folder "shared" both ways
  ghost          device known to st-a that never connects (made-up ID)
  parked         device known to st-a, paused
  exporter       the image under test, pointed at st-a, collecting every second
  exporter-scrape  the same image, pointed at st-a, collecting on every scrape
  exporter-down  the same image, pointed at nothing, default background collection

st-a also offers folder "only-a" to st-b, which st-b never accepts, so st-a
sees st-b as "notSharing" for it. Folder "broken" on st-a is not writable
for Syncthing, so it cannot create the folder marker and goes into error state.

Usage: tests/e2e.py [IMAGE]   (default: syncthing-extended-exporter:test)
Needs docker. SYNCTHING_IMAGE overrides the Syncthing image.
"""

import contextlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from types import UnionType
from typing import Any, NamedTuple, cast, get_args, get_origin, get_type_hints, is_typeddict

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import syncthing_exporter as exporter

# --- run parameters ----------------------------------------------------------

IMAGE = sys.argv[1] if len(sys.argv) > 1 else "syncthing-extended-exporter:test"
ST_IMAGE = os.environ.get("SYNCTHING_IMAGE", "syncthing/syncthing:latest")
RUN = "e2e-" + uuid.uuid4().hex[:8]
KEY = "e2e-" + uuid.uuid4().hex
TIMEOUT = 120
ST_USER = "1000:1000"  # the user Syncthing runs as inside its image
# Same restrictions as docker-compose.snippet.yml: the image must work under them.
HARDENED = ("--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--memory", "64m", "--pids-limit", "64")
# Keep everything on the docker network and fast.
ST_OPTIONS: dict[str, bool | int] = {
    "globalAnnounceEnabled": False, "localAnnounceEnabled": False,
    "relaysEnabled": False, "natEnabled": False, "urAccepted": -1,
    "reconnectionIntervalS": 2}
PAYLOAD = "hello from st-b\n" * 1000
DEVICE_ID = re.compile(r"[A-Z2-7]{7}(?:-[A-Z2-7]{7}){7}")

# A JSON object sent to or received from the Syncthing API; its values are not checked.
type Json = dict[str, Any]

# --- generic helpers ---------------------------------------------------------


def container(short: str) -> str:
    return f"{RUN}-{short}"


def sh(*args: str, check: bool = True) -> str:
    r = subprocess.run(args, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} failed:\n{r.stdout}{r.stderr}")
    return r.stdout.strip()


def succeeds(*args: str) -> bool:
    return subprocess.run(args, capture_output=True).returncode == 0


def retry[T](fn: Callable[[], T], what: str, timeout: float = TIMEOUT) -> T:
    """First truthy result of fn, retried until timeout; exceptions count as not yet."""
    end = time.time() + timeout
    last: Exception | None = None
    while time.time() < end:
        try:
            if result := fn():
                return result
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(0.5)
    raise RuntimeError(f"timed out waiting for {what}" + (f" (last error: {last})" if last else ""))


def http(url: str, method: str = "GET", body: object = None, key: str = KEY) -> bytes:
    data = body.encode() if isinstance(body, str) else (
        json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"X-API-Key": key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {url}: {e.code} {e.read().decode(errors='replace')}") from e


def status(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


# --- docker ------------------------------------------------------------------


def run_container(short: str, image: str, *args: str) -> None:
    sh("docker", "run", "-d", "--name", container(short), "--network", RUN,
       "--network-alias", short, *args, image)


def host_port(short: str, port: int) -> str:
    # e.g. "127.0.0.1:49153", possibly followed by more lines
    return sh("docker", "port", container(short), str(port)).splitlines()[0].rsplit(":", 1)[1]


def as_st_user(short: str, *cmd: str) -> None:
    sh("docker", "exec", "-u", ST_USER, container(short), *cmd)


def generate_ids(n: int) -> list[str]:
    """n fresh device IDs from one container run. The ID is only printed in
    the log (stdout or stderr, depending on version)."""
    script = "; ".join(f"syncthing generate --home /tmp/gen{i}" for i in range(n))
    r = subprocess.run(["docker", "run", "--rm", "--entrypoint", "sh", ST_IMAGE, "-c", script],
                       capture_output=True, text=True)
    ids = list(dict.fromkeys(DEVICE_ID.findall(r.stdout + r.stderr)))
    if len(ids) != n:
        raise RuntimeError(f"could not generate {n} device IDs:\n{r.stdout}{r.stderr}")
    return ids


@contextlib.contextmanager
def docker_network() -> Generator[None]:
    """Private network; on exit all containers of this run and the network are removed."""
    sh("docker", "network", "create", RUN)
    try:
        yield
    finally:
        ids = sh("docker", "ps", "-aq", "--filter", f"name={RUN}-", check=False).split()
        if ids:
            sh("docker", "rm", "-f", *ids, check=False)
        sh("docker", "network", "rm", RUN, check=False)


def dump_logs(*shorts: str) -> None:
    for short in shorts:
        r = subprocess.run(["docker", "logs", "--tail", "30", container(short)],
                           capture_output=True, text=True)
        print(f"--- logs {short} ---\n{r.stdout}{r.stderr}", file=sys.stderr)


# --- Syncthing ---------------------------------------------------------------


class Node(NamedTuple):
    short: str
    base: str
    id: str


def st_api(node: Node, path: str, method: str = "GET", body: object = None) -> Any:
    raw = http(node.base + path, method, body)
    return json.loads(raw) if raw else None


def start_syncthing(short: str) -> None:
    run_container(short, ST_IMAGE, "-e", f"STGUIAPIKEY={KEY}", "-p", "127.0.0.1::8384")


def connect(short: str) -> Node:
    base = f"http://127.0.0.1:{host_port(short, 8384)}"

    def get_id() -> str:
        return json.loads(http(base + "/rest/system/status"))["myID"]

    my_id = retry(get_id, f"{short} API")
    return Node(short, base, my_id)


def configure(node: Node, devices: list[Json], folders: list[Json]) -> None:
    # Syncthing 2 takes one device or folder per POST.
    st_api(node, "/rest/config/options", "PATCH", ST_OPTIONS)
    for d in devices:
        st_api(node, "/rest/config/devices", "POST", d)
    for f in folders:
        st_api(node, "/rest/config/folders", "POST", f)


def folder(fid: str, label: str, *device_ids: str) -> Json:
    return {"id": fid, "label": label, "path": f"/var/syncthing/{fid}",
            "devices": [{"deviceID": d} for d in device_ids], "rescanIntervalS": 5}


# --- metrics -----------------------------------------------------------------

type Series = tuple[str, frozenset[tuple[str, str]]]  # name, labels
type Metrics = dict[Series, float]
LINE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})? (\S+)$")
LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


def parse_line(line: str) -> tuple[Series, float]:
    m = LINE.match(line)
    if not m:
        raise AssertionError(f"unparseable metrics line: {line!r}")
    return (m.group(1), frozenset(LABEL.findall(m.group(2) or ""))), float(m.group(3))


def parse_metrics(text: str) -> Metrics:
    return dict(parse_line(l) for l in text.splitlines() if l and not l.startswith("#"))


def get(metrics: Metrics, metric: str, **labels: str) -> float:
    """Value of the one series of `metric` whose labels include `labels`."""
    hits = [v for (n, lbl), v in metrics.items() if n == metric and labels.items() <= dict(lbl).items()]
    if len(hits) != 1:
        raise AssertionError(f"{metric}{labels}: expected 1 series, found {len(hits)}")
    return hits[0]


def scrape(port: str) -> Metrics:
    return parse_metrics(http(f"http://127.0.0.1:{port}/metrics", key="").decode())


def matches(expected: list[tuple[str, dict[str, str], float]]) -> Callable[[Metrics], Metrics]:
    """Returns the metrics if every (metric, labels, value) matches, else raises why not."""
    def check(m: Metrics) -> Metrics:
        for metric, labels, value in expected:
            if (got := get(m, metric, **labels)) != value:
                raise AssertionError(f"{metric}{labels} is {got}, want {value}")
        return m
    return check


# --- API response types ------------------------------------------------------


def mismatches(value: Any, expected: Any, path: str = "response") -> list[str]:
    """Where a decoded JSON value differs from a type. Handles what the exporter's
    response types use: TypedDict, dict[str, X], list[X], unions and plain types.
    Extra keys are fine; the types only list what the exporter reads."""
    origin, args = get_origin(expected), get_args(expected)
    if is_typeddict(expected):
        if not isinstance(value, dict):
            return [f"{path} is {value!r}, want an object"]
        return [m for key, hint in get_type_hints(expected).items()
                for m in (mismatches(value[key], hint, f"{path}.{key}") if key in value
                          else [f"{path}.{key} is missing"])]
    if origin is UnionType:
        options = [mismatches(value, option, path) for option in args]
        return [] if [] in options else max(options, key=len)
    if origin is dict and isinstance(value, dict):
        items = cast(dict[str, Any], value)
        return [m for k, v in items.items() for m in mismatches(v, args[1], f"{path}[{k!r}]")]
    if origin is list and isinstance(value, list):
        entries = cast(list[Any], value)
        return [m for i, v in enumerate(entries) for m in mismatches(v, args[0], f"{path}[{i}]")]
    # JSON has one number type, and in Python a bool is an int.
    allowed = (int, float) if expected is float else (origin or expected,)
    return [] if type(value) in allowed else [f"{path} is {value!r}, want {expected}"]


def response_matches(api: exporter.Api, method: str, *args: str | int) -> bool:
    """Calls a method of the exporter's API client and compares the real
    response with the declared return type."""
    call = getattr(api, method)
    if found := mismatches(call(*args), get_type_hints(call)["return"]):
        raise AssertionError("; ".join(found))
    return True


def api_checks(node: Node, folder_id: str, device_id: str) -> list[Check]:
    """One check per method of the client, so new methods are covered as well."""
    api = exporter.make_api(exporter.load_config(
        {"SYNCTHING_URL": node.base, "SYNCTHING_API_KEY": KEY}))
    args: dict[str, tuple[str | int, ...]] = {
        "folder_status": (folder_id,), "completion": (folder_id, device_id),
        "completion_events": (0,)}

    def check(method: str) -> Check:
        return (f"API response type: {method}",
                lambda: response_matches(api, method, *args.get(method, ())))
    return [check(name) for name in vars(exporter.Api) if not name.startswith("_")]


# --- completion from events --------------------------------------------------


def quiet_collection_asks_nothing(node: Node) -> bool:
    """With nothing going on, a collection makes no completion call and still
    reports what Syncthing answers when asked directly."""
    api = exporter.make_api(exporter.load_config(
        {"SYNCTHING_URL": node.base, "SYNCTHING_API_KEY": KEY}))
    asked: list[tuple[str, str]] = []
    ask = api.completion

    def counted(folder: str, device: str) -> exporter.Completion:
        asked.append((folder, device))
        return ask(folder, device)
    api.completion = counted
    completions = exporter.Completions(api, 3600)

    def completion_samples(source: exporter.Completions) -> list[exporter.Sample]:
        return [s for s in exporter.collect(api, source)
                if s.name.startswith("syncthing_device_folder_")]

    def quiet() -> bool:
        asked.clear()
        kept = completion_samples(completions)
        return not asked and kept == completion_samples(exporter.Completions(api, 0)) != []
    completion_samples(completions)
    return retry(quiet, "a collection without completion calls", 30)


def set_shared_with(node: Node, folder_id: str, *device_ids: str) -> None:
    st_api(node, f"/rest/config/folders/{folder_id}", "PATCH",
           {"devices": [{"deviceID": d} for d in device_ids]})


def reports_share(port: str, state: str) -> bool:
    """The exporter shows st-b in this state for folder "shared", long before
    the hourly refresh."""
    reported = matches([("syncthing_device_folder_remote_state",
                         dict(name="st-b", folder="shared", state=state), 1)])
    return bool(retry(lambda: reported(scrape(port)), f"st-b to be {state}", 30))


def notices_unsharing(s: "Scene") -> bool:
    set_shared_with(s.b, "shared", s.b.id)
    noticed = reports_share(s.port, "notSharing")
    set_shared_with(s.b, "shared", s.b.id, s.a.id)
    return noticed and reports_share(s.port, "valid")


def notices_unsharing_after_restart(s: "Scene") -> bool:
    sh("docker", "restart", "-t", "5", container("st-a"))
    restarted = time.time()

    def reconnected() -> bool:
        m = scrape(s.port)
        return (get(m, "syncthing_exporter_last_collect_timestamp_seconds") > restarted + 1
                and get(m, "syncthing_device_connected", name="st-b") == 1)
    return (retry(reconnected, "st-b to reconnect", 30)
            and reports_share(s.port, "valid") and notices_unsharing(s))


# --- checks ------------------------------------------------------------------

type Check = tuple[str, Callable[[], bool]]


@dataclass(frozen=True)
class Scene:
    a: Node
    b: Node
    port: str
    port_down: str
    metrics: Metrics
    metrics_down: Metrics
    metrics_scrape: Metrics


def checks(s: Scene) -> list[Check]:
    m, a = s.metrics, s.a

    def g(metric: str, **labels: str) -> float:
        return get(m, metric, **labels)

    def folder_state_total(fid: str) -> float:
        return sum(v for (n, lbl), v in m.items()
                   if n == "syncthing_folder_state" and ("folder", fid) in lbl)

    return [
        *api_checks(a, "shared", s.b.id),
        ("syncthing_up is 1", lambda: g("syncthing_up") == 1),
        ("system errors counted",
         lambda: g("syncthing_system_errors") == len(st_api(a, "/rest/system/error")["errors"])
         >= 1),
        ("own device is not listed",
         lambda: not any(("device_id", a.id) in lbl for _, lbl in m)),
        ("st-b connected", lambda: g("syncthing_device_connected", name="st-b") == 1),
        ("st-b last seen recently",
         lambda: time.time() - g("syncthing_device_last_seen_timestamp_seconds",
                                 name="st-b") < 600),
        ("ghost not connected", lambda: g("syncthing_device_connected", name="ghost") == 0),
        ("ghost never seen",
         lambda: g("syncthing_device_last_seen_timestamp_seconds", name="ghost") == 0),
        ("ghost not paused", lambda: g("syncthing_device_paused", name="ghost") == 0),
        ("parked paused", lambda: g("syncthing_device_paused", name="parked") == 1),
        ("parked not connected", lambda: g("syncthing_device_connected", name="parked") == 0),
        ("folder label exported",
         lambda: g("syncthing_folder_paused", folder="shared", folder_label="Shared") == 0),
        ("shared folder idle",
         lambda: g("syncthing_folder_state", folder="shared", state="idle") == 1),
        ("exactly one active folder state", lambda: folder_state_total("shared") == 1),
        ("unwritable folder is in error state",
         lambda: g("syncthing_folder_state", folder="broken", state="error") == 1
         and g("syncthing_folder_state", folder="broken", state="idle") == 0),
        ("shared folder has no errors", lambda: g("syncthing_folder_errors", folder="shared") == 0),
        ("shared folder needs nothing",
         lambda: g("syncthing_folder_need_bytes", folder="shared") == 0),
        ("shared folder global size includes the synced file",
         lambda: g("syncthing_folder_global_bytes", folder="shared") >= len(PAYLOAD)),
        ("st-b 100% on shared",
         lambda: g("syncthing_device_folder_completion_percent",
                   name="st-b", folder="shared") == 100),
        ("st-b needs nothing on shared",
         lambda: g("syncthing_device_folder_need_bytes", name="st-b", folder="shared") == 0
         and g("syncthing_device_folder_need_items", name="st-b", folder="shared") == 0),
        ("st-b shares shared back",
         lambda: g("syncthing_device_folder_remote_state",
                   name="st-b", folder="shared", state="valid") == 1),
        ("st-b does not share only-a",
         lambda: g("syncthing_device_folder_remote_state",
                   name="st-b", folder="only-a", state="notSharing") == 1),
        ("never-connected ghost has no valid share",
         lambda: g("syncthing_device_folder_remote_state",
                   name="ghost", folder="shared", state="valid") == 0),
        ("scrape duration exported",
         lambda: g("syncthing_exporter_scrape_duration_seconds") > 0),
        ("background collection is recent",
         lambda: time.time() - g("syncthing_exporter_last_collect_timestamp_seconds") < 30),
        ("collection on scrape works",
         lambda: get(s.metrics_scrape, "syncthing_up") == 1
         and get(s.metrics_scrape, "syncthing_device_connected", name="st-b") == 1),
        ("collection on scrape has no collect timestamp",
         lambda: not any(n == "syncthing_exporter_last_collect_timestamp_seconds"
                         for n, _ in s.metrics_scrape)),
        ("unreachable Syncthing gives syncthing_up 0",
         lambda: get(s.metrics_down, "syncthing_up") == 0),
        ("unreachable Syncthing exports nothing else",
         lambda: {n for n, _ in s.metrics_down}
         == {"syncthing_up", "syncthing_exporter_last_collect_timestamp_seconds"}),
        ("quiet collection makes no completion calls", lambda: quiet_collection_asks_nothing(a)),
        ("peer that stops sharing is noticed", lambda: notices_unsharing(s)),
        ("and also after Syncthing restarts", lambda: notices_unsharing_after_restart(s)),
        ("unknown path is 404", lambda: status(f"http://127.0.0.1:{s.port}/") == 404),
        ("/healthz is 200", lambda: status(f"http://127.0.0.1:{s.port_down}/healthz") == 200),
        ("container healthcheck reports healthy",
         lambda: retry(lambda: sh("docker", "inspect", "-f", "{{.State.Health.Status}}",
                                  container("exporter")) == "healthy", "healthcheck", 30)),
        ("docker stop exits cleanly and fast", lambda: stops_cleanly("exporter")),
    ]


def stops_cleanly(short: str) -> bool:
    start = time.time()
    sh("docker", "stop", "-t", "5", container(short))
    exit_code = sh("docker", "inspect", "-f", "{{.State.ExitCode}}", container(short))
    return exit_code == "0" and time.time() - start < 3


def evaluate(check: Check) -> tuple[str, bool]:
    desc, predicate = check
    try:
        return desc, bool(predicate())
    except (AssertionError, RuntimeError) as e:
        return f"{desc}: {e}", False


# --- scenario ----------------------------------------------------------------


def build_scene() -> Scene:
    ghost_id, parked_id = generate_ids(2)
    for short in ("st-a", "st-b"):
        start_syncthing(short)
    a, b = connect("st-a"), connect("st-b")

    for fid in ("shared", "only-a"):
        as_st_user("st-a", "mkdir", "-p", f"/var/syncthing/{fid}")
    as_st_user("st-b", "mkdir", "-p", "/var/syncthing/shared")
    # Created as root: Syncthing cannot write its folder marker there.
    sh("docker", "exec", container("st-a"), "mkdir", "-p", "/var/syncthing/broken")

    configure(a,
              devices=[
                  {"deviceID": b.id, "name": "st-b", "addresses": ["tcp://st-b:22000"]},
                  {"deviceID": ghost_id, "name": "ghost", "addresses": ["tcp://192.0.2.1:22000"]},
                  {"deviceID": parked_id, "name": "parked", "paused": True,
                   "addresses": ["dynamic"]},
              ],
              folders=[folder("shared", "Shared", b.id, ghost_id),
                       folder("only-a", "Only A", b.id),
                       folder("broken", "Broken")])
    configure(b,
              devices=[{"deviceID": a.id, "name": "st-a", "addresses": ["tcp://st-a:22000"]}],
              folders=[folder("shared", "Shared", a.id)])
    # Replace startup noise ("Failed to open browser") with one known error.
    st_api(a, "/rest/system/error/clear", "POST")
    st_api(a, "/rest/system/error", "POST", "e2e test error")

    for short, interval in (("exporter", "1"), ("exporter-scrape", "0")):
        run_container(short, IMAGE, *HARDENED, "-p", "127.0.0.1::9984",
                      "-e", "SYNCTHING_URL=http://st-a:8384", "-e", f"SYNCTHING_API_KEY={KEY}",
                      "-e", f"COLLECT_INTERVAL={interval}")
    run_container("exporter-down", IMAGE, *HARDENED, "-p", "127.0.0.1::9984",
                  "-e", "SYNCTHING_URL=http://127.0.0.1:1", "-e", "SYNCTHING_API_KEY=x")
    port, port_down = host_port("exporter", 9984), host_port("exporter-down", 9984)
    port_scrape = host_port("exporter-scrape", 9984)

    # A file written on st-b must arrive on st-a.
    as_st_user("st-b", "sh", "-c", f"printf '%s' '{PAYLOAD}' > /var/syncthing/shared/hello.txt")
    st_api(b, "/rest/db/scan?folder=shared", "POST")
    retry(lambda: succeeds("docker", "exec", container("st-a"), "test", "-f",
                           "/var/syncthing/shared/hello.txt"),
          "hello.txt to sync from st-b to st-a")

    settled = matches([
        ("syncthing_device_connected", dict(name="st-b"), 1),
        ("syncthing_device_folder_completion_percent", dict(name="st-b", folder="shared"), 100),
        ("syncthing_device_folder_remote_state",
         dict(name="st-b", folder="only-a", state="notSharing"), 1),
        ("syncthing_folder_state", dict(folder="shared", state="idle"), 1),
        ("syncthing_folder_need_bytes", dict(folder="shared"), 0),
        ("syncthing_folder_state", dict(folder="broken", state="error"), 1),
    ])
    metrics = retry(lambda: settled(scrape(port)), "exporter to report st-a and st-b in sync")
    metrics_down = retry(lambda: scrape(port_down), "exporter-down to answer")
    metrics_scrape = retry(lambda: scrape(port_scrape), "exporter-scrape to answer")
    return Scene(a, b, port, port_down, metrics, metrics_down, metrics_scrape)


def main() -> None:
    with docker_network():
        try:
            scene = build_scene()
            results = [evaluate(c) for c in checks(scene)]
        except Exception:
            dump_logs("st-a", "st-b", "exporter", "exporter-scrape", "exporter-down")
            raise

    print(f"scraped {len(scene.metrics)} series from the exporter\n")
    print("\n".join(("PASS " if ok else "FAIL ") + desc for desc, ok in results))
    failed = [desc for desc, ok in results if not ok]
    if failed:
        sys.exit(f"\n{len(failed)} check(s) failed")
    print("\nall checks passed")


if __name__ == "__main__":
    main()
