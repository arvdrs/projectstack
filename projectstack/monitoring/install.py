"""
Installs what live monitoring needs on this computer, as its own process so it outlives the
app reloading: `python -m projectstack.monitoring.install [--brew BREW] [--grafana]`.

- --brew: InfluxDB 1.x with Homebrew (`brew install influxdb@1`).
- --grafana: Grafana's official build from dl.grafana.com, for this system and processor,
  checked against its pinned SHA-256 and unpacked into ~/.projectstack/monitoring/grafana-dist.
  An interrupted download continues where it stopped on the next try.

Progress goes to stdout (the app shows the end of it); the exit code says whether it worked.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import requests

from projectstack.monitoring.grafana_stack import (
    GRAFANA_DIST, GRAFANA_SHA256, GRAFANA_VERSION, MON_DIR, grafana_download,
)


def say(msg: str) -> None:
    print(msg, flush=True)


def install_influxdb(brew: str) -> bool:
    say("==> InfluxDB 1.x: brew install influxdb@1")
    env = {**os.environ, "HOMEBREW_NO_AUTO_UPDATE": "1", "HOMEBREW_NO_ENV_HINTS": "1", "NONINTERACTIVE": "1"}
    code = subprocess.run([brew, "install", "influxdb@1"], env=env, stdin=subprocess.DEVNULL).returncode
    if code:
        say(f"✘ brew install influxdb@1 ended with code {code}")
    return code == 0


def _download(url: str, dest: Path, attempts: int = 8) -> None:
    """Download url to dest, continuing a partial file, with retries."""
    part = dest.with_name(dest.name + ".part")
    for attempt in range(1, attempts + 1):
        have = part.stat().st_size if part.exists() else 0
        headers = {"Range": f"bytes={have}-"} if have else {}
        try:
            with requests.get(url, headers=headers, stream=True, timeout=(15, 60)) as r:
                if r.status_code == 416:                 # already complete
                    break
                r.raise_for_status()
                if have and r.status_code != 206:        # the server ignored the range: start over
                    have = 0
                total = have + int(r.headers.get("Content-Length") or 0)
                last = time.monotonic()
                with open(part, "ab" if have else "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        f.write(chunk)
                        have += len(chunk)
                        if time.monotonic() - last > 3:
                            last = time.monotonic()
                            pct = f"{have * 100 // total}%" if total else ""
                            say(f"   {have >> 20} of {total >> 20} MB {pct}")
                if total and have < total:
                    raise requests.ConnectionError(f"connection closed at {have >> 20} of {total >> 20} MB")
            break
        except requests.RequestException as exc:
            if attempt == attempts:
                raise
            say(f"   {exc}; trying again ({attempt}/{attempts - 1})")
            time.sleep(min(30, 2 * attempt))
    part.rename(dest)


def install_grafana() -> bool:
    found = grafana_download()
    if not found:
        say(f"✘ Grafana has no download for this system ({sys.platform}); install it with your packages")
        return False
    url, platform = found
    say(f"==> Grafana {GRAFANA_VERSION} ({platform}) from dl.grafana.com")
    downloads = MON_DIR / "downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    archive = downloads / url.rsplit("/", 1)[1]
    try:
        if not archive.exists():
            _download(url, archive)
    except requests.RequestException as exc:
        say(f"✘ The download failed: {exc}. Try again: it continues where it stopped.")
        return False

    say("==> Checking the download")
    digest = hashlib.sha256()
    with open(archive, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    if digest.hexdigest() != GRAFANA_SHA256[platform]:
        archive.unlink(missing_ok=True)
        say("✘ The download is damaged (its SHA-256 does not match); it was deleted. Try again.")
        return False

    say("==> Unpacking")
    tmp = GRAFANA_DIST / ".unpacking"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    with tarfile.open(archive) as tar:
        tar.extractall(tmp, filter="tar")
    tops = [p for p in tmp.iterdir() if p.is_dir()]
    if len(tops) != 1 or not (tops[0] / "bin" / "grafana").exists():
        say("✘ The archive does not look like Grafana")
        return False
    target = GRAFANA_DIST / f"grafana-{GRAFANA_VERSION}"
    shutil.rmtree(target, ignore_errors=True)
    tops[0].rename(target)
    shutil.rmtree(tmp, ignore_errors=True)
    archive.unlink(missing_ok=True)
    say(f"✔︎ Grafana {GRAFANA_VERSION} in {target}")
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--brew", help="Homebrew, to install InfluxDB 1.x")
    ap.add_argument("--grafana", action="store_true", help="download Grafana")
    args = ap.parse_args(argv)
    ok = True
    if args.brew:
        ok = install_influxdb(args.brew) and ok
    if args.grafana:
        ok = install_grafana() and ok
    say("✔︎ Done" if ok else "✘ Not everything was installed")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
