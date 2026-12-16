"""
Live test monitoring, set up from the app: JMeter → InfluxDB → Grafana.

The HAR → JMX workflow offers this right after correlation, one of two ways:

- On this computer: ProjectStack runs InfluxDB 1.x and Grafana itself, as background processes
  that only this computer can reach (127.0.0.1:8086 and 127.0.0.1:3000). Their data, config and
  logs live in ~/.projectstack/monitoring. What is missing it can install (install.py): InfluxDB
  with Homebrew (`brew install influxdb@1`), Grafana's official build from grafana.com.
- Existing servers: an InfluxDB with the 1.x API and a Grafana you already run (in Docker:
  `docker compose --profile monitoring up -d` starts both next to the app).

Either way ProjectStack then creates the `jmeter` database, an InfluxDB data source in Grafana
and the JMeter dashboard, and the caller saves the write URL in Settings: every script
generated after that has JMeter's InfluxDB Backend Listener, and its metrics show in Grafana
while the test runs.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import requests

MON_DIR = Path(os.environ.get("PSTACK_MONITORING_DIR") or Path.home() / ".projectstack" / "monitoring")

LOCAL_INFLUXDB = "http://127.0.0.1:8086"
LOCAL_GRAFANA = "http://127.0.0.1:3000"
LOCAL_GRAFANA_PUBLIC = "http://localhost:3000"
LOCAL_GRAFANA_USER = "admin"
LOCAL_GRAFANA_PASSWORD = "admin"         # Grafana's own default; reachable from this computer only

DATABASE = "jmeter"
LOCAL_RETENTION = "30d"                  # local metrics older than this are dropped
DATASOURCE_UID = "projectstack-influxdb"
DATASOURCE_NAME = "ProjectStack InfluxDB"
DASHBOARD_UID = "projectstack-jmeter"

# Grafana for "On this computer", when it is not installed already: the official build from
# dl.grafana.com, checked against these SHA-256s (from dl.grafana.com/oss/release/<file>.sha256)
GRAFANA_VERSION = "12.4.17"
GRAFANA_SHA256 = {
    "darwin-arm64": "3b7923df51e073b0117546dfbfd25fb4a0195ec6f5697fbe4fced4ca9ebf6238",
    "darwin-amd64": "0d9ec49b12c0dd0a569a1840a73e47b51f01a5ce5373d1fb202ff51934d5f03c",
    "linux-amd64": "8458be87589576a24fbeacc34d54da262b47a5981c7b02ca164f8a43a202456d",
    "linux-arm64": "b809d04fbf19807e80554184c503c523f4d7dd37f65aae508cfc4e05c3164c47",
}
GRAFANA_DIST = MON_DIR / "grafana-dist"


def grafana_download() -> tuple[str, str] | None:
    """(URL, platform) of Grafana's official build for this system, or None when it has none."""
    system = {"darwin": "darwin", "linux": "linux"}.get(sys.platform)
    machine = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "amd64", "amd64": "amd64"}.get(
        platform.machine().lower())
    key = f"{system}-{machine}"
    if key not in GRAFANA_SHA256:
        return None
    return f"https://dl.grafana.com/oss/release/grafana-{GRAFANA_VERSION}.{key}.tar.gz", key


class MonitoringError(Exception):
    """A setup step failed; the message says what to do about it."""


# ---------------------------------------------------------------------------
# Finding the programs
# ---------------------------------------------------------------------------

def find_brew() -> str | None:
    return shutil.which("brew") or next(
        (p for p in ("/opt/homebrew/bin/brew", "/usr/local/bin/brew", "/home/linuxbrew/.linuxbrew/bin/brew")
         if os.access(p, os.X_OK)), None)


def _brew_opt_dirs() -> list[Path]:
    return [Path(p) / "opt" for p in ("/opt/homebrew", "/usr/local", "/home/linuxbrew/.linuxbrew")]


def find_influxd() -> str | None:
    """influxd 1.x: PSTACK_INFLUXD, Homebrew's influxdb@1 (not linked onto PATH), then PATH."""
    candidates = [os.environ.get("PSTACK_INFLUXD", "")]
    candidates += [str(d / "influxdb@1" / "bin" / "influxd") for d in _brew_opt_dirs()]
    candidates.append(shutil.which("influxd") or "")
    for c in candidates:
        if c and os.access(c, os.X_OK) and _influxd_is_v1(c):
            return c
    return None


