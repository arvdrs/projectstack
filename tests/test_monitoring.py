"""Live monitoring set up from the app: InfluxDB + Grafana, against small fake servers."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from projectstack.monitoring import grafana_stack as gs


class _Fake:
    """One fake InfluxDB 1.x and Grafana in a single HTTP server (the paths don't overlap)."""

    def __init__(self, grafana_auth: str = "Bearer good", influx_admin: bool = True):
        self.databases: set[str] = set()
        self.queries: list[str] = []
        self.datasources: dict[str, dict] = {}
        self.dashboards: dict[str, dict] = {}
        self.grafana_auth = grafana_auth
        self.influx_admin = influx_admin
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _handler(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code: int, body=None, headers: dict | None = None):
                data = json.dumps(body).encode() if body is not None else b""
                self.send_response(code)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _body(self) -> bytes:
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def _authorized(self) -> bool:
                auth = self.headers.get("Authorization", "")
                return auth == fake.grafana_auth or (fake.grafana_auth == "Basic" and auth.startswith("Basic "))

            def do_GET(self):
                path = urlparse(self.path).path
                if path == "/ping":
                    return self._send(204, headers={"X-Influxdb-Version": "v1.13.2"})
                if path == "/api/health":
                    return self._send(200, {"database": "ok", "version": "13.4.0"})
                if not self._authorized():
                    return self._send(401, {"message": "Unauthorized"})
                if path.startswith("/api/datasources/uid/") and path.endswith("/health"):
                    return self._send(200, {"status": "OK", "message": "datasource is working"})
                if path.startswith("/api/datasources/uid/"):
                    uid = path.rsplit("/", 1)[1]
                    ds = fake.datasources.get(uid)
                    return self._send(200, ds) if ds else self._send(404, {"message": "Data source not found"})
                if path.startswith("/api/datasources/name/"):
                    return self._send(404, {"message": "Data source not found"})
                return self._send(404, {"message": "not found"})

            def do_POST(self):
                path = urlparse(self.path).path
                if path == "/query":
                    q = parse_qs(self._body().decode())["q"][0]
                    fake.queries.append(q)
                    if q == "SHOW DATABASES":
                        return self._send(200, {"results": [{"statement_id": 0, "series": [
                            {"name": "databases", "columns": ["name"], "values": [[d] for d in sorted(fake.databases)]}]}]})
                    if q.startswith("CREATE DATABASE"):
                        if not fake.influx_admin:
                            return self._send(200, {"results": [{"statement_id": 0, "error": "requires admin privilege"}]})
                        fake.databases.add(q.split('"')[1])
                        return self._send(200, {"results": [{"statement_id": 0}]})
                if not self._authorized():
                    return self._send(401, {"message": "Unauthorized"})
                body = json.loads(self._body() or b"{}")
                if path == "/api/datasources":
                    ds = {**body, "id": len(fake.datasources) + 1}
                    fake.datasources[body["uid"]] = ds
                    return self._send(200, {"datasource": ds, "id": ds["id"], "message": "Datasource added"})
                if path == "/api/dashboards/db":
                    d = body["dashboard"]
                    fake.dashboards[d["uid"]] = d
                    return self._send(200, {"uid": d["uid"], "url": f"/d/{d['uid']}/projectstack-jmeter-live", "status": "success"})
                return self._send(404, {"message": "not found"})

            def do_PUT(self):
                if not self._authorized():
                    return self._send(401, {"message": "Unauthorized"})
                body = json.loads(self._body())
                ds_id = int(urlparse(self.path).path.rsplit("/", 1)[1])
                for uid, ds in fake.datasources.items():
                    if ds["id"] == ds_id:
                        fake.datasources[uid] = {**body, "id": ds_id}
                        return self._send(200, {"message": "Datasource updated"})
                return self._send(404, {"message": "Data source not found"})

        return H

    def close(self):
        self.server.shutdown()


@pytest.fixture
def fake():
    f = _Fake()
    yield f
    f.close()


def test_dashboard_for_import_and_for_the_api():
    export = gs.build_dashboard("Checkout Flow")
    assert export["__inputs"][0]["name"] == "DS_INFLUXDB"
    assert export["title"] == "JMeter — Checkout Flow"
    assert all(p["datasource"]["uid"] == "${DS_INFLUXDB}" for p in export["panels"])

    saved = gs.build_dashboard(datasource_uid=gs.DATASOURCE_UID)
    assert "__inputs" not in saved and saved["uid"] == gs.DASHBOARD_UID
    assert all(p["datasource"]["uid"] == gs.DATASOURCE_UID for p in saved["panels"])
    assert {t["measurement"] for p in saved["panels"] for t in p["targets"]} == {"jmeter"}
    fields = {t["select"][0][0]["params"][0] for p in saved["panels"] for t in p["targets"]}
    assert {"avg", "pct90.0", "count", "countError", "maxAT"} <= fields       # what JMeter's listener writes
    assert saved["templating"]["list"][0]["name"] == "application"


def test_write_url_and_dashboard_link():
    assert gs.write_url("http://h:8086/") == "http://h:8086/write?db=jmeter"
    assert gs.write_url("http://h:8086", "perf", "jm", "p&w") == "http://h:8086/write?db=perf&u=jm&p=p%26w"
    link = gs.dashboard_link("http://g:3000/d/x/y", "Checkout Flow")
    assert link.startswith("http://g:3000/d/x/y?") and "var-application=Checkout+Flow" in link and "refresh=5s" in link
    assert gs.dashboard_link("") == ""


def test_provision_creates_database_datasource_and_dashboard(fake):
    res = gs.provision(fake.url, fake.url, grafana_token="good", grafana_public_url="http://localhost:3000")
    assert res["write_url"] == f"{fake.url}/write?db=jmeter"
    assert res["dashboard_url"] == "http://localhost:3000/d/projectstack-jmeter/projectstack-jmeter-live"
    assert res["database_created"] and res["warnings"] == []
    assert res["influxdb_version"] == "v1.13.2" and res["grafana_version"] == "13.4.0"
    assert "jmeter" in fake.databases
    ds = fake.datasources[gs.DATASOURCE_UID]
    assert ds["type"] == "influxdb" and ds["url"] == fake.url and ds["jsonData"]["dbName"] == "jmeter"
    assert gs.DASHBOARD_UID in fake.dashboards

    # A second run updates in place and does not create the database again
    again = gs.provision(fake.url, fake.url, grafana_token="good",
                         influxdb_url_for_grafana="http://influxdb:8086", retention="30d")
    assert not again["database_created"]
    assert len(fake.datasources) == 1 and fake.datasources[gs.DATASOURCE_UID]["url"] == "http://influxdb:8086"
    assert sum(q.startswith("CREATE DATABASE") for q in fake.queries) == 1


def test_provision_with_influx_credentials_and_retention(fake):
    res = gs.provision(fake.url, fake.url, database="perf", influxdb_user="jm", influxdb_password="s3cret",
                       grafana_token="good", retention="30d")
    assert res["write_url"] == f"{fake.url}/write?db=perf&u=jm&p=s3cret"
    assert 'CREATE DATABASE "perf" WITH DURATION 30d' in fake.queries
    ds = fake.datasources[gs.DATASOURCE_UID]
    assert ds["user"] == "jm" and ds["secureJsonData"] == {"password": "s3cret"}


def test_provision_explains_what_went_wrong(fake):
    with pytest.raises(gs.MonitoringError, match="No InfluxDB answers"):
        gs.provision("http://127.0.0.1:9", fake.url)
    with pytest.raises(gs.MonitoringError, match="http://"):
        gs.provision("influx:8086", fake.url)
    with pytest.raises(gs.MonitoringError, match="database name"):
        gs.provision(fake.url, fake.url, database='j"; DROP')
    with pytest.raises(gs.MonitoringError, match="rejected the sign-in"):
        gs.provision(fake.url, fake.url, grafana_token="bad")
    fake.influx_admin = False
    fake.databases.clear()
    with pytest.raises(gs.MonitoringError, match="Could not create"):
        gs.provision(fake.url, fake.url, grafana_token="good")


def test_status_without_local_programs(monkeypatch, tmp_path):
    monkeypatch.setattr(gs, "MON_DIR", tmp_path)
    monkeypatch.setattr(gs, "find_influxd", lambda: None)
    monkeypatch.setattr(gs, "find_grafana", lambda: None)
    monkeypatch.setattr(gs, "LOCAL_INFLUXDB", "http://127.0.0.1:9")
    monkeypatch.setattr(gs, "LOCAL_GRAFANA", "http://127.0.0.1:9")
    monkeypatch.setenv("PSTACK_INFLUXDB_URL", "http://influxdb:8086")
    st = gs.status({"grafana_url": "", "monitoring_mode": ""}, in_docker=True)
    assert st["enabled"] is False and st["local"]["supported"] is False
    assert st["local"]["influxd"] is None and st["local"]["influxdb_version"] is None
    assert st["local"]["started_here"] == {"influxdb": False, "grafana": False}
    assert st["defaults"]["influxdb_url"] == "http://influxdb:8086"
    with pytest.raises(gs.MonitoringError, match="not installed"):
        gs.start_local()


def test_api_setup_saves_the_listener_url_for_new_scripts(fake, tmp_path, monkeypatch):
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from projectstack.api import main as api

    monkeypatch.setenv("PROJECTSTACK_SETTINGS", str(tmp_path / "settings.json"))
    for key in ("grafana_url", "grafana_ui_url", "monitoring_mode"):
        monkeypatch.setitem(api._settings, key, "")
    client = TestClient(api.app)

    assert client.post("/api/monitoring/setup", json={"mode": "external"}).status_code == 400
    bad = client.post("/api/monitoring/setup", json={"mode": "external", "influxdb_url": fake.url,
                                                     "grafana_url": fake.url, "grafana_token": "bad"})
    assert bad.status_code == 400 and "rejected the sign-in" in bad.json()["detail"]
    assert api._settings["grafana_url"] == ""

    res = client.post("/api/monitoring/setup", json={"mode": "external", "influxdb_url": fake.url,
                                                     "grafana_url": fake.url, "grafana_token": "good"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"]["enabled"] and body["status"]["mode"] == "external"
    assert api._settings["grafana_url"] == f"{fake.url}/write?db=jmeter"
    assert api._settings["grafana_ui_url"].endswith("/d/projectstack-jmeter/projectstack-jmeter-live")
    assert json.loads((tmp_path / "settings.json").read_text())["grafana_url"] == api._settings["grafana_url"]

    # The Backend Listener in a generated script writes there
    from projectstack.generator.jmx_generator import generate_jmx
    from tests.test_jmx_generator import _req
    jmx = tmp_path / "t.jmx"
    req = _req(url="http://app.test/")
    generate_jmx([req], [], jmx, test_name="Checkout", grafana_url=api._settings["grafana_url"])
    text = jmx.read_text()
    assert "InfluxdbBackendListenerClient" in text and f"{fake.url}/write?db=jmeter" in text
    # The metrics sender must be a sender class: with the listener client there, JMeter quits silently
    import xml.etree.ElementTree as ET
    args = {ep.get("name"): ep.findtext("stringProp[@name='Argument.value']")
            for ep in ET.parse(jmx).iter("elementProp") if ep.get("elementType") == "Argument"}
    assert args["influxdbMetricsSender"] == "org.apache.jmeter.visualizers.backend.influxdb.HttpMetricsSender"
    assert args["application"] == "Checkout"

    off = client.post("/api/monitoring/disable").json()
    assert off["enabled"] is False and api._settings["grafana_url"] == ""
    assert client.get("/api/grafana-dashboard/nope").status_code == 404
