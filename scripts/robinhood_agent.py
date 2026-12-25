"""macOS user agent: run the local read-only Sidecar alongside Argus Compose."""

import argparse
import os
import plistlib
import shutil
import signal
import socket
import subprocess
import threading
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
LABEL = "local.argus.robinhood"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
SOCKET = Path.home() / ".docker" / "run" / "docker.sock"
SIDECAR = ROOT / ".venv" / "bin" / "argus-robinhood-sidecar"
URL = "http://host.docker.internal:8765"


def backend_running(docker):
    if not SOCKET.is_socket():
        return False
    filters = [
        "status=running",
        "label=com.docker.compose.project=argus",
        "label=com.docker.compose.service=backend",
        f"label=com.docker.compose.project.working_dir={ROOT}",
    ]
    try:
        result = subprocess.run(
            [docker, "--host", f"unix://{SOCKET}", "ps", "--quiet"]
            + [f"--filter={item}" for item in filters],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=4,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return len(result.stdout.split()) == 1


def sidecar_settings(config):
    for flag in ("ARGUS_ENABLE_EXTERNAL_MARKET_DATA", "ARGUS_ENABLE_ROBINHOOD"):
        if (config.get(flag) or "").lower() not in {"1", "true", "yes", "on"}:
            return None
    if (config.get("ARGUS_MARKET_DATA_PROVIDER") or "01").lower() not in {
        "01",
        "robinhood",
    }:
        return None
    if (config.get("ARGUS_ROBINHOOD_SIDECAR_URL") or URL).rstrip("/") != URL:
        return None
    token = config.get("ARGUS_ROBINHOOD_SIDECAR_TOKEN")
    manifest = config.get("ARGUS_ROBINHOOD_APPROVED_MANIFEST")
    if not token or not manifest:
        return None
    return {
        "ARGUS_ROBINHOOD_SIDECAR_TOKEN": token,
        "ARGUS_ROBINHOOD_APPROVED_MANIFEST": manifest,
        "ARGUS_ROBINHOOD_ENABLE_HISTORICALS": (
            config.get("ARGUS_ROBINHOOD_ENABLE_HISTORICALS") or "false"
        ),
    }


def start(settings):
    # Never send credentials to, or take over, an existing listener.
    with socket.socket() as probe:
        probe.settimeout(1)
        if probe.connect_ex(("127.0.0.1", 8765)) == 0:
            return None
    env = {
        k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "USER") if k in os.environ
    }
    return subprocess.Popen(
        [SIDECAR, "serve", "--host", "127.0.0.1", "--port", "8765"],
        cwd=ROOT,
        env={**env, **settings},
    )


def stop(child):
    if child is not None and child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=8)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def watch(docker, shutdown):
    child = active = None
    try:
        while not shutdown.is_set():
            desired = None
            if backend_running(docker):
                desired = sidecar_settings(
                    dotenv_values(ROOT / ".env", interpolate=False)
                )
            if desired != active or (child is not None and child.poll() is not None):
                stop(child)
                child = None
                active = desired
            if desired and child is None:
                child = start(desired)
            shutdown.wait(10)
    finally:
        stop(child)


def install():
    docker = shutil.which("docker")
    if not docker or not SIDECAR.is_file():
        raise SystemExit("Install Docker Desktop and the Argus Robinhood extra first.")
    job = {
        "Label": LABEL,
        "ProgramArguments": [
            str(ROOT / ".venv/bin/python"),
            str(Path(__file__).resolve()),
            "--watch",
            docker,
        ],
        "KeepAlive": True,
        "ProcessType": "Background",
        "ThrottleInterval": 15,
    }
    PLIST.parent.mkdir(exist_ok=True)
    with PLIST.open("xb") as stream:
        plistlib.dump(job, stream)
    subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", PLIST], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--install", action="store_true")
    mode.add_argument("--watch", metavar="DOCKER")
    args = parser.parse_args()
    if args.install:
        install()
    else:
        shutdown = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: shutdown.set())
        signal.signal(signal.SIGINT, lambda *_: shutdown.set())
        watch(args.watch, shutdown)
