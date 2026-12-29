#!/usr/bin/env python3
"""Unified installer for the PIS production-intelligence stack.

Starts the shared PostgreSQL/AGE database, the PIS backend and the APS
backend/frontend/reverse-proxy as ONE Compose project (`pis`) so the database
volume (`pis_postgres-data`) and the fixed `pis_mes_net` network are shared
and never duplicated.

Design rules
------------
* Standard library only (Python 3.10+); no pip installs.
* Idempotent: safe to re-run. Existing credentials/tokens are preserved,
  missing secrets are generated once, existing data volumes are never removed.
* The root `.env` is the single source of truth. `pis/.env` and `aps/.env`
  are regenerated as managed copies (with a timestamped backup of anything
  they held before) so Compose interpolation can never drift between stacks.
* Secrets are redacted from all console and log output.

Usage
-----
    ./install.sh                 # install / update everything
    ./install.sh --check         # preflight only, change nothing
    ./install.sh --dry-run       # print the full plan, change nothing
    ./install.sh --verify-only   # health-check a running stack
    ./install.sh --build         # force image rebuild before start

ERPNext wiring (opt-in, phase 2):

    ./install.sh --with-erpnext --erpnext-site frontend \
        --erpnext-bench-container comp_demo-bench-1
    ./install.sh --with-erpnext --erpnext-site frontend \
        --erpnext-bench-path /path/to/frappe-bench

Installs/updates the `pis_bridge` app on the bench (idempotent), configures
the site (`pis_api_base_url`, `pis_api_token`, ...), provisions/validates the
webhook API credential, points PIS at the receiver and verifies the route.
`--erpnext-bench-container` may be omitted when exactly one bench container
is attached to `pis_mes_net`.

ERPNext on another device (opt-in):

    ./install.sh --remote-erpnext-url http://192.168.1.50:8000 \
        [--remote-erpnext-token <api_key>:<api_secret>] [--remote-lan-ip IP]

Use this when ERPNext runs on a different machine (there is no local bench
to wire): the installer points PIS at that site's pis_bridge receiver
(ERPNEXT_WEBHOOK_URL / ERPNEXT_WEBHOOK_TOKEN in the root .env), probes the
receiver from inside pis-backend (never fatal - the remote device may not be
wired yet), and prints the exact commands to run on the ERPNext device
(copy/install pis_bridge, point the site at this host, generate the webhook
credential). Mutually exclusive with --with-erpnext.

MES extras (opt-in, phase 3):

    ./install.sh --with-mes-oee --mes-base-url http://localhost:8000
    ./install.sh --with-erpsim        # preflight-only readiness report

`--with-mes-oee` validates the OEE relay configuration
(`mes/tools/pis_oee_reporter.py`) and runs a read-only `--dry-run` pull;
scheduling stays manual (see README). `--with-erpsim` only reports erpsim
readiness (files + ERPSIM_HOME) and changes nothing - erpsim itself is
deferred by the 2026-12-28 scope decision.

ERPNext -> APS sync (opt-in, phase 4):

    ./install.sh --verify-only --with-aps-sync

`--with-aps-sync` runs aps/tools/erpnext_aps_sync.py with --dry-run only
(reads the ERPNext site and the APS tables, prints the diff, writes
nothing). Uses MES_BASE_URL + APS_HTTP_PORT from the root .env; applying
changes (`--apply`) stays manual - see README "ERPNext -> APS sync".
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import secrets as pysecrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

PROJECT_NAME = "pis"
COMPOSE_FILE = Path("aps") / "docker-compose.yaml"
MIN_DOCKER_VERSION = (20, 10)
MIN_COMPOSE_VERSION = (2, 20)

# Canonical key order for generated .env files.
ENV_ORDER = [
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_DB",
    "POSTGRES_PORT",
    "PIS_API_PORT",
    "APS_HTTP_PORT",
    "PIS_API_TOKEN",
    "ERPNEXT_WEBHOOK_URL",
    "ERPNEXT_WEBHOOK_TOKEN",
    "ERPNEXT_WEBHOOK_TIMEOUT_SECONDS",
    "ERPNEXT_WEBHOOK_MAX_ATTEMPTS",
    "MES_BASE_URL",
    "PIS_SHIFT_ID",
    "MES_API_KEY",
    "MES_API_SECRET",
    "LOG_LEVEL",
    "INCLUDE_CALENDARS",
    "INCLUDE_DUE_DATES",
    "PLANNING_HORIZON_DAYS",
]

# Compose fallbacks (must match pis/compose.yaml and aps/docker-compose.yaml).
DEFAULTS = {
    "POSTGRES_USER": "postgresUser",
    "POSTGRES_PASSWORD": "postgresPass",
    "POSTGRES_DB": "postgresDB",
    "POSTGRES_PORT": "5432",
    "PIS_API_PORT": "8001",
    "APS_HTTP_PORT": "80",
    "ERPNEXT_WEBHOOK_URL": "",
    "ERPNEXT_WEBHOOK_TOKEN": "",
    "ERPNEXT_WEBHOOK_TIMEOUT_SECONDS": "10",
    "ERPNEXT_WEBHOOK_MAX_ATTEMPTS": "3",
    "LOG_LEVEL": "INFO",
    "INCLUDE_CALENDARS": "false",
    "INCLUDE_DUE_DATES": "false",
    "PLANNING_HORIZON_DAYS": "14",
}

# Values that must never be printed.
SECRET_KEYS = ("POSTGRES_PASSWORD", "PIS_API_TOKEN", "ERPNEXT_WEBHOOK_TOKEN",
               "MES_API_SECRET")

MANAGED_HEADER = (
    "# MANAGED FILE - generated by scripts/install.py.\n"
    "# Edit the root .env and re-run the installer; direct edits here are\n"
    "# overwritten on the next run (a timestamped backup is kept).\n"
)

LEGACY_VOLUMES = ("aps_postgres-data", "aps_scheduling_postgres-data")

REQUIRED_FILES = (
    Path("aps/docker-compose.yaml"),
    Path("aps/nginx.conf"),
    Path("aps/aps_backend/Dockerfile"),
    Path("aps/aps-frontend/Dockerfile"),
    Path("pis/compose.yaml"),
    Path("pis/Dockerfile"),
    Path("pis/postgres/init/database_schema_init.sql"),
)


class InstallerError(RuntimeError):
    """Fatal, user-actionable error."""


class Logger:
    """Console + file logger with secret redaction."""

    def __init__(self, log_path: Path, secrets: list[str] | None = None):
        self.log_path = log_path
        self.secrets = [s for s in (secrets or []) if s]

    def redact(self, text: str) -> str:
        for secret in self.secrets:
            if secret:  # never replace(""): it would insert between chars
                text = text.replace(secret, "<redacted>")
        return text

    def log(self, msg: str) -> None:
        self._emit(f"[INFO] {msg}")

    def ok(self, msg: str) -> None:
        self._emit(f"[ OK ] {msg}")

    def warn(self, msg: str) -> None:
        self._emit(f"[WARN] {msg}")

    def fail(self, msg: str) -> None:
        self._emit(f"[FAIL] {msg}")

    def _emit(self, line: str) -> None:
        line = self.redact(line)
        print(line, flush=True)
        try:
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass  # logging to file must never break the install


# ---------------------------------------------------------------------------
# .env handling
# ---------------------------------------------------------------------------


def parse_env(text: str) -> dict[str, str]:
    """Parse a dotenv file into a dict. Comments/blank lines are skipped,
    surrounding single/double quotes are stripped, `export ` prefixes ignored."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def read_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    return parse_env(path.read_text(encoding="utf-8"))


def write_env_file(path: Path, values: dict[str, str], header: str,
                   backup: bool = True, stamp: str = "") -> bool:
    """Write `values` in canonical order (unknown keys appended, sorted).

    Returns True if the file was created or changed. Backs up an existing
    file as `<name>.env.bak.<stamp>` before overwriting, and restricts
    permissions to 0600 on POSIX systems.
    """
    ordered = [k for k in ENV_ORDER if k in values]
    ordered += sorted(k for k in values if k not in ENV_ORDER)
    lines = [header.rstrip("\n"), ""]
    lines += [f"{k}={values[k]}" for k in ordered]
    new_text = "\n".join(lines) + "\n"

    if path.is_file():
        old_text = path.read_text(encoding="utf-8")
        if old_text == new_text:
            return False
        if backup:
            bak = path.with_name(f"{path.name}.bak.{stamp}")
            shutil.copy2(path, bak)
            _restrict(bak)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new_text, encoding="utf-8")
    _restrict(path)
    return True