def _influxd_is_v1(path: str) -> bool:
    """InfluxDB 2 and 3 have no InfluxQL databases the JMeter dashboard can use as they are."""
    try:
        out = subprocess.run([path, "version"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return False
    return bool(re.search(r"\b(v)?1\.\d+", out))


def find_grafana() -> tuple[str, str] | None:
    """(binary, home folder): PSTACK_GRAFANA, the one ProjectStack downloaded, Homebrew, then PATH
    (grafana, or grafana-server before Grafana 10)."""
    candidates = [os.environ.get("PSTACK_GRAFANA", "")]
    candidates += [str(p) for p in sorted(GRAFANA_DIST.glob("grafana-*/bin/grafana"), reverse=True)]
    candidates += [str(d / "grafana" / "bin" / "grafana") for d in _brew_opt_dirs()]
    candidates += [shutil.which("grafana") or "", shutil.which("grafana-server") or ""]
    for c in candidates:
        if c and os.access(c, os.X_OK):
            home = _grafana_home(c)
            if home:
                return c, home
    return None


def _grafana_home(binary: str) -> str | None:
    real = Path(os.path.realpath(binary)).parent.parent        # …/bin/grafana -> …
    for home in (real / "share" / "grafana", real, Path("/usr/share/grafana")):
        if (home / "conf" / "defaults.ini").is_file():
            return str(home)
    return None


# ---------------------------------------------------------------------------
# Talking to the servers
# ---------------------------------------------------------------------------

def _base(url: str) -> str:
    return url.strip().rstrip("/")


def influxdb_version(url: str, timeout: float = 2) -> str | None:
    """The version an InfluxDB at url reports on /ping, or None when none answers there."""
    try:
        r = requests.get(f"{_base(url)}/ping", timeout=timeout)
    except requests.RequestException:
        return None
    version = r.headers.get("X-Influxdb-Version")
    return version if r.status_code == 204 and version else None


def grafana_version(url: str, timeout: float = 2) -> str | None:
    try:
        r = requests.get(f"{_base(url)}/api/health", timeout=timeout)
        return r.json().get("version") or "unknown" if r.ok else None
    except (requests.RequestException, ValueError):
        return None


def write_url(influxdb_url: str, database: str = DATABASE, user: str = "", password: str = "") -> str:
    """The URL JMeter's InfluxdbBackendListenerClient writes to (InfluxDB 1.x API)."""
    params = {"db": database}
    if user:
        params.update(u=user, p=password)
    return f"{_base(influxdb_url)}/write?{urlencode(params)}"


def _influx_query(url: str, q: str, user: str = "", password: str = "") -> dict:
    params = {"q": q}
    if user:
        params.update(u=user, p=password)
    try:
        r = requests.post(f"{_base(url)}/query", data=params, timeout=10)
    except requests.RequestException as exc:
        raise MonitoringError(f"InfluxDB at {url} did not answer: {exc}") from exc
    if r.status_code in (401, 403):
        raise MonitoringError("InfluxDB rejected the user name or password.")
    try:
        body = r.json()
    except ValueError:
        raise MonitoringError(f"InfluxDB at {url} answered {r.status_code}: {r.text[:200]}")
    errors = [res["error"] for res in body.get("results", []) if res.get("error")]
    if body.get("error") or errors:
        raise MonitoringError(f"InfluxDB: {body.get('error') or errors[0]}")
    return body


def ensure_database(url: str, database: str = DATABASE, user: str = "", password: str = "",
                    retention: str = "") -> bool:
    """Create the database unless it exists. True when it was created."""
    try:
        shown = _influx_query(url, "SHOW DATABASES", user, password)
        names = {row[0] for res in shown.get("results", []) for s in res.get("series", []) for row in s.get("values", [])}
    except MonitoringError:
        names = set()             # a non-admin user may not list databases, but may still have one
    if database in names:
        return False
    q = f'CREATE DATABASE "{database}"' + (f" WITH DURATION {retention}" if retention else "")
    try:
        _influx_query(url, q, user, password)
    except MonitoringError as exc:
        raise MonitoringError(f"Could not create the {database!r} database ({exc}). Create it in InfluxDB, "
                              "or use a user that may create databases.") from exc
    return True


class _Grafana:
    def __init__(self, url: str, token: str = "", user: str = "", password: str = ""):
        self.url = _base(url)
        self.session = requests.Session()
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"
        elif user:
            self.session.auth = (user, password)

    def call(self, method: str, path: str, **kw) -> requests.Response:
        try:
            r = self.session.request(method, self.url + path, timeout=15, **kw)
        except requests.RequestException as exc:
            raise MonitoringError(f"Grafana at {self.url} did not answer: {exc}") from exc
        if r.status_code == 401:
            raise MonitoringError("Grafana rejected the sign-in: check the service account token, "
                                  "or the user name and password.")
        if r.status_code == 403:
            raise MonitoringError("Grafana refused: the token or user needs the Admin role to add a data source.")
        return r

    def upsert_datasource(self, payload: dict) -> None:
        existing = self.call("GET", f"/api/datasources/uid/{DATASOURCE_UID}")
        if not existing.ok:
            by_name = self.call("GET", f"/api/datasources/name/{quote(DATASOURCE_NAME)}")
            existing = by_name if by_name.ok else existing
        if existing.ok:
            ds = existing.json()
            payload = {**payload, "uid": ds.get("uid") or DATASOURCE_UID}
            r = self.call("PUT", f"/api/datasources/{ds['id']}", json=payload)
        else:
            r = self.call("POST", "/api/datasources", json=payload)
        if not r.ok:
            raise MonitoringError(f"Grafana could not save the InfluxDB data source: {_message(r)}")

    def datasource_health(self, uid: str) -> str | None:
        """None when Grafana reaches InfluxDB through the data source, else why it doesn't."""
        r = self.call("GET", f"/api/datasources/uid/{uid}/health")
        if r.status_code == 404:
            return None               # Grafana before 9 has no health check
        if r.ok and (r.json().get("status") or "").upper() == "OK":
            return None
        return _message(r)

    def save_dashboard(self, dashboard: dict) -> str:
        r = self.call("POST", "/api/dashboards/db",
                      json={"dashboard": dashboard, "overwrite": True, "message": "Saved by ProjectStack"})
        if not r.ok:
            raise MonitoringError(f"Grafana could not save the dashboard: {_message(r)}")
        return r.json().get("url") or f"/d/{DASHBOARD_UID}"


def _message(r: requests.Response) -> str:
    try:
        body = r.json()
        return str(body.get("message") or body.get("error") or body)[:300]
    except ValueError:
        return f"HTTP {r.status_code} {r.text[:200]}"


def provision(
    influxdb_url: str,
    grafana_url: str,
    *,
    database: str = DATABASE,
    influxdb_user: str = "",
    influxdb_password: str = "",
    influxdb_url_for_grafana: str = "",
    grafana_public_url: str = "",
    grafana_token: str = "",
    grafana_user: str = "",
    grafana_password: str = "",
    retention: str = "",
) -> dict[str, Any]:
    """
    Make InfluxDB and Grafana ready for a test: the database, the data source and the dashboard.

    influxdb_url_for_grafana is InfluxDB's address as Grafana reaches it, when that differs from
    the app's (Docker); grafana_public_url is Grafana's address in the browser.
    """
    influxdb_url, grafana_url = _base(influxdb_url), _base(grafana_url)
    if not re.match(r"https?://", influxdb_url) or not re.match(r"https?://", grafana_url):
        raise MonitoringError("Give both addresses with http:// or https://")
    database = database.strip() or DATABASE
    if not re.fullmatch(r"[A-Za-z0-9_\-]+", database):
        raise MonitoringError("The database name may only have letters, digits, _ and -")

    influx_version = influxdb_version(influxdb_url, timeout=5)
    if not influx_version:
        raise MonitoringError(f"No InfluxDB answers at {influxdb_url} (GET /ping). Check the address, "
                              "and that it is InfluxDB with the 1.x API.")
    created = ensure_database(influxdb_url, database, influxdb_user, influxdb_password, retention)

    g_version = grafana_version(grafana_url, timeout=5)
    if not g_version:
        raise MonitoringError(f"No Grafana answers at {grafana_url} (GET /api/health).")
    grafana = _Grafana(grafana_url, grafana_token, grafana_user, grafana_password)

    ds_payload: dict[str, Any] = {
        "name": DATASOURCE_NAME, "uid": DATASOURCE_UID, "type": "influxdb", "access": "proxy",
        "url": _base(influxdb_url_for_grafana or influxdb_url), "database": database,
        "user": influxdb_user, "isDefault": False,
        "jsonData": {"dbName": database, "httpMode": "POST", "version": "InfluxQL"},
    }
    if influxdb_password:
        ds_payload["secureJsonData"] = {"password": influxdb_password}
    grafana.upsert_datasource(ds_payload)

    warnings = []
    problem = grafana.datasource_health(DATASOURCE_UID)
    if problem:
        warnings.append(f"Grafana could not query InfluxDB through the new data source: {problem}. "
                        "If Grafana runs elsewhere (Docker, another server), give InfluxDB's address as "
                        "Grafana sees it.")

    path = grafana.save_dashboard(build_dashboard(datasource_uid=DATASOURCE_UID))
    public = _base(grafana_public_url or grafana_url)
    return {
        "write_url": write_url(influxdb_url, database, influxdb_user, influxdb_password),
        "dashboard_url": public + path,
        "grafana_url": public,
        "influxdb_version": influx_version,
        "grafana_version": g_version,
        "database_created": created,
        "warnings": warnings,
    }


def dashboard_link(dashboard_url: str, test_name: str = "") -> str:
    """The dashboard showing one test (its Backend Listener's application tag), refreshing live."""
    if not dashboard_url:
        return ""
    params = {"refresh": "5s", "from": "now-15m", "to": "now"}
    if test_name:
        params["var-application"] = test_name
    return f"{dashboard_url}{'&' if '?' in dashboard_url else '?'}{urlencode(params)}"


# ---------------------------------------------------------------------------
# Running InfluxDB and Grafana on this computer
# ---------------------------------------------------------------------------

_lock = threading.Lock()


def _pid_file(name: str) -> Path:
    return MON_DIR / f"{name}.pid"


def _log_file(name: str) -> Path:
    return MON_DIR / f"{name}.log"


def _managed_pid(name: str, marker: str) -> int | None:
    """The pid of the process ProjectStack started, if it still runs (and is still that program)."""
    try:
        pid = int(_pid_file(name).read_text().strip())
        os.kill(pid, 0)
        cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return pid if marker in cmd else None


def _tail(path: Path, lines: int = 15) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


def _spawn(name: str, cmd: list[str], env: dict[str, str] | None = None) -> subprocess.Popen:
    MON_DIR.mkdir(parents=True, exist_ok=True)
    with open(_log_file(name), "ab") as log:
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                cwd=str(MON_DIR), env={**os.environ, **(env or {})},
                                start_new_session=True)       # keeps running across app reloads
    _pid_file(name).write_text(str(proc.pid))
    return proc


def _wait(name: str, proc: subprocess.Popen, ready, seconds: float) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if ready():
            return
        if proc.poll() is not None:
            break
        time.sleep(0.5)
    tail = _tail(_log_file(name))
    if proc.poll() is None:
        raise MonitoringError(f"{name} started but did not answer within {int(seconds)}s. Its log ends:\n{tail}")
    raise MonitoringError(f"{name} stopped right after starting. Its log ends:\n{tail}")


def _influxdb_config() -> Path:
    d = MON_DIR / "influxdb"
    for sub in ("meta", "data", "wal"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    conf = d / "influxdb.conf"
    conf.write_text(f"""# Written by ProjectStack: InfluxDB for live JMeter metrics, for this computer only
reporting-disabled = true
bind-address = "127.0.0.1:8088"

[meta]
  dir = "{d / 'meta'}"

[data]
  dir = "{d / 'data'}"
  wal-dir = "{d / 'wal'}"
  query-log-enabled = false

[monitor]
  store-enabled = false

[http]
  bind-address = "127.0.0.1:8086"
  log-enabled = false
""")
    return conf


def _grafana_env() -> dict[str, str]:
    d = MON_DIR / "grafana"
    for sub in ("data", "logs", "plugins", "provisioning"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    return {
        "GF_PATHS_DATA": str(d / "data"),
        "GF_PATHS_LOGS": str(d / "logs"),
        "GF_PATHS_PLUGINS": str(d / "plugins"),
        "GF_PATHS_PROVISIONING": str(d / "provisioning"),
        "GF_SERVER_HTTP_ADDR": "127.0.0.1",
        "GF_SERVER_HTTP_PORT": "3000",
        "GF_SECURITY_ADMIN_USER": LOCAL_GRAFANA_USER,
        "GF_SECURITY_ADMIN_PASSWORD": LOCAL_GRAFANA_PASSWORD,
        # Watching dashboards needs no sign-in; editing needs admin
        "GF_AUTH_ANONYMOUS_ENABLED": "true",
        "GF_AUTH_ANONYMOUS_ORG_ROLE": "Viewer",
        "GF_ANALYTICS_REPORTING_ENABLED": "false",
        "GF_ANALYTICS_CHECK_FOR_UPDATES": "false",
        "GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES": "false",
        "GF_NEWS_NEWS_FEED_ENABLED": "false",
        "GF_PLUGINS_PREINSTALL_DISABLED": "true",     # no extra plugins downloaded at start-up
    }


def start_local() -> dict[str, str]:
    """Start InfluxDB and Grafana on this computer unless they already answer. Their versions."""
    with _lock:
        influxd, grafana = find_influxd(), find_grafana()
        version = influxdb_version(LOCAL_INFLUXDB)
        if not version:
            if not influxd:
                raise MonitoringError("InfluxDB 1.x is not installed. Install it first (brew install influxdb@1).")
            proc = _spawn("influxdb", [influxd, "-config", str(_influxdb_config())])
            _wait("InfluxDB", proc, lambda: influxdb_version(LOCAL_INFLUXDB, timeout=1), 30)
            version = influxdb_version(LOCAL_INFLUXDB)
        g_version = grafana_version(LOCAL_GRAFANA)
        if not g_version:
            if not grafana:
                raise MonitoringError("Grafana is not installed. Install it first (brew install grafana).")
            binary, home = grafana
            cmd = [binary] if binary.endswith("grafana-server") else [binary, "server"]
            proc = _spawn("grafana", cmd + ["--homepath", home], _grafana_env())
            # The first start creates Grafana's database, which takes a while
            _wait("Grafana", proc, lambda: grafana_version(LOCAL_GRAFANA, timeout=1), 120)
            g_version = grafana_version(LOCAL_GRAFANA)
        return {"influxdb": version or "", "grafana": g_version or ""}


def setup_local() -> dict[str, Any]:
    """Start both on this computer, then create the database, data source and dashboard."""
    start_local()
    return provision(LOCAL_INFLUXDB, LOCAL_GRAFANA, grafana_public_url=LOCAL_GRAFANA_PUBLIC,
                     grafana_user=LOCAL_GRAFANA_USER, grafana_password=LOCAL_GRAFANA_PASSWORD,
                     retention=LOCAL_RETENTION)


def stop_local() -> list[str]:
    """Stop the InfluxDB and Grafana ProjectStack started. The names of those it stopped."""
    stopped = []
    with _lock:
        for name, marker in (("grafana", "grafana"), ("influxdb", "influxd")):
            pid = _managed_pid(name, marker)
            if pid:
                try:
                    os.killpg(pid, signal.SIGTERM)
                except OSError:
                    os.kill(pid, signal.SIGTERM)
                stopped.append(name)
            _pid_file(name).unlink(missing_ok=True)
    return stopped


# ---------------------------------------------------------------------------
# Installing with Homebrew (in the background: it takes a few minutes)
# ---------------------------------------------------------------------------

# Kept in a file so the progress survives the app reloading while brew runs
def _install_file() -> Path:
    return MON_DIR / "install.json"


def _read_install() -> dict[str, Any]:
    try:
        state = json.loads(_install_file().read_text())
    except (OSError, ValueError):
        return {"state": "idle", "error": "", "pid": None, "started": None, "finished": None}
    if state.get("state") == "running" and not _alive(state.get("pid")):
        # The app was restarted while brew ran: judge by what is installed now
        ok = bool(find_influxd() and find_grafana())
        state.update(state="done" if ok else "failed", finished=time.time(),
                     error="" if ok else "The install stopped; see the log, then try again")
        _write_install(state)
    return state


def _write_install(state: dict[str, Any]) -> None:
    MON_DIR.mkdir(parents=True, exist_ok=True)
    _install_file().write_text(json.dumps(state))


def _alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)                     # brew's waiting thread reaps it the moment it ends
    except OSError:
        return False
    return True


def install_state() -> dict[str, Any]:
    state = _read_install()
    state["log"] = _tail(_log_file("install"), 12) if state["state"] != "idle" else ""
    return state


def install_plan() -> list[str]:
    """What Install would do here; [] when nothing is missing or it cannot install what is."""
    plan = []
    if not find_influxd():
        if not find_brew():
            return []
        plan.append("InfluxDB 1.x with Homebrew (brew install influxdb@1)")
    if not find_grafana():
        if not grafana_download():
            return []
        plan.append(f"Grafana {GRAFANA_VERSION} from grafana.com (about 280 MB)")
    return plan


def start_install() -> dict[str, Any]:
    """Install what is missing in a process of its own (it survives the app reloading)."""
    with _lock:
        if _read_install()["state"] == "running":
            return install_state()
        need_influx, need_grafana = not find_influxd(), not find_grafana()
        if not need_influx and not need_grafana:
            _write_install({"state": "done", "error": "", "pid": None, "started": time.time(), "finished": time.time()})
            return install_state()
        brew = find_brew()
        if need_influx and not brew:
            raise MonitoringError("InfluxDB 1.x needs Homebrew to install here: install it with your system's "
                                  "packages, or use servers you already run.")
        if need_grafana and not grafana_download():
            raise MonitoringError("Grafana has no download for this system: install it with your system's "
                                  "packages, or use servers you already run.")
        args = (["--brew", brew] if need_influx else []) + (["--grafana"] if need_grafana else [])
        MON_DIR.mkdir(parents=True, exist_ok=True)
        with open(_log_file("install"), "wb") as log:
            proc = subprocess.Popen([sys.executable, "-u", "-m", "projectstack.monitoring.install", *args],
                                    stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    start_new_session=True)
        _write_install({"state": "running", "error": "", "pid": proc.pid, "started": time.time(), "finished": None})

    def wait() -> None:
        code = proc.wait()
        ok = code == 0 and bool(find_influxd() and find_grafana())
        _write_install({"state": "done" if ok else "failed", "pid": None, "started": _read_install().get("started"),
                        "finished": time.time(),
                        "error": "" if ok else "The install did not finish; see the log, then try again"})

    threading.Thread(target=wait, daemon=True, name="monitoring-install").start()
    return install_state()


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

def status(settings: dict[str, str], in_docker: bool = False) -> dict[str, Any]:
    influxd, grafana = find_influxd(), find_grafana()
    return {
        "mode": settings.get("monitoring_mode", ""),
        "enabled": bool(settings.get("grafana_url")),
        "write_url": settings.get("grafana_url", ""),
        "dashboard_url": settings.get("grafana_ui_url", ""),
        "local": {
            "supported": not in_docker,
            "influxd": influxd,
            "grafana": grafana[0] if grafana else None,
            "brew": bool(find_brew()),
            "install_plan": install_plan(),
            "influxdb_version": influxdb_version(LOCAL_INFLUXDB, timeout=1),
            "grafana_version": grafana_version(LOCAL_GRAFANA, timeout=1),
            "started_here": {"influxdb": bool(_managed_pid("influxdb", "influxd")),
                             "grafana": bool(_managed_pid("grafana", "grafana"))},
            "install": install_state(),
            "grafana_user": LOCAL_GRAFANA_USER,
            "grafana_password": LOCAL_GRAFANA_PASSWORD,
        },
        # Pre-filled for "Existing servers" (the Docker Compose monitoring profile sets these)
        "defaults": {
            "influxdb_url": os.environ.get("PSTACK_INFLUXDB_URL", ""),
            "grafana_url": os.environ.get("PSTACK_GRAFANA_URL", ""),
            "grafana_public_url": os.environ.get("PSTACK_GRAFANA_PUBLIC_URL", ""),
        },
    }


# ---------------------------------------------------------------------------
# The JMeter dashboard
# ---------------------------------------------------------------------------

def build_dashboard(test_name: str = "", datasource_uid: str = "") -> dict:
    """
    Grafana dashboard for what JMeter's InfluxDB Backend Listener writes (measurement `jmeter`,
    tags application / transaction / statut).

    With datasource_uid it is ready to save through Grafana's API; without, it is an export to
    import by hand, which asks for the InfluxDB data source (the DS_INFLUXDB input).
    """
    ds = {"type": "influxdb", "uid": datasource_uid or "${DS_INFLUXDB}"}
    app_tag = {"key": "application", "operator": "=~", "value": "/^$application$/"}

    def ts_panel(panel_id: int, title: str, unit: str, x: int, y: int, field: str, stat: str = "mean",
                 tags: list | None = None, alias: str = "$tag_transaction", by_transaction: bool = True,
                 color: str = "") -> dict:
        group_by = [{"params": ["$__interval"], "type": "time"}]
        if by_transaction:
            group_by.append({"params": ["transaction"], "type": "tag"})
        group_by.append({"params": ["none"], "type": "fill"})          # lines, not dots between sends
        defaults: dict[str, Any] = {"color": {"mode": "palette-classic"}, "custom": {"lineWidth": 2}, "unit": unit}
        if color:
            defaults["color"] = {"mode": "fixed", "fixedColor": color}
        return {
            "datasource": ds,
            "fieldConfig": {"defaults": defaults, "overrides": []},
            "gridPos": {"h": 8, "w": 12, "x": x, "y": y},
            "id": panel_id,
            "interval": "5s",                    # JMeter's Backend Listener sends every 5 seconds
            "options": {"legend": {"calcs": ["mean", "max"], "displayMode": "table", "placement": "bottom"},
                        "tooltip": {"mode": "multi"}},
            "targets": [{
                "alias": alias, "datasource": ds, "groupBy": group_by, "measurement": "jmeter",
                "orderByTime": "ASC", "policy": "default", "refId": "A", "resultFormat": "time_series",
                "select": [[{"params": [field], "type": "field"}, {"params": [], "type": stat}]],
                "tags": tags or [
                    app_tag,
                    {"condition": "AND", "key": "statut", "operator": "=", "value": "all"},
                    {"condition": "AND", "key": "transaction", "operator": "!=", "value": "internal"},
                ],
            }],
            "title": title,
            "type": "timeseries",
        }

    internal = [app_tag, {"condition": "AND", "key": "transaction", "operator": "=", "value": "internal"}]
    dashboard = {
        "annotations": {"list": []},
        "description": "Live JMeter metrics from the InfluxDB Backend Listener — ProjectStack",
        "editable": True,
        "graphTooltip": 1,
        "id": None,
        "panels": [
            ts_panel(1, "Response time — average", "ms", 0, 0, "avg"),
            ts_panel(2, "Response time — 90th percentile", "ms", 12, 0, "pct90.0"),
            ts_panel(3, "Throughput (requests per interval)", "short", 0, 8, "count", stat="sum"),
            ts_panel(4, "Active users", "short", 12, 8, "maxAT", tags=internal, alias="Active users",
                     by_transaction=False, color="blue"),
            ts_panel(5, "Errors", "short", 0, 16, "countError", stat="sum"),
            ts_panel(6, "Response time — 95th percentile", "ms", 12, 16, "pct95.0"),
        ],
        "refresh": "5s",
        "schemaVersion": 38,
        "tags": ["jmeter", "performance", "projectstack"],
        "templating": {"list": [{
            "datasource": ds,
            "definition": "SHOW TAG VALUES FROM jmeter WITH KEY = application",
            "hide": 0, "includeAll": False, "multi": False, "name": "application", "label": "Test",
            "options": [], "query": "SHOW TAG VALUES FROM jmeter WITH KEY = application",
            "refresh": 2, "sort": 0, "type": "query",
            "current": {"selected": True, "text": test_name, "value": test_name} if test_name else {},
        }]},
        "time": {"from": "now-15m", "to": "now"},
        "timepicker": {},
        "timezone": "browser",
        "title": f"JMeter — {test_name}" if test_name and not datasource_uid else "ProjectStack — JMeter live",
        "uid": DASHBOARD_UID if datasource_uid else "jmeter-ps-" + re.sub(r"[^a-z0-9]", "", test_name.lower())[:8],
        "version": 1,
    }
    if not datasource_uid:
        dashboard["__inputs"] = [{"name": "DS_INFLUXDB", "label": "InfluxDB", "type": "datasource",
                                  "pluginId": "influxdb", "pluginName": "InfluxDB"}]
        dashboard["__requires"] = [
            {"type": "datasource", "id": "influxdb", "name": "InfluxDB", "version": "1.0.0"},
            {"type": "panel", "id": "timeseries", "name": "Time series", "version": ""},
        ]
    return dashboard
