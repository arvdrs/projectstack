"""
ProjectStack settings, shared by the web API and the CLI.

Settings live in ~/.projectstack_settings.json (PROJECTSTACK_SETTINGS overrides
the path). Keys the running code does not know are preserved, so a newer CLI and
an older web app can share one file without losing each other's settings.

Environment variables override the file for the results store, so CI can be
configured without a settings file:

  PSTACK_CLICKHOUSE_URL       clickhouse://user:password@host:8123/database?secure=1
  PSTACK_CLICKHOUSE_HOST / _PORT / _USER / _PASSWORD / _DATABASE / _SECURE
  PSTACK_RUNS_DIR             folder for per-run artifacts (reports, findings)

PSTACK_DEFAULT_<SETTING> changes a default instead (the Docker image points ollama_url
at the host this way); a value saved in Settings still wins over it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

DEFAULT_SETTINGS: dict[str, str] = {
    "ai_provider": "ollama",
    "anthropic_api_key": "",
    "openai_api_key": "",
    "groq_api_key": "",
    "gemini_api_key": "",
    "ollama_url": "http://localhost:11434",
    "ollama_model": "gemma4",
    "jmeter_path": "jmeter",
    "default_threads": "1",
    "default_rampup": "1",
    "default_loops": "1",
    "grafana_url": "",                    # InfluxDB write URL: scripts get JMeter's Backend Listener when set
    "grafana_ui_url": "",                 # the Grafana dashboard live metrics show in
    "monitoring_mode": "",                # local (InfluxDB + Grafana started by ProjectStack) | external | ""
    "gmail_address": "",
    "gmail_app_password": "",
    # Results analysis — a local ClickHouse by default (deploy/clickhouse/docker-compose.yml)
    "clickhouse_host": "localhost",
    "clickhouse_port": "8123",
    "clickhouse_user": "projectstack",
    "clickhouse_password": "projectstack",
    "clickhouse_database": "projectstack",
    "clickhouse_secure": "false",
    "results_retention_days": "180",
    # Optional SELECT-only user for `pstack ask` (profile readonly = 2); empty: the user above, read-only per query
    "clickhouse_ask_user": "",
    "clickhouse_ask_password": "",
    # Server metrics from the cloud (read-only). Empty keys: the machine's own sign-in is used —
    # an AWS CLI profile / SSO session / instance role, or `az login` / managed identity.
    "aws_profile": "",
    "aws_region": "",
    "aws_access_key_id": "",
    "aws_secret_access_key": "",
    "aws_session_token": "",
    "azure_subscription_id": "",
    "azure_tenant_id": "",
    "azure_client_id": "",
    "azure_client_secret": "",
    "cloud_auto_fetch": "true",          # fetch a scenario's saved resources when a run is analysed
    # AI provider per task, JSON: {"report": "claude", "ask": "gemini", "correlation": "ollama/mistral"}.
    # Empty: correlation follows ai_provider; report and ask use Claude when an Anthropic key is set, else Gemini.
    "llm_tasks": "",
    "llm_models": "",                     # JSON: default model per provider, e.g. {"claude": "claude-opus-5-5"}
    "runs_dir": str(Path.home() / ".projectstack" / "runs"),
}

for _key in DEFAULT_SETTINGS:
    if os.environ.get(f"PSTACK_DEFAULT_{_key.upper()}"):
        DEFAULT_SETTINGS[_key] = os.environ[f"PSTACK_DEFAULT_{_key.upper()}"]

# Set by the Docker image: the machine's browser and cloud sign-ins are outside the container
IN_DOCKER = os.environ.get("PSTACK_IN_DOCKER") == "1"

SECRET_FIELDS = (
    "anthropic_api_key", "openai_api_key", "groq_api_key", "gemini_api_key", "gmail_app_password",
    "clickhouse_password", "clickhouse_ask_password",
    "aws_secret_access_key", "aws_session_token", "azure_client_secret",
)

_ENV_OVERRIDES = {
    "clickhouse_host": "PSTACK_CLICKHOUSE_HOST",
    "clickhouse_port": "PSTACK_CLICKHOUSE_PORT",
    "clickhouse_user": "PSTACK_CLICKHOUSE_USER",
    "clickhouse_password": "PSTACK_CLICKHOUSE_PASSWORD",
    "clickhouse_database": "PSTACK_CLICKHOUSE_DATABASE",
    "clickhouse_secure": "PSTACK_CLICKHOUSE_SECURE",
    "runs_dir": "PSTACK_RUNS_DIR",
}


def settings_path() -> Path:
    return Path(os.environ.get("PROJECTSTACK_SETTINGS") or Path.home() / ".projectstack_settings.json")


def _read_file() -> dict[str, str]:
    try:
        saved = json.loads(settings_path().read_text())
        return {str(k): str(v) for k, v in saved.items()} if isinstance(saved, dict) else {}
    except (OSError, ValueError):
        return {}


def load_settings(apply_env: bool = True) -> dict[str, str]:
    """Defaults, then the settings file (all keys), then environment overrides."""
    settings = {**DEFAULT_SETTINGS, **_read_file()}
    if apply_env:
        for key, var in _ENV_OVERRIDES.items():
            if os.environ.get(var):
                settings[key] = os.environ[var]
    return settings


def save_settings(values: dict[str, str]) -> None:
    """Write settings, keeping keys already in the file that `values` does not mention."""
    merged = {**_read_file(), **{str(k): str(v) for k, v in values.items()}}
    path = settings_path()
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(merged, indent=2))
    os.replace(tmp, path)