def _restrict(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Subprocess helpers
# ---------------------------------------------------------------------------


def run(cmd: list[str], *, check: bool = False, capture: bool = True,
        timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        check=check,
        capture_output=capture,
        text=True,
        timeout=timeout,
    )


def compose_command(root: Path, *args: str) -> list[str]:
    """Canonical compose invocation: one project, root env file, APS compose."""
    return [
        "docker", "compose",
        "-p", PROJECT_NAME,
        "--env-file", str(root / ".env"),
        "-f", str(COMPOSE_FILE),
        *args,
    ]


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------


def parse_version(text: str) -> tuple[int, ...] | None:
    """Extract a leading dotted version like '20.10' / 'v2.20' from text."""
    match = re.search(r"(\d+)(?:\.(\d+))?", text)
    if not match:
        return None
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    return (major, minor)


def check_layout(root: Path, log: Logger) -> None:
    missing = [str(p) for p in REQUIRED_FILES if not (root / p).is_file()]
    if missing:
        raise InstallerError(
            "repository layout unexpected, missing:\n  " + "\n  ".join(missing)
            + "\nRun the installer from a full checkout of this repository."
        )
    log.ok("repository layout OK")


def check_docker(log: Logger) -> None:
    if not shutil.which("docker"):
        raise InstallerError("docker CLI not found. Install Docker and re-run.")
    try:
        proc = run(["docker", "info"], timeout=60)
    except (subprocess.SubprocessError, OSError) as exc:
        raise InstallerError(f"docker daemon not reachable: {exc}") from exc
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        raise InstallerError(
            "docker daemon not usable. Is Docker running and is the user in "
            f"the 'docker' group?\n{stderr}"
        )
    log.ok("docker daemon reachable")


def check_compose_version(log: Logger) -> None:
    try:
        proc = run(["docker", "compose", "version", "--short"], timeout=60)
    except (subprocess.SubprocessError, OSError) as exc:
        raise InstallerError(f"docker compose not available: {exc}") from exc
    version_text = (proc.stdout or "").strip()
    version = parse_version(version_text)
    if version is None or version < MIN_COMPOSE_VERSION:
        raise InstallerError(
            f"docker compose {version_text or '?'} is too old; "
            f">= {'.'.join(map(str, MIN_COMPOSE_VERSION))} is required "
            "(Compose `include` support)."
        )
    log.ok(f"docker compose {version_text}")


def port_in_use_by_stack(port: str) -> bool:
    """True if the port is already published by one of our containers."""
    try:
        proc = run(
            ["docker", "ps", "--filter", f"publish={port}",
             "--format", "{{.Names}}"],
            timeout=30,
        )
    except (subprocess.SubprocessError, OSError):
        return False
    names = [n for n in (proc.stdout or "").split() if n]
    known = {"pis-postgres", "pis-backend", "aps-backend", "aps-frontend",
             "aps-reverse-proxy"}
    return bool(names) and all(n in known for n in names)


def check_ports(root: Path, env: dict[str, str], log: Logger) -> None:
    for key in ("POSTGRES_PORT", "PIS_API_PORT", "APS_HTTP_PORT"):
        port = env.get(key) or DEFAULTS[key]
        if not port.isdigit():
            raise InstallerError(f"{key}={port!r} is not a valid port number")
        if port_in_use_by_stack(port):
            log.ok(f"port {port} ({key}) already used by this stack")
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(1.0)
            in_use = sock.connect_ex(("127.0.0.1", int(port))) == 0
        if in_use:
            raise InstallerError(
                f"port {port} ({key}) is occupied by another process. "
                "Free it or change the *_PORT value in the root .env."
            )
        log.ok(f"port {port} ({key}) free")


def warn_legacy_volumes(log: Logger) -> None:
    try:
        proc = run(["docker", "volume", "ls", "--format", "{{.Name}}"],
                   timeout=30)
    except (subprocess.SubprocessError, OSError):
        return
    names = set((proc.stdout or "").split())
    found = [v for v in LEGACY_VOLUMES if v in names]
    for vol in found:
        log.warn(
            f"legacy volume '{vol}' detected (old APS-private database). "
            "The installer does NOT use or delete it. Inspect with "
            f"`docker volume inspect {vol}` and remove it manually once you "
            "are sure its data is not needed."
        )


# ---------------------------------------------------------------------------
# Credential resolution
# ---------------------------------------------------------------------------


def generate_secrets(env: dict[str, str], log: Logger) -> dict[str, str]:
    """Fill missing secret values with freshly generated ones."""
    env = dict(env)
    if not env.get("POSTGRES_PASSWORD"):
        env["POSTGRES_PASSWORD"] = pysecrets.token_urlsafe(24)
        log.ok("generated a new POSTGRES_PASSWORD")
    if not env.get("PIS_API_TOKEN"):
        env["PIS_API_TOKEN"] = pysecrets.token_urlsafe(32)
        log.ok("generated a new PIS_API_TOKEN")
    return env


def resolve_credentials(root: Path, env: dict[str, str], log: Logger,
                        *, dry_run: bool = False) -> dict[str, str]:
    """Pick POSTGRES_* credentials that match the existing data volume.

    Candidate order: current env (root/aps/pis .env merge), then Compose
    defaults. If the database container is running, each candidate is probed
    with a real `SELECT 1`; the first that authenticates wins. If the volume
    exists but the container is not running we cannot probe, so we keep the
    merged values and warn. On a fresh install the merged values stand and
    the volume will be initialized with them (secrets are generated by the
    caller *after* this step).
    """
    env = dict(env)
    cred_keys = ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB")
    merged = {k: env.get(k) or DEFAULTS[k] for k in cred_keys}
    candidates = [merged]
    defaults = {k: DEFAULTS[k] for k in cred_keys}
    if merged != defaults:
        candidates.append(defaults)

    state = _container_state("pis-postgres")
    if state == "running":
        for cand in candidates:
            if probe_database(cand, dry_run=dry_run):
                log.ok("database credentials verified against running instance")
                return {**env, **cand}
        raise InstallerError(
            "pis-postgres is running but none of the configured POSTGRES_* "
            "credential sets could authenticate. Check the root .env (or "
            "pis/.env, aps/.env) and re-run."
        )

    if _volume_exists("pis_postgres-data") or state != "missing":
        log.warn(
            "pis_postgres-data volume exists but pis-postgres is not "
            "running; cannot verify credentials. Using the configured "
            "POSTGRES_* values - if startup fails with auth errors, fix "
            "them in the root .env and re-run."
        )
    else:
        log.ok("no existing database volume; it will be initialized fresh")
    return {**env, **merged}


def _container_state(name: str) -> str:
    try:
        proc = run(["docker", "inspect", "-f", "{{.State.Status}}", name],
                   timeout=30)
    except (subprocess.SubprocessError, OSError):
        return "missing"
    if proc.returncode != 0:
        return "missing"
    return (proc.stdout or "").strip() or "missing"


def _volume_exists(name: str) -> bool:
    try:
        proc = run(["docker", "volume", "inspect", name], timeout=30)
    except (subprocess.SubprocessError, OSError):
        return False
    return proc.returncode == 0


def probe_database(creds: dict[str, str], *, dry_run: bool = False) -> bool:
    """Try `SELECT 1` against the running pis-postgres with these creds."""
    if dry_run:
        return True
    url = (
        "postgresql://{user}:{pw}@127.0.0.1:5432/{db}".format(
            user=urllib.parse.quote(creds["POSTGRES_USER"], safe=""),
            pw=urllib.parse.quote(creds["POSTGRES_PASSWORD"], safe=""),
            db=urllib.parse.quote(creds["POSTGRES_DB"], safe=""),
        )
    )
    try:
        proc = run(
            ["docker", "exec", "pis-postgres",
             "psql", url, "-tAc", "SELECT 1"],
            timeout=30,
        )
    except (subprocess.SubprocessError, OSError):
        return False
    return proc.returncode == 0 and "1" in (proc.stdout or "")


# ---------------------------------------------------------------------------
# Compose lifecycle
# ---------------------------------------------------------------------------


def stack_up(root: Path, *, build: bool, dry_run: bool, log: Logger) -> None:
    args = ["up", "-d"]
    if build:
        args.append("--build")
    cmd = compose_command(root, *args)
    if dry_run:
        log.log("would run: " + " ".join(cmd))
        return
    log.log("running: " + " ".join(cmd))
    proc = run(cmd, timeout=1800, capture=False)
    if proc.returncode != 0:
        raise InstallerError(
            "docker compose up failed. Re-run with --verify-only after "
            "fixing, or inspect: docker compose -p pis logs"
        )
    log.ok("compose stack started")


CORE_CONTAINERS = (
    "pis-postgres",
    "pis-backend",
    "aps-backend",
    "aps-frontend",
    "aps-reverse-proxy",
)


def wait_for_stack(timeout_s: int = 300, log: Logger | None = None) -> None:
    """Wait until every core container is running (and healthy if it has a
    healthcheck). Polls; no fixed sleeps."""
    deadline = time.monotonic() + timeout_s
    pending = set(CORE_CONTAINERS)
    while pending and time.monotonic() < deadline:
        for name in sorted(pending):
            state = _container_state(name)
            if state != "running":
                continue
            health = _container_health(name)
            if health in ("", "healthy"):
                pending.discard(name)
        if pending:
            time.sleep(2)
    if pending:
        raise InstallerError(
            "containers did not become healthy in time: "
            + ", ".join(sorted(pending))
            + ". Inspect with: docker compose -p pis ps / logs"
        )
    if log:
        log.ok("all core containers running")


def _container_health(name: str) -> str:
    try:
        proc = run(["docker", "inspect", "-f",
                    "{{if .State.Health}}{{.State.Health.Status}}{{end}}",
                    name], timeout=30)
    except (subprocess.SubprocessError, OSError):
        return "missing"
    if proc.returncode != 0:
        return "missing"
    return (proc.stdout or "").strip()


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def http_get(url: str, *, headers: dict[str, str] | None = None,
             timeout: int = 10) -> tuple[int, str]:
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except OSError as exc:
        raise InstallerError(f"cannot reach {url}: {exc}") from exc


def verify_stack(root: Path, env: dict[str, str], log: Logger) -> None:
    log.log("verifying stack ...")
    wait_for_stack(log=log)

    pis_port = env.get("PIS_API_PORT") or DEFAULTS["PIS_API_PORT"]
    aps_port = env.get("APS_HTTP_PORT") or DEFAULTS["APS_HTTP_PORT"]
    token = env.get("PIS_API_TOKEN") or ""
    failures: list[str] = []

    def check(label: str, fn) -> None:
        try:
            fn()
            log.ok(label)
        except (InstallerError, AssertionError) as exc:
            failures.append(label)
            log.fail(f"{label}: {exc}")

    # 1. PIS health endpoint (auth-exempt).
    def pis_health():
        status, _ = http_get(f"http://localhost:{pis_port}/api/v1/health")
        assert status == 200, f"expected 200, got {status}"
    check(f"PIS health (http://localhost:{pis_port}/api/v1/health)", pis_health)

    # 2. PIS auth behaviour.
    def pis_auth():
        url = f"http://localhost:{pis_port}/api/v1/calendar/shifts"
        if token:
            status, _ = http_get(url)
            assert status == 401, f"unauthenticated request expected 401, got {status}"
            status, _ = http_get(url, headers={"Authorization": f"Bearer {token}"})
            assert status == 200, f"authenticated request expected 200, got {status}"
        else:
            status, _ = http_get(url)
            assert status == 200, f"expected 200 without token, got {status}"
    check("PIS API auth", pis_auth)

    # 3. APS readiness (checks the aps schema). Run inside the container
    #    because nginx does not proxy /ready. Retries: the backend may still
    #    be booting right after `up -d`.
    def aps_ready():
        script = """
import sys
import time
import urllib.error
import urllib.request

deadline = time.time() + 120
last = "no attempt"
while time.time() < deadline:
    try:
        with urllib.request.urlopen("http://localhost:8000/ready", timeout=5) as r:
            print(r.status)
            sys.exit(0)
    except urllib.error.HTTPError as e:
        last = f"HTTP {e.code}"
    except OSError:
        last = "connection failed"
    time.sleep(2)
print(last)
sys.exit(1)
"""
        try:
            proc = subprocess.run(
                ["docker", "exec", "-i", "aps-backend", "python", "-"],
                input=script, capture_output=True, text=True, timeout=180,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            raise InstallerError(str(exc)) from exc
        assert proc.returncode == 0 and "200" in (proc.stdout or ""), \
            (proc.stdout or proc.stderr or "no output").strip()[:200]
    check("APS backend /ready (aps schema initialized)", aps_ready)

    # 4. APS frontend through the reverse proxy.
    def aps_frontend():
        status, _ = http_get(f"http://localhost:{aps_port}/")
        assert status == 200, f"expected 200, got {status}"
    check(f"APS frontend via proxy (http://localhost:{aps_port}/)", aps_frontend)

    # 5. Database schemas.
    def db_schemas():
        creds_ok = probe_database({
            "POSTGRES_USER": env.get("POSTGRES_USER") or DEFAULTS["POSTGRES_USER"],
            "POSTGRES_PASSWORD": env.get("POSTGRES_PASSWORD") or DEFAULTS["POSTGRES_PASSWORD"],
            "POSTGRES_DB": env.get("POSTGRES_DB") or DEFAULTS["POSTGRES_DB"],
        })
        if not creds_ok:
            raise InstallerError("cannot authenticate to pis-postgres")
        proc = run(["docker", "exec", "pis-postgres", "psql",
                    f"postgresql://{env.get('POSTGRES_USER', 'postgresUser')}:"
                    f"{urllib.parse.quote(env.get('POSTGRES_PASSWORD', ''), safe='')}"
                    f"@127.0.0.1:5432/{env.get('POSTGRES_DB', 'postgresDB')}",
                    "-tAc",
                    "select string_agg(schema_name, ',' order by schema_name) "
                    "from information_schema.schemata "
                    "where schema_name in ('aps','pis','factory')"],
                   timeout=30)
        schemas = (proc.stdout or "").strip()
        for expected in ("aps", "pis", "factory"):
            assert expected in schemas, f"schema '{expected}' missing (found: {schemas or 'none'})"
    check("database schemas (aps, pis, factory)", db_schemas)

    if failures:
        raise InstallerError(
            "verification failed: " + "; ".join(failures)
            + "\nInspect with: docker compose -p pis ps && docker compose -p pis logs"
        )
    log.ok("verification passed")


# ---------------------------------------------------------------------------
# ERPNext / pis_bridge wiring (phase 2, opt-in via --with-erpnext)
# ---------------------------------------------------------------------------

PIS_BRIDGE_SOURCE = Path("mes") / "repos" / "pis_bridge"
CONTAINER_BENCH_DIR = "/home/frappe/frappe-bench"
WEBHOOK_PATH = "/api/method/pis_bridge.api.receive_snapshot"
PIS_MESES_NET = "pis_mes_net"


def webhook_url_for(mode: str, host: str, port: int) -> str:
    """URL PIS uses to reach the pis_bridge receiver."""
    return f"http://{host}:{port}{WEBHOOK_PATH}"


def remote_receiver_url(base_url: str) -> str:
    """Normalise a remote ERPNext base URL and append the receiver path.

    Raises InstallerError on an empty or non-http(s) value.
    """
    url = (base_url or "").strip().rstrip("/")
    if not url:
        raise InstallerError("--remote-erpnext-url must not be empty")
    if not url.startswith(("http://", "https://")):
        raise InstallerError(
            "--remote-erpnext-url must be an absolute http(s) URL of the "
            "ERPNext site, e.g. http://192.168.1.50:8000"
        )
    return url + WEBHOOK_PATH


def detect_lan_ip() -> str | None:
    """Best-effort IPv4 address that peers on the LAN would use for us.

    Uses the UDP-connect trick (no packet is actually sent); returns None
    when no route can be determined.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()
    return ip or None


def parse_generate_keys_output(text: str) -> dict[str, str]:
    """Parse `bench execute ... generate_keys` output into {api_key, api_secret}.

    bench prints a Python dict repr; tolerate JSON too.
    """
    text = (text or "").strip()
    for loader in (json.loads, ast.literal_eval):
        try:
            value = loader(text)
        except (ValueError, SyntaxError):
            continue
        if isinstance(value, dict) and value.get("api_key") and value.get("api_secret"):
            return {"api_key": str(value["api_key"]),
                    "api_secret": str(value["api_secret"])}
    # last resort: pull the two values out of noisy output
    key = re.search(r"['\"]api_key['\"]:\s*['\"]([^'\"]+)['\"]", text)
    secret = re.search(r"['\"]api_secret['\"]:\s*['\"]([^'\"]+)['\"]", text)
    if key and secret:
        return {"api_key": key.group(1), "api_secret": secret.group(1)}
    raise InstallerError(
        "could not parse generate_keys output; expected a dict with "
        "api_key and api_secret. Output was:\n" + text[:400]
    )


def classify_webhook_probe(unauth: object, auth: object) -> str:
    """Classify the two probe responses from the pis_bridge receiver.

    Frappe specifics: an unauthenticated call to a non-guest whitelisted
    method returns 403 (not 401), and a validation error on the payload
    returns 417. So:
      unauth 401/403  -> route exists and auth is enforced
      auth 400..499 (not 401/403) -> credential accepted, junk payload
                                     rejected by validation => ok

    Returns one of: ok | bad-token | no-route | unreachable | unexpected.
    """
    if isinstance(unauth, str) or isinstance(auth, str):
        return "unreachable"
    if unauth not in (401, 403):
        # 404 => app not installed / wrong path; anything else => unexpected
        return "no-route" if unauth == 404 else "unexpected"
    if isinstance(auth, int) and 400 <= auth < 500 and auth not in (401, 403):
        return "ok"  # auth accepted, probe payload rejected by validation
    if auth in (401, 403):
        return "bad-token"
    return "unexpected"


def ensure_apps_txt(text: str, app: str = "pis_bridge") -> tuple[str, bool]:
    """Return (new_text, changed) with `app` present as a whole line."""
    lines = text.splitlines()
    if app in [ln.strip() for ln in lines]:
        return text, False
    lines.append(app)
    return "\n".join(lines) + "\n", True


def merge_site_config(existing: dict, updates: dict[str, str]) -> tuple[dict, list[str]]:
    """Apply `updates` to `existing` site config; return (new, changed_keys).

    Existing keys are preserved; values only change when different.
    """
    new = dict(existing)
    changed = []
    for key, value in updates.items():
        if key in new and str(new[key]) == str(value):
            continue
        new[key] = value
        changed.append(key)
    return new, changed


class ContainerBench:
    """A frappe-bench living inside a docker container (e.g. comp_demo)."""

    kind = "container"

    def __init__(self, container: str, log: Logger):
        self.container = container
        self.log = log
        self.bench_dir = CONTAINER_BENCH_DIR

    def _exec(self, argv: list[str], *, timeout: int = 600,
              stdin: str | None = None) -> subprocess.CompletedProcess:
        cmd = ["docker", "exec", "-w", self.bench_dir]
        if stdin is not None:
            cmd.append("-i")
        cmd += [self.container, *argv]
        return subprocess.run(cmd, input=stdin, capture_output=True, text=True,
                              timeout=timeout)

    def bench(self, *args: str, timeout: int = 900) -> subprocess.CompletedProcess:
        return self._exec(["bench", *args], timeout=timeout)

    def run(self, argv: list[str], **kw) -> subprocess.CompletedProcess:
        return self._exec(argv, **kw)

    def exists(self, relpath: str) -> bool:
        proc = self._exec(["test", "-e", relpath], timeout=30)
        return proc.returncode == 0

    def read_file(self, relpath: str) -> str:
        proc = self._exec(["cat", relpath], timeout=30)
        if proc.returncode != 0:
            raise InstallerError(f"cannot read {relpath}: {proc.stderr.strip()}")
        return proc.stdout

    def write_file(self, relpath: str, content: str, *, backup: bool = False,
                   stamp: str = "") -> None:
        # NOTE: the script goes via -c (argv) and the content via stdin.
        # Never `python3 -`: stdin would then be interpreted as the program
        # (and JSON content is valid Python, so it would "succeed" silently).
        script = (
            "import os, shutil, sys\n"
            "path = sys.argv[1]\n"
            f"stamp = {stamp!r}\n"
            f"backup = {bool(backup)}\n"
            "data = sys.stdin.read()\n"
            "if backup and os.path.exists(path):\n"
            "    shutil.copy2(path, path + '.bak.' + stamp)\n"
            "with open(path, 'w', encoding='utf-8') as fh:\n"
            "    fh.write(data)\n"
        )
        proc = self._exec(["python3", "-c", script, relpath],
                          stdin=content, timeout=60)
        if proc.returncode != 0:
            raise InstallerError(
                f"cannot write {relpath}: {(proc.stderr or proc.stdout).strip()[-300:]}"
            )
        # read-back verification: never trust a silent write
        check = self._exec(["cat", relpath], timeout=30)
        if check.returncode != 0 or check.stdout != content:
            raise InstallerError(
                f"write verification failed for {relpath} (content mismatch "
                "or unreadable after write)"
            )

    def pip_install_editable(self, relpath: str) -> None:
        proc = self._exec(["env/bin/pip", "install", "-e", relpath],
                          timeout=900)
        if proc.returncode != 0:
            raise InstallerError(
                "pip install -e failed: " + (proc.stderr or proc.stdout).strip()[-400:]
            )

    def copy_app_from_host(self, host_src: Path) -> None:
        # docker cp needs the target dir to exist for content-copy semantics
        proc = self._exec(["mkdir", "-p", "apps/pis_bridge"], timeout=30)
        if proc.returncode != 0:
            raise InstallerError(f"mkdir failed: {proc.stderr.strip()}")
        cmd = ["docker", "cp", f"{host_src}/.",
               f"{self.container}:{self.bench_dir}/apps/pis_bridge"]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if proc.returncode != 0:
            raise InstallerError(f"docker cp failed: {proc.stderr.strip()}")

    def restart(self) -> None:
        self.log.log(f"restarting bench container {self.container} ...")
        proc = run(["docker", "restart", self.container], timeout=180)
        if proc.returncode != 0:
            raise InstallerError(f"docker restart failed: {proc.stderr.strip()}")


class HostBench:
    """A frappe-bench living directly on the host filesystem."""

    kind = "host"

    def __init__(self, path: Path, log: Logger):
        self.path = path
        self.log = log
        self.bench_dir = str(path)
        if not shutil.which("bench"):
            raise InstallerError(
                f"bench CLI not found on PATH (expected for {path}). "
                "Install frappe-bench or use --erpnext-bench-container."
            )

    def bench(self, *args: str, timeout: int = 900) -> subprocess.CompletedProcess:
        return subprocess.run(["bench", *args], cwd=self.bench_dir,
                              capture_output=True, text=True, timeout=timeout)

    def run(self, argv: list[str], *, timeout: int = 600,
            stdin: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(argv, cwd=self.bench_dir, input=stdin,
                              capture_output=True, text=True, timeout=timeout)

    def exists(self, relpath: str) -> bool:
        return (self.path / relpath).exists()

    def read_file(self, relpath: str) -> str:
        return (self.path / relpath).read_text(encoding="utf-8")

    def write_file(self, relpath: str, content: str, *, backup: bool = False,
                   stamp: str = "") -> None:
        target = self.path / relpath
        if backup and target.exists():
            shutil.copy2(target, target.with_name(target.name + f".bak.{stamp}"))
        target.write_text(content, encoding="utf-8")

    def pip_install_editable(self, relpath: str) -> None:
        proc = subprocess.run(
            [str(self.path / "env" / "bin" / "pip"), "install", "-e",
             str(self.path / relpath)],
            capture_output=True, text=True, timeout=900,
        )
        if proc.returncode != 0:
            raise InstallerError(
                "pip install -e failed: " + (proc.stderr or proc.stdout).strip()[-400:]
            )

    def copy_app_from_host(self, host_src: Path) -> None:
        shutil.copytree(host_src, self.path / "apps" / "pis_bridge",
                        dirs_exist_ok=True)

    def restart(self) -> None:
        raise InstallerError(
            "--restart-bench is only supported for --erpnext-bench-container; "
            "for a host bench, restart its serve process manually."
        )


def autodetect_bench_container(log: Logger) -> str | None:
    """If exactly one *-bench* container is attached to pis_mes_net, use it."""
    try:
        proc = run(["docker", "network", "inspect", PIS_MESES_NET,
                    "--format", "{{range .Containers}}{{.Name}}\n{{end}}"],
                   timeout=30)
    except (subprocess.SubprocessError, OSError):
        return None
    if proc.returncode != 0:
        return None
    candidates = [n.strip() for n in (proc.stdout or "").splitlines()
                  if "bench" in n.strip()]
    if len(candidates) == 1:
        log.ok(f"auto-detected bench container: {candidates[0]}")
        return candidates[0]
    if len(candidates) > 1:
        log.warn("multiple bench containers on " + PIS_MESES_NET + ": "
                 + ", ".join(candidates) + " - pass --erpnext-bench-container")
    return None


def probe_webhook_receiver(receiver_url: str, token: str,
                           log: Logger) -> tuple[object, object]:
    """POST a junk payload to the receiver from inside pis-backend.

    Returns (status_without_auth, status_with_auth); either may be an
    "ERR ..." string when the request could not be made at all.
    """
    script = """
import sys
import urllib.error
import urllib.request

url, token = sys.argv[1], sys.argv[2]

def post(headers):
    req = urllib.request.Request(url, data=b'{"probe": true}',
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError as e:
        return "ERR " + str(e)

print("UNAUTH", post({"Content-Type": "application/json"}))
print("AUTH", post({"Content-Type": "application/json",
                    "Authorization": "token " + token}))
"""
    try:
        proc = subprocess.run(
            ["docker", "exec", "-i", "pis-backend", "python", "-",
             receiver_url, token],
            input=script, capture_output=True, text=True, timeout=60,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return f"ERR {exc}", f"ERR {exc}"
    unauth = auth = f"ERR no output (rc={proc.returncode})"
    for line in (proc.stdout or "").splitlines():
        if line.startswith("UNAUTH "):
            value = line.split(" ", 1)[1]
            unauth = int(value) if value.isdigit() else value
        elif line.startswith("AUTH "):
            value = line.split(" ", 1)[1]
            auth = int(value) if value.isdigit() else value
    if proc.returncode != 0 and unauth.startswith("ERR no output"):
        unauth = auth = "ERR " + (proc.stderr or "").strip()[:200]
    return unauth, auth


def wire_erpnext(root: Path, env: dict[str, str], bench, log: Logger,
                 args, *, dry_run: bool, stamp: str) -> dict[str, str]:
    """Install/refresh pis_bridge, configure the site, point PIS at it.

    Returns the updated env dict (root .env is NOT written here; the caller
    re-syncs env files afterwards).
    """
    site: str = args.erpnext_site
    env = dict(env)

    # --- 1. bench sanity -------------------------------------------------
    proc = bench.bench("--version", timeout=60)
    if proc.returncode != 0:
        raise InstallerError(
            f"bench not usable on {getattr(bench, 'container', bench.path)}: "
            + (proc.stderr or proc.stdout).strip()[:300]
        )
    log.ok(f"bench reachable ({(proc.stdout or '').strip()})")

    proc = bench.bench("--site", site, "list-apps", timeout=120)
    if proc.returncode != 0:
        raise InstallerError(
            f"site '{site}' not found or not readable on this bench: "
            + (proc.stderr or proc.stdout).strip()[:300]
        )
    installed = {ln.split()[0] for ln in (proc.stdout or "").splitlines()
                 if ln.split()}
    log.ok(f"site '{site}' reachable")

    # --- 2. pis_bridge app presence / install -----------------------------
    app_rel = "apps/pis_bridge/pis_bridge/api.py"
    if bench.exists(app_rel):
        log.ok("pis_bridge app present on bench")
    else:
        src = root / PIS_BRIDGE_SOURCE
        if not (src / "pis_bridge" / "api.py").is_file():
            raise InstallerError(
                f"pis_bridge source not found at {src}. The nested mes/ "
                "repository must be checked out next to this repo."
            )
        if dry_run:
            log.log(f"would copy {src} -> bench apps/pis_bridge, "
                    "pip install -e, update sites/apps.txt")
        else:
            log.log("installing pis_bridge (copy + pip install -e) ...")
            bench.copy_app_from_host(src)
            bench.pip_install_editable("apps/pis_bridge")
            apps_rel = "sites/apps.txt"
            try:
                current = bench.read_file(apps_rel)
            except InstallerError:
                current = ""
            new_text, changed = ensure_apps_txt(current)
            if changed:
                bench.write_file(apps_rel, new_text)
                log.ok(f"added pis_bridge to {apps_rel}")
            log.ok("pis_bridge installed on bench")

    if "pis_bridge" not in installed and not dry_run:
        log.log(f"install-app pis_bridge on site '{site}' ...")
        proc = bench.bench("--site", site, "install-app", "pis_bridge",
                           timeout=900)
        if proc.returncode != 0:
            raise InstallerError(
                "install-app failed: " + (proc.stderr or proc.stdout).strip()[-400:]
            )
        log.ok("pis_bridge app installed on site")
    elif "pis_bridge" not in installed:
        log.log(f"would run: bench --site {site} install-app pis_bridge")

    # --- 3. networking: how does each side reach the other? ---------------
    pis_port = int(env.get("PIS_API_PORT") or DEFAULTS["PIS_API_PORT"])
    if bench.kind == "container":
        on_net = _container_on_network(bench.container, PIS_MESES_NET)
        if not on_net and not dry_run:
            log.log(f"connecting {bench.container} to {PIS_MESES_NET} ...")
            proc = run(["docker", "network", "connect", PIS_MESES_NET,
                        bench.container], timeout=60)
            if proc.returncode == 0:
                on_net = True
            else:
                log.warn("could not join " + PIS_MESES_NET + ": "
                         + (proc.stderr or "").strip()[:200]
                         + "; falling back to host.docker.internal")
        if on_net:
            bench_to_pis = "http://pis-backend:8000"
            pis_to_bench_host = bench.container
        else:
            bench_to_pis = f"http://host.docker.internal:{pis_port}"
            pis_to_bench_host = "host.docker.internal"
        receiver_url = webhook_url_for("container", pis_to_bench_host, 8000)
    else:
        bench_to_pis = f"http://localhost:{pis_port}"
        # PIS container -> host process: needs host.docker.internal mapping
        receiver_url = webhook_url_for("host", "host.docker.internal", 8000)
    log.ok(f"PIS -> receiver: {receiver_url}")
    log.ok(f"bench -> PIS:    {bench_to_pis}")

    # --- 4. webhook credential: validate existing, else generate ----------
    token = env.get("ERPNEXT_WEBHOOK_TOKEN") or ""
    if token and not dry_run:
        unauth, auth = probe_webhook_receiver(receiver_url, token, log)
        verdict = classify_webhook_probe(unauth, auth)
        if verdict == "ok":
            log.ok("existing ERPNEXT_WEBHOOK_TOKEN accepted by the receiver")
        elif verdict == "bad-token":
            log.warn("existing ERPNEXT_WEBHOOK_TOKEN rejected (401); "
                     "generating a fresh API credential pair")
            token = ""
        else:
            log.warn(f"receiver probe verdict '{verdict}' "
                     f"(unauth={unauth}, auth={auth}); keeping the existing "
                     "token and continuing - fix routing if verification "
                     "below fails")
    if not token:
        if dry_run:
            log.log(f"would generate API keys via generate_keys(user="
                    f"{args.erpnext_user}) and set ERPNEXT_WEBHOOK_TOKEN")
            token = "<generated>"
        else:
            log.log(f"generating API credential for user "
                    f"'{args.erpnext_user}' ...")
            proc = bench.bench(
                "--site", site, "execute",
                "frappe.core.doctype.user.user.generate_keys",
                "--kwargs", json.dumps({"user": args.erpnext_user}),
                timeout=120,
            )
            if proc.returncode != 0:
                raise InstallerError(
                    "generate_keys failed: "
                    + (proc.stderr or proc.stdout).strip()[-400:]
                )
            keys = parse_generate_keys_output(proc.stdout)
            token = f"{keys['api_key']}:{keys['api_secret']}"
            log.ok("new API credential generated (note: this ROTATES the "
                   "user's api_secret)")

    # --- 5. site config ----------------------------------------------------
    conf_rel = f"sites/{site}/site_config.json"
    updates = {
        "pis_api_base_url": bench_to_pis,
        "pis_api_token": env.get("PIS_API_TOKEN") or "",
        "pis_api_timeout": "10",
    }
    if args.erpnext_flow_model:
        updates["pis_flow_model"] = args.erpnext_flow_model
    if dry_run:
        log.log(f"would update {conf_rel}: "
                + ", ".join(sorted(updates)))
    else:
        try:
            existing = json.loads(bench.read_file(conf_rel))
        except (InstallerError, json.JSONDecodeError) as exc:
            raise InstallerError(f"cannot read {conf_rel}: {exc}") from exc
        new_conf, changed = merge_site_config(existing, updates)
        if changed:
            bench.write_file(conf_rel,
                             json.dumps(new_conf, indent=1) + "\n",
                             backup=True, stamp=stamp)
            log.ok(f"{conf_rel} updated: {', '.join(sorted(changed))} "
                   "(backup kept)")
        else:
            log.ok(f"{conf_rel} already up to date")
        bench.bench("--site", site, "clear-cache", timeout=120)

        flow_model = new_conf.get("pis_flow_model")
        if not flow_model:
            log.warn("no pis_flow_model configured: the production-analyst "
                     "Flow Agent will NOT be registered. Set one "
                     "(--erpnext-flow-model or site config) and re-run "
                     f"`bench --site {site} migrate` to register it.")

        if args.restart_bench:
            bench.restart()
            _wait_container_ready(bench, log)
        elif changed:
            log.warn("Frappe caches site config per worker process; if the "
                     "Flow tools do not pick up the new values, restart the "
                     "bench (re-run with --restart-bench, or restart its "
                     "container/serve process).")

    # --- 6. migrate (registers Flow tools/skill/agent) ---------------------
    if dry_run:
        log.log(f"would run: bench --site {site} migrate")
    else:
        log.log(f"running bench --site {site} migrate ...")
        proc = bench.bench("--site", site, "migrate", timeout=1800)
        if proc.returncode != 0:
            raise InstallerError(
                "migrate failed: " + (proc.stderr or proc.stdout).strip()[-400:]
            )
        log.ok("migrate complete")

    # --- 7. point PIS at the receiver --------------------------------------
    env["ERPNEXT_WEBHOOK_URL"] = receiver_url
    env["ERPNEXT_WEBHOOK_TOKEN"] = token
    log.ok("root .env will get ERPNEXT_WEBHOOK_URL / ERPNEXT_WEBHOOK_TOKEN")
    return env


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _make_bench(root: Path, args, log: Logger):
    """Build the bench backend from CLI flags (container / path / autodetect)."""
    if args.erpnext_bench_container and args.erpnext_bench_path:
        raise InstallerError(
            "choose either --erpnext-bench-container or --erpnext-bench-path, "
            "not both"
        )
    if args.erpnext_bench_container:
        if _container_state(args.erpnext_bench_container) != "running":
            raise InstallerError(
                f"container '{args.erpnext_bench_container}' is not running"
            )
        return ContainerBench(args.erpnext_bench_container, log)
    if args.erpnext_bench_path:
        path = Path(args.erpnext_bench_path).expanduser().resolve()
        if not path.is_dir() or not (path / "sites").is_dir():
            raise InstallerError(
                f"'{path}' does not look like a frappe-bench directory "
                "(no sites/ subdir)"
            )
        return HostBench(path, log)
    detected = autodetect_bench_container(log)
    if detected:
        return ContainerBench(detected, log)
    raise InstallerError(
        "--with-erpnext needs a bench: pass --erpnext-bench-container or "
        "--erpnext-bench-path (no bench container was auto-detected on "
        + PIS_MESES_NET + ")"
    )


def _verify_webhook_route(env: dict[str, str], log: Logger) -> None:
    """Final check: the receiver route answers from inside pis-backend."""
    url = env.get("ERPNEXT_WEBHOOK_URL") or ""
    token = env.get("ERPNEXT_WEBHOOK_TOKEN") or ""
    if not url:
        log.warn("ERPNEXT_WEBHOOK_URL is empty; skipping receiver probe")
        return
    unauth, auth = probe_webhook_receiver(url, token, log)
    verdict = classify_webhook_probe(unauth, auth)
    if verdict == "ok":
        log.ok(f"webhook receiver verified: {url} "
               "(unauthenticated request rejected, credential accepted)")
    else:
        raise InstallerError(
            f"webhook receiver probe failed ({verdict}; unauth={unauth}, "
            f"auth={auth}) for {url}. Check that pis_bridge is installed on "
            "the bench site, the bench is reachable from pis-backend, and "
            "the ERPNEXT_WEBHOOK_TOKEN matches the site's API credential."
        )


def wire_remote_erpnext(args, env: dict[str, str], log: Logger,
                        *, dry_run: bool) -> dict[str, str]:
    """Point the local PIS stack at an ERPNext site on another device.

    There is no local bench to configure here: this only sets the webhook
    target (ERPNEXT_WEBHOOK_URL / ERPNEXT_WEBHOOK_TOKEN) in the env dict -
    the caller persists it via sync_env_files. Returns the updated env.
    """
    env = dict(env)
    receiver = remote_receiver_url(args.remote_erpnext_url)
    token = (args.remote_erpnext_token
             or env.get("ERPNEXT_WEBHOOK_TOKEN") or "").strip()

    env["ERPNEXT_WEBHOOK_URL"] = receiver
    if token:
        env["ERPNEXT_WEBHOOK_TOKEN"] = token

    if dry_run:
        log.log(f"would set ERPNEXT_WEBHOOK_URL={receiver} in the root .env")
        if token:
            log.log("ERPNEXT_WEBHOOK_TOKEN: keeping the supplied/existing "
                    "credential")
        else:
            log.log("ERPNEXT_WEBHOOK_TOKEN would stay empty: pass "
                    "--remote-erpnext-token <api_key>:<api_secret> (or fill "
                    "it into the root .env after generating keys on the "
                    "ERPNext site) and re-run")
        log.log("would print the ERPNext-device wiring commands at the end")
        return env

    log.ok(f"PIS -> remote receiver: {receiver}")
    if token:
        log.ok("ERPNEXT_WEBHOOK_TOKEN set (supplied or already in .env)")
    else:
        log.warn(
            "no webhook credential for the remote site yet. Generate API "
            "keys there (commands printed at the end), put the pair into "
            "the root .env as ERPNEXT_WEBHOOK_TOKEN=<api_key>:<api_secret>, "
            "and re-run the installer."
        )
    return env


def _probe_remote_receiver(env: dict[str, str], log: Logger) -> None:
    """Best-effort probe of the remote receiver; never fails the install."""
    url = env.get("ERPNEXT_WEBHOOK_URL") or ""
    token = env.get("ERPNEXT_WEBHOOK_TOKEN") or ""
    if not url:
        return
    if not token:
        log.warn("remote receiver probe skipped: ERPNEXT_WEBHOOK_TOKEN is "
                 "empty (set it once keys are generated on the ERPNext site)")
        return
    try:
        unauth, auth = probe_webhook_receiver(url, token, log)
    except InstallerError as exc:
        log.warn(f"could not probe the remote receiver: {exc}")
        return
    verdict = classify_webhook_probe(unauth, auth)
    if verdict == "ok":
        log.ok(f"remote receiver verified: {url} "
               "(unauthenticated request rejected, credential accepted)")
    elif verdict == "bad-token":
        log.warn("remote receiver rejected the token (401/403). Regenerate "
                 "API keys on the ERPNext site (command printed at the end), "
                 "set ERPNEXT_WEBHOOK_TOKEN in the root .env to "
                 "<api_key>:<api_secret>, and re-run the installer.")
    elif verdict == "no-route":
        log.warn(f"receiver route not found (404) at {url}: pis_bridge is "
                 "probably not installed on that site yet (see the "
                 "ERPNext-device commands at the end)")
    else:
        log.warn(f"remote receiver not verified ({verdict}; "
                 f"unauth={unauth}, auth={auth}). The ERPNext device may be "
                 "off, firewalled, or not wired yet - see the commands at "
                 "the end.")


def remote_wiring_commands(env: dict[str, str], args) -> str:
    """The exact commands to run on the remote ERPNext device (printed)."""
    lan_ip = (getattr(args, "remote_lan_ip", None) or "").strip() \
        or detect_lan_ip() or "<this-machine-LAN-IP>"
    pis_port = env.get("PIS_API_PORT") or DEFAULTS["PIS_API_PORT"]
    return f"""
  ERPNext-device wiring - run these on the ERPNext machine (PowerShell):
    # 0. variables: adjust container/site names to your bench
    $bench = "comp_demo-bench-1"; $site = "frontend"; $benchdir = "/home/frappe/frappe-bench"

    # 1. copy pis_bridge into the bench container (from the MES-x-ERPNext repo)
    docker exec $bench mkdir -p $benchdir/apps/pis_bridge
    docker cp .\\repos\\pis_bridge\\. "${{bench}}:$benchdir/apps/pis_bridge"
    docker exec -u root $bench chown -R frappe:frappe $benchdir/apps/pis_bridge
    docker exec -w $benchdir $bench env/bin/pip install -e apps/pis_bridge

    # 2. install the app on the site (registers hooks, runs migrate;
    #    skip when `bench --site $site list-apps` already shows pis_bridge)
    docker exec -w $benchdir $bench bench --site $site install-app pis_bridge

    # 3. point the site at this PIS machine
    #    (<PIS_API_TOKEN> = the PIS_API_TOKEN value in the .env on THIS machine)
    docker exec -w $benchdir $bench bench --site $site set-config pis_api_base_url "http://{lan_ip}:{pis_port}"
    docker exec -w $benchdir $bench bench --site $site set-config pis_api_token "<PIS_API_TOKEN>"
    docker exec -w $benchdir $bench bench --site $site clear-cache
    docker restart $bench

    # 4. webhook credential for PIS -> ERPNext (ROTATES that user's secret)
    docker exec -w $benchdir $bench bench --site $site execute frappe.core.doctype.user.user.generate_keys --kwargs '{{"user": "Administrator"}}'
    #    then on THIS machine: set ERPNEXT_WEBHOOK_TOKEN=<api_key>:<api_secret>
    #    in the root .env and re-run the installer to verify the route.

  (On the ERPNext machine, `mes/setup-all.ps1 -PisUrl http://{lan_ip}:{pis_port} -PisToken <PIS_API_TOKEN>`
   does steps 1-3 for you; only step 4 stays manual.)
"""


def _container_on_network(container: str, network: str) -> bool:
    try:
        proc = run(["docker", "network", "inspect", network,
                    "--format", "{{range .Containers}}{{.Name}}\n{{end}}"],
                   timeout=30)
    except (subprocess.SubprocessError, OSError):
        return False
    if proc.returncode != 0:
        return False
    return container in [n.strip() for n in (proc.stdout or "").splitlines()]


def _wait_container_ready(bench, log: Logger, timeout_s: int = 180) -> None:
    """After a bench restart, wait until the site answers /api/method/ping
    (probed from inside the container, so host port mappings don't matter)."""
    script = (
        "import urllib.request\n"
        "urllib.request.urlopen('http://localhost:8000/api/method/ping', timeout=5)\n"
        "print('ok')\n"
    )
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        state = _container_state(bench.container)
        if state != "running":
            time.sleep(2)
            continue
        try:
            proc = subprocess.run(
                ["docker", "exec", "-i", bench.container, "python3", "-"],
                input=script, capture_output=True, text=True, timeout=30,
            )
            if proc.returncode == 0:
                log.ok("bench is answering again")
                return
        except (subprocess.SubprocessError, OSError):
            pass
        time.sleep(2)
    raise InstallerError("bench did not become ready after restart")


# ---------------------------------------------------------------------------
# MES OEE relay + erpsim preflight (phase 3, opt-in)
# ---------------------------------------------------------------------------

OEE_REPORTER_REL = Path("mes") / "tools" / "pis_oee_reporter.py"
ERPSIM_REL = Path("mes") / "sim" / "erpsim.py"
ERPSIM_COMPOSE_REL = Path("mes") / "sim" / "docker-compose.yml"


def oee_env_updates(args, env: dict[str, str]) -> dict[str, str]:
    """Root-.env changes requested by --with-mes-oee (existing kept otherwise).

    The --mes-base-url flag wins over an existing MES_BASE_URL; empty values
    are never written. Returns only the keys that should be (re)set.
    """
    updates: dict[str, str] = {}
    mes_base = (getattr(args, "mes_base_url", "") or "").strip()
    if mes_base:
        updates["MES_BASE_URL"] = mes_base.rstrip("/")
    shift = (getattr(args, "mes_shift_id", "") or "").strip()
    if shift:
        updates["PIS_SHIFT_ID"] = shift
    return updates


def summarize_oee_dry_run(stdout: str) -> str:
    """One-line summary of a reporter --dry-run output (pure, for logs).

    The reporter prints either a JSON array of OEE_REPORTED events or a
    'no calculable workstation OEE ...' notice. Anything else is truncated.
    """
    text = (stdout or "").strip()
    if not text:
        return "empty output"
    try:
        events = json.loads(text)
    except json.JSONDecodeError:
        first = text.splitlines()[0].strip()
        return first[:160]
    if isinstance(events, list):
        stations = sorted({str(e.get("resource_id") or "?") for e in events
                           if isinstance(e, dict)})
        shown = ", ".join(stations[:5])
        if len(stations) > 5:
            shown += ", ..."
        return f"{len(events)} event(s); workstations: {shown or 'none'}"
    return text[:160]


def verify_mes_oee(root: Path, env: dict[str, str], log: Logger) -> None:
    """Read-only live check of the MES OEE relay configuration.

    Runs the reporter with --dry-run (pulls from the MES site, prints the
    events it would push, writes nothing anywhere). Failures are warnings,
    never fatal: the core stack is already verified by this point.
    """
    reporter = root / OEE_REPORTER_REL
    if not reporter.is_file():
        log.warn(f"{OEE_REPORTER_REL} not found (is the nested mes/ repo "
                 "checked out?); skipping the OEE relay check")
        return
    mes_base = (env.get("MES_BASE_URL") or "").strip()
    if not mes_base:
        log.warn("MES_BASE_URL is not set; cannot check the OEE relay. "
                 "Pass --mes-base-url URL or set MES_BASE_URL in the root "
                 ".env and re-run with --with-mes-oee")
        return

    pis_port = env.get("PIS_API_PORT") or DEFAULTS["PIS_API_PORT"]
    child_env = dict(os.environ)
    child_env.update({
        "MES_BASE_URL": mes_base,
        "PIS_BASE_URL": f"http://localhost:{pis_port}",
    })
    for key in ("PIS_API_TOKEN", "PIS_SHIFT_ID", "MES_API_KEY",
                "MES_API_SECRET", "PIS_TIMEOUT"):
        value = (env.get(key) or "").strip()
        if value:
            child_env[key] = value

    # Fall back to the ERPNext webhook credential pair for MES reads when no
    # dedicated relay credential is configured (same site, same integration
    # user - logged so it is never a silent credential reuse).
    if not (child_env.get("MES_API_KEY") and child_env.get("MES_API_SECRET")):
        wkey, _, wsecret = (env.get("ERPNEXT_WEBHOOK_TOKEN") or "").partition(":")
        if wkey and wsecret:
            child_env["MES_API_KEY"] = wkey
            child_env["MES_API_SECRET"] = wsecret
            log.log("no MES_API_KEY/MES_API_SECRET set; reusing the ERPNext "
                    "webhook credential pair for MES reads")

    log.log(f"OEE relay dry-run: pulling OEE from {mes_base} (read-only) ...")
    try:
        proc = subprocess.run(
            [sys.executable, str(reporter), "--days", "1", "--dry-run"],
            capture_output=True, text=True, timeout=120, env=child_env,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        log.warn(f"OEE relay check could not run: {exc}")
        return
    if proc.returncode == 0:
        log.ok("OEE relay check passed: " + summarize_oee_dry_run(proc.stdout))
    else:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        log.warn("OEE relay dry-run failed (non-fatal): "
                 + (detail[-1][:200] if detail else f"rc={proc.returncode}")
                 + ". Check MES_BASE_URL, site API access (MES_API_KEY/"
                   "MES_API_SECRET in the root .env if reads need auth) and "
                   "that mes_oee has data for the last day.")


APS_SYNC_REL = Path("aps") / "tools" / "erpnext_aps_sync.py"


def aps_sync_child_env(env: dict[str, str],
                       base: dict[str, str] | None = None) -> dict[str, str] | None:
    """Child env for a read-only APS-sync dry-run, or None without MES_BASE_URL.

    APS_BASE_URL points at the host APS proxy port (APS_HTTP_PORT). Credentials
    follow the OEE-relay rule: MES_API_KEY/MES_API_SECRET when set, otherwise
    the ERPNext webhook pair ("key:secret") for the same integration user.
    """
    mes_base = (env.get("MES_BASE_URL") or "").strip()
    if not mes_base:
        return None
    aps_port = env.get("APS_HTTP_PORT") or DEFAULTS["APS_HTTP_PORT"]
    child_env = dict(os.environ if base is None else base)
    child_env.update({
        "MES_BASE_URL": mes_base,
        "APS_BASE_URL": f"http://localhost:{aps_port}",
    })
    for key in ("MES_API_KEY", "MES_API_SECRET", "MES_TZ", "SYNC_TIMEOUT"):
        value = (env.get(key) or "").strip()
        if value:
            child_env[key] = value
    if not (child_env.get("MES_API_KEY") and child_env.get("MES_API_SECRET")):
        wkey, _, wsecret = (env.get("ERPNEXT_WEBHOOK_TOKEN") or "").partition(":")
        if wkey and wsecret:
            child_env["MES_API_KEY"] = wkey
            child_env["MES_API_SECRET"] = wsecret
    return child_env


def summarize_aps_sync_dry_run(stdout: str) -> str:
    """One-line summary of the sync tool's --dry-run output (pure, for logs).

    Diff lines look like 'work_orders: 19 new | 0 changed | 0 unchanged'.
    """
    parts: list[str] = []
    for line in (stdout or "").splitlines():
        label, sep, rest = line.strip().partition(": ")
        counts = [part.split() for part in rest.split(" | ")]
        if (sep and len(counts) == 3 and len(counts[0]) == 2
                and len(counts[1]) == 2 and counts[0][1] == "new"
                and counts[1][1] == "changed"):
            parts.append(f"{label} {counts[0][0]} new/{counts[1][0]} changed")
    if parts:
        return "; ".join(parts)
    first = next((ln.strip() for ln in (stdout or "").splitlines() if ln.strip()), "")
    return first[:160] if first else "empty output"


def verify_aps_sync(root: Path, env: dict[str, str], log: Logger) -> None:
    """Read-only live check of the ERPNext -> APS sync tool configuration.

    Runs aps/tools/erpnext_aps_sync.py with --dry-run over the full dataset
    (--since 1970-01-01T00:00:00Z bypasses the incremental cursor) so the
    report shows the true diff. Writes nothing and never advances the cursor.
    Failures are warnings, never fatal.
    """
    tool = root / APS_SYNC_REL
    if not tool.is_file():
        log.warn(f"{APS_SYNC_REL} not found; skipping the APS sync check")
        return
    child_env = aps_sync_child_env(env)
    if child_env is None:
        log.warn("MES_BASE_URL is not set; cannot check the APS sync tool. "
                 "Pass --mes-base-url URL or set MES_BASE_URL in the root "
                 ".env and re-run with --with-aps-sync")
        return
    if not ((env.get("MES_API_KEY") or "").strip()
            and (env.get("MES_API_SECRET") or "").strip()):
        wkey, _, wsecret = (env.get("ERPNEXT_WEBHOOK_TOKEN") or "").partition(":")
        if wkey and wsecret:
            log.log("no MES_API_KEY/MES_API_SECRET set; reusing the ERPNext "
                    "webhook credential pair for MES reads")
    log.log(f"APS sync dry-run: diffing ERPNext {child_env['MES_BASE_URL']} "
            f"against APS at {child_env['APS_BASE_URL']} (read-only) ...")
    try:
        proc = subprocess.run(
            [sys.executable, str(tool), "--dry-run",
             "--since", "1970-01-01T00:00:00Z"],
            capture_output=True, text=True, timeout=180,
            env=child_env, cwd=str(root),
        )
    except (subprocess.SubprocessError, OSError) as exc:
        log.warn(f"APS sync check could not run: {exc}")
        return
    if proc.returncode == 0:
        log.ok("APS sync dry-run passed: "
               + summarize_aps_sync_dry_run(proc.stdout))
    else:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        log.warn("APS sync dry-run failed (non-fatal): "
                 + (detail[-1][:200] if detail else f"rc={proc.returncode}")
                 + ". Check MES_BASE_URL, site API access (MES_API_KEY/"
                   "MES_API_SECRET) and the APS proxy (APS_HTTP_PORT).")


def erpsim_status(root: Path, erpsim_home: str) -> list[tuple[str, bool, str]]:
    """(label, ok, detail) readiness rows for the erpsim simulator (pure).

    erpsim is deferred by the 2026-12-28 scope decision; this only reports
    what a future run would need. Never mutates anything.
    """
    rows: list[tuple[str, bool, str]] = []
    for label, rel in (("simulator script", ERPSIM_REL),
                       ("simulator compose", ERPSIM_COMPOSE_REL)):
        path = root / rel
        rows.append((label, path.is_file(), str(rel)))
    if erpsim_home:
        home = Path(erpsim_home).expanduser()
        exists = home.is_dir()
        rows.append(("ERPSIM_HOME", exists,
                     f"{erpsim_home} (owner bundle/seed; outside git)"))
    else:
        rows.append(("ERPSIM_HOME", False,
                     "not set (owner bundle/seed location, outside git)"))
    return rows


def erpsim_preflight(root: Path, log: Logger) -> None:
    """Report erpsim readiness; explicitly start nothing (deferred feature)."""
    log.log("erpsim preflight (report-only; erpsim is deferred by the "
            "2026-12-28 scope decision, nothing will be started)")
    for label, ok, detail in erpsim_status(root, os.environ.get("ERPSIM_HOME", "")):
        (log.ok if ok else log.warn)(f"erpsim {label}: {detail}")
    log.log("To run the simulator once it is provisioned, follow "
            "mes/sim/README.md (it needs the owner's ERPNext image/seed "
            "bundle; see ERPSIM_HOME).")


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------


def build_env(root: Path, log: Logger, *, dry_run: bool) -> dict[str, str]:
    """Merge defaults <- pis/.env <- aps/.env <- root .env, generate missing
    secrets, then verify/align credentials against any existing database."""
    pis_env = read_env_file(root / "pis" / ".env")
    aps_env = read_env_file(root / "aps" / ".env")
    root_env = read_env_file(root / ".env")

    # Priority: defaults < pis/.env < aps/.env < root .env.
    merged: dict[str, str] = dict(DEFAULTS)
    for source in (pis_env, aps_env, root_env):
        merged.update(source)

    merged = resolve_credentials(root, merged, log, dry_run=dry_run)
    # Generate missing secrets only after credentials are resolved, so a
    # fresh install keeps its generated password.
    merged = generate_secrets(merged, log)
    return merged


def sync_env_files(root: Path, env: dict[str, str], log: Logger,
                   *, dry_run: bool) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    targets = [
        (root / ".env", "# Root environment - single source of truth for the\n"
                              "# PIS + APS stack (scripts/install.py)."),
        (root / "pis" / ".env", MANAGED_HEADER),
        (root / "aps" / ".env", MANAGED_HEADER),
    ]
    for path, header in targets:
        if dry_run:
            exists = "exists" if path.is_file() else "would create"
            log.log(f"would write {path.relative_to(root)} ({exists})")
            continue
        changed = write_env_file(path, env, header, stamp=stamp)
        rel = path.relative_to(root)
        if changed:
            log.ok(f"wrote {rel}" + (" (backup kept)" if path.with_name(
                f"{path.name}.bak.{stamp}").exists() else ""))
        else:
            log.ok(f"{rel} up to date")


def print_summary(root: Path, env: dict[str, str], log: Logger,
                  *, remote_args=None) -> None:
    pis_port = env.get("PIS_API_PORT") or DEFAULTS["PIS_API_PORT"]
    aps_port = env.get("APS_HTTP_PORT") or DEFAULTS["APS_HTTP_PORT"]
    mes_lines = ""
    mes_base = (env.get("MES_BASE_URL") or "").strip()
    if mes_base:
        mes_lines = f"""
  MES OEE relay  MES_BASE_URL={mes_base}
                 relay script: {OEE_REPORTER_REL}
                 schedule it yourself (cron/Task Scheduler) - see README
                 'MES OEE relay' for the exact command.
"""
    aps_sync_line = ""
    if (root / APS_SYNC_REL).is_file():
        aps_sync_line = f"""
  ERPNext -> APS sync  {APS_SYNC_REL}
                 dry-run: python3 {APS_SYNC_REL} --dry-run
                 apply:   python3 {APS_SYNC_REL} --apply (manual/cron - see README)
"""
    remote_block = ""
    if remote_args is not None and getattr(remote_args,
                                           "remote_erpnext_url", None):
        remote_block = remote_wiring_commands(env, remote_args)
    log.log("")
    log.ok("install complete")
    print(f"""
  PIS API        http://localhost:{pis_port}  (docs: /docs)
  APS UI         http://localhost:{aps_port}
  PostgreSQL     localhost:{env.get('POSTGRES_PORT', DEFAULTS['POSTGRES_PORT'])} (db {env.get('POSTGRES_DB')})
{mes_lines}{aps_sync_line}
  PIS API token  stored in {root / '.env'} (PIS_API_TOKEN)
  Installer log  {log.log_path}
{remote_block}
  Useful commands:
    ./install.sh --verify-only          re-run health checks
    docker compose -p pis ps            container status
    docker compose -p pis logs -f       follow logs
""")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true",
                        help="preflight checks only; change nothing")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the planned actions; change nothing")
    parser.add_argument("--verify-only", action="store_true",
                        help="verify a running stack; do not start anything")
    parser.add_argument("--build", action="store_true",
                        help="force a docker image rebuild before start")
    parser.add_argument("--with-erpnext", action="store_true",
                        help="also wire an ERPNext bench: install/refresh "
                             "pis_bridge, configure the site, set webhook "
                             "credentials and verify the receiver route")
    parser.add_argument("--with-aps-sync", action="store_true",
                        help="run a read-only dry-run of the ERPNext -> APS "
                             "sync tool (aps/tools/erpnext_aps_sync.py); "
                             "uses MES_BASE_URL and APS_HTTP_PORT from the "
                             "root .env")
    parser.add_argument("--erpnext-bench-container", metavar="NAME",
                        help="frappe-bench docker container "
                             "(e.g. comp_demo-bench-1). Omit to auto-detect "
                             "when exactly one bench container is on "
                             "pis_mes_net.")
    parser.add_argument("--erpnext-bench-path", metavar="PATH",
                        help="frappe-bench directory on this host "
                             "(mutually exclusive with --erpnext-bench-container)")
    parser.add_argument("--erpnext-site", metavar="SITE",
                        help="ERPNext site to wire (required with --with-erpnext)")
    parser.add_argument("--erpnext-user", default="Administrator",
                        help="user whose API key/secret authenticates the "
                             "webhook (default: Administrator). Generating "
                             "keys ROTATES that user's api_secret.")
    parser.add_argument("--erpnext-flow-model", metavar="MODEL",
                        help="set pis_flow_model in site config so the "
                         "production-analyst Flow Agent gets registered")
    parser.add_argument("--restart-bench", action="store_true",
                        help="restart the bench container after site-config "
                             "changes (container mode only) so running "
                             "workers pick them up immediately")
    parser.add_argument("--remote-erpnext-url", metavar="URL",
                        help="ERPNext base URL when ERPNext runs on ANOTHER "
                             "device (e.g. http://192.168.1.50:8000): point "
                             "PIS at that site's pis_bridge receiver and "
                             "print the wiring commands for the remote "
                             "device (mutually exclusive with "
                             "--with-erpnext)")
    parser.add_argument("--remote-erpnext-token", metavar="TOKEN",
                        help="webhook credential for the remote site "
                             "(<api_key>:<api_secret>), persisted as "
                             "ERPNEXT_WEBHOOK_TOKEN; omit to keep the "
                             "existing .env value")
    parser.add_argument("--remote-lan-ip", metavar="IP",
                        help="override the auto-detected LAN IP used in the "
                             "printed ERPNext-device wiring commands")
    parser.add_argument("--with-mes-oee", action="store_true",
                        help="validate the MES OEE relay configuration and "
                             "run a read-only dry-run pull against the MES "
                             "site (mes/tools/pis_oee_reporter.py)")
    parser.add_argument("--mes-base-url", metavar="URL",
                        help="MES/ERPNext base URL for the OEE relay "
                             "(e.g. http://localhost:8000); persisted as "
                             "MES_BASE_URL in the root .env")
    parser.add_argument("--mes-shift-id", metavar="ID",
                        help="canonical shift_id stamped on OEE events "
                             "(persisted as PIS_SHIFT_ID in the root .env)")
    parser.add_argument("--with-erpsim", action="store_true",
                        help="report erpsim simulator readiness "
                             "(preflight only, changes nothing; erpsim "
                             "itself is deferred)")
    parser.add_argument("--non-interactive", "--yes", dest="non_interactive",
                        action="store_true",
                        help="accepted for compatibility; the installer never "
                             "blocks on prompts")
    parser.add_argument("--root", type=Path, default=REPO_ROOT,
                        help=argparse.SUPPRESS)  # testing hook
    args = parser.parse_args(argv)

    root: Path = args.root.resolve()
    log = Logger(root / "install.log")
    dry_run = args.dry_run

    try:
        if args.with_erpnext and not args.erpnext_site:
            raise InstallerError("--with-erpnext requires --erpnext-site SITE")
        if args.remote_erpnext_url and args.with_erpnext:
            raise InstallerError("--remote-erpnext-url and --with-erpnext "
                                 "are mutually exclusive: wire a local bench "
                                 "OR a remote ERPNext device, not both")
        if args.remote_erpnext_token and not args.remote_erpnext_url:
            raise InstallerError("--remote-erpnext-token requires "
                                 "--remote-erpnext-url")
        if args.remote_lan_ip and not args.remote_erpnext_url:
            raise InstallerError("--remote-lan-ip requires "
                                 "--remote-erpnext-url")
        if args.remote_erpnext_url:
            remote_receiver_url(args.remote_erpnext_url)  # validate early
        if args.verify_only and args.with_erpnext:
            log.warn("--with-erpnext is ignored together with --verify-only")
        check_layout(root, log)
        check_docker(log)
        check_compose_version(log)

        # Resolve environment first so port checks use configured ports.
        env = build_env(root, log, dry_run=dry_run)
        log.secrets = [s for s in (env.get(k, "") for k in SECRET_KEYS) if s] \
            + log.secrets

        if args.with_mes_oee:
            updates = oee_env_updates(args, env)
            for key, value in updates.items():
                if args.verify_only:
                    log.log(f"--verify-only: {key} would be set to {value} "
                            "(not persisted)")
                env[key] = value

        if args.check:
            check_ports(root, env, log)
            warn_legacy_volumes(log)
            log.ok("--check: preflight passed, nothing was changed")
            return 0

        check_ports(root, env, log)
        warn_legacy_volumes(log)

        if args.remote_erpnext_url:
            env = wire_remote_erpnext(args, env, log,
                                      dry_run=dry_run or args.verify_only)
            # keep the new webhook token covered by console redaction
            log.secrets = [s for s in (env.get("ERPNEXT_WEBHOOK_TOKEN"),)
                           if s] + log.secrets

        if args.verify_only:
            verify_stack(root, env, log)
            if args.remote_erpnext_url:
                _probe_remote_receiver(env, log)
                print(remote_wiring_commands(env, args))
            if args.with_mes_oee:
                verify_mes_oee(root, env, log)
            if args.with_erpsim:
                erpsim_preflight(root, log)
            if args.with_aps_sync:
                verify_aps_sync(root, env, log)
            return 0

        sync_env_files(root, env, log, dry_run=dry_run)
        stack_up(root, build=args.build, dry_run=dry_run, log=log)
        if dry_run:
            if args.with_erpnext:
                log.log("--with-erpnext would run after the stack is up "
                        "(bench install/config/migrate/webhook wiring)")
            if args.remote_erpnext_url:
                log.log("--remote-erpnext-url would persist "
                        "ERPNEXT_WEBHOOK_URL/TOKEN, start pis-backend with "
                        "them, and probe the receiver after verification")
            if args.with_mes_oee:
                log.log("--with-mes-oee would validate the OEE relay and run "
                        "a read-only dry-run pull after verification")
            if args.with_erpsim:
                log.log("--with-erpsim would print a readiness report "
                        "(preflight only)")
            if args.with_aps_sync:
                log.log("--with-aps-sync would run the ERPNext -> APS sync "
                        "tool in read-only --dry-run mode")
            log.ok("--dry-run: no changes were made")
            return 0

        if args.with_erpnext:
            env = wire_erpnext(root, env, _make_bench(root, args, log), log,
                               args, dry_run=False, stamp=_stamp())
            # persist the new webhook settings and recreate only pis-backend
            sync_env_files(root, env, log, dry_run=False)
            cmd = compose_command(root, "up", "-d", "pis-backend")
            log.log("running: " + " ".join(cmd))
            proc = run(cmd, timeout=900, capture=False)
            if proc.returncode != 0:
                raise InstallerError("failed to recreate pis-backend with "
                                     "the new webhook configuration")
            wait_for_stack(timeout_s=180, log=log)

        verify_stack(root, env, log)
        if args.with_erpnext:
            _verify_webhook_route(env, log)
        if args.remote_erpnext_url:
            _probe_remote_receiver(env, log)
        if args.with_mes_oee:
            verify_mes_oee(root, env, log)
        if args.with_erpsim:
            erpsim_preflight(root, log)
        if args.with_aps_sync:
            verify_aps_sync(root, env, log)
        print_summary(root, env, log, remote_args=args)
        return 0
    except InstallerError as exc:
        log.fail(str(exc))
        return 1
    except subprocess.TimeoutExpired as exc:
        log.fail(f"command timed out: {exc.cmd}")
        return 1
    except KeyboardInterrupt:
        log.fail("interrupted")
        return 130


if __name__ == "__main__":
    sys.exit(main())
