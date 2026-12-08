#!/usr/bin/env python3
"""Portable environment / `.env` configuration for the bridge components.

WHY THIS EXISTS
Every bridge script used to carry absolute paths from one particular PC
(`/home/<user>/DSH/muse-bridge`, `/home/<user>/dsh-web.log`, `127.0.0.1:3080`).
This module is the single place that resolves those values, so the same code
works on any machine with a standard layout while the original PC keeps its
exact behaviour with no configuration at all.

PRECEDENCE (highest first)
  1. a real environment variable
  2. a value in the `.env` file
  3. the built-in default

An empty value counts as "not set", so `DSH_PORT=` falls through to the next
source. Paths are expected to be absolute; relative values are kept verbatim.

`.env` DISCOVERY (first hit wins)
  1. `$DSH_ENV_FILE` (explicit override)
  2. `.env` next to the component's entry script (`bridge/` for gw.py)
  3. `.env` one directory higher (the repository root, when the component
     lives in a repo subdirectory)

Parser rules: `KEY=VALUE` lines, full-line `#` comments, blank lines, optional
surrounding single or double quotes, and expansion of a leading `~/` plus
`$HOME` / `${HOME}`. Nothing else is expanded and the file is never executed
or sourced. Python standard library only.
"""
import os
import re
import urllib.parse
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 3080
DEFAULT_SCHEME = "http"

#: Full-line comment / blank line are skipped; anything that is not a valid
#: shell-style key is ignored rather than turned into an error.
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _home_of(environ):
    home = environ.get("HOME")
    if home:
        return str(home)
    return os.path.expanduser("~")


def expand_home(value, home):
    """Expand a leading `~/` and `$HOME` / `${HOME}`. Nothing else."""
    if not isinstance(value, str) or not value:
        return value
    if value == "~":
        return str(home)
    if value.startswith("~/"):
        value = str(home) + value[1:]
    value = value.replace("${HOME}", str(home)).replace("$HOME", str(home))
    return value


def _unquote(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def parse_env_file(path, home=None):
    """Parse one `.env` file into a dict. Never executes anything.

    A missing or unreadable file parses as empty rather than raising, so an
    absent optional `.env` cannot break a CLI invocation.
    """
    home = home if home is not None else os.path.expanduser("~")
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    values = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not _ENV_KEY.match(key):
            continue
        values[key] = expand_home(_unquote(value), home)
    return values


def find_env_file(script_dir, environ=None, parent_levels=1):
    """Return `(path, source)` for the `.env` file to read, or `(None, None)`.

    `parent_levels` is how many parent directories above `script_dir` are
    also checked (1 = one higher, the repository root for `bridge/`).
    """
    environ = os.environ if environ is None else environ
    home = _home_of(environ)
    explicit = (environ.get("DSH_ENV_FILE") or "").strip()
    if explicit:
        return Path(expand_home(explicit, home)), "DSH_ENV_FILE"
    script_dir = Path(script_dir).resolve()
    labels = ["component", "parent", "grandparent"]
    candidates = [script_dir] + [script_dir.parents[i] for i in range(parent_levels)]
    for index, directory in enumerate(candidates):
        candidate = directory / ".env"
        if candidate.is_file():
            return candidate, labels[min(index, len(labels) - 1)]
    return None, None


def _netloc(host, port):
    """`host:port`, bracketing an IPv6 literal."""
    if ":" in host and not host.startswith("["):
        return "[" + host + "]:" + str(port)
    return host + ":" + str(port)


def _as_port(text):
    try:
        port = int(text)
    except (TypeError, ValueError):
        raise ValueError("DSH_PORT must be an integer, got " + repr(text))
    if not 0 < port < 65536:
        raise ValueError("DSH_PORT must be between 1 and 65535, got " + repr(text))
    return port


class Settings:
    """Resolved configuration for one bridge component."""

    def __init__(self):
        self.env_file = None
        self.env_file_source = None
        self.home = None
        self.bridge_home = None
        self.host = DEFAULT_HOST
        self.port = DEFAULT_PORT
        self.scheme = DEFAULT_SCHEME
        self.base_url = None
        self.netloc = None
        self.last_url_file = None
        self.token_logs = []
        self.approvals_dir = None
        self.questions_dir = None
        self.notifications_dir = None
        self.runs_dir = None
        self.registry_file = None
        self.claims_dir = None
        self.state_file = None
        self.coordination_file = None

    def describe(self):
        """JSON-friendly view. Contains paths and hosts, never token values."""
        return {
            "envFile": str(self.env_file) if self.env_file else None,
            "envFileSource": self.env_file_source,
            "home": self.home,
            "baseUrl": self.base_url,
            "host": self.host,
            "port": self.port,
            "scheme": self.scheme,
            "bridgeHome": str(self.bridge_home),
            "lastUrlFile": str(self.last_url_file),
            "tokenLogs": list(self.token_logs),
            "approvalsDir": str(self.approvals_dir),
            "questionsDir": str(self.questions_dir),
            "notificationsDir": str(self.notifications_dir),
            "runsDir": str(self.runs_dir),
            "registryFile": str(self.registry_file),
            "claimsDir": str(self.claims_dir),
            "stateFile": str(self.state_file),
            "coordinationFile": str(self.coordination_file),
        }


def load_settings(script_dir, environ=None, parent_levels=1):
    """Resolve the bridge configuration for `script_dir` (the entry script's dir).

    `environ` is injectable so tests can prove precedence without touching the
    real process environment. `DSH_BASE_URL`, when set, wins over
    `DSH_HOST`/`DSH_PORT`; the host and port are still derived from it because
    the event-stream socket needs them.
    """
    environ = dict(os.environ if environ is None else environ)
    home = _home_of(environ)
    script_dir = Path(script_dir).resolve()

    env_file, source = find_env_file(script_dir, environ, parent_levels=parent_levels)
    file_values = parse_env_file(env_file, home) if env_file is not None else {}

    def raw(key):
        """Winner among env var / .env / (None). Empty values fall through."""
        value = environ.get(key)
        if value is not None:
            text = str(value).strip()
            if text:
                return expand_home(text, home)
        value = file_values.get(key)
        if value is not None:
            text = value.strip()
            if text:
                return text
        return None

    def path_value(key, default):
        value = raw(key)
        return Path(value) if value else Path(default)

    settings = Settings()
    settings.env_file = env_file
    settings.env_file_source = source
    settings.home = home

    host = raw("DSH_HOST") or DEFAULT_HOST
    port_text = raw("DSH_PORT")
    port = _as_port(port_text) if port_text is not None else DEFAULT_PORT
    base_text = raw("DSH_BASE_URL")
    if base_text:
        base_url = base_text.rstrip("/")
        parts = urllib.parse.urlsplit(base_url)
        scheme = parts.scheme or DEFAULT_SCHEME
        host = parts.hostname or host
        port = parts.port or (443 if scheme == "https" else 80)
        netloc = parts.netloc or _netloc(host, port)
    else:
        scheme = DEFAULT_SCHEME
        netloc = _netloc(host, port)
        base_url = scheme + "://" + netloc
    settings.host = host
    settings.port = port
    settings.scheme = scheme
    settings.base_url = base_url
    settings.netloc = netloc

    bridge_home = path_value("DSH_BRIDGE_HOME", script_dir)
    settings.bridge_home = bridge_home
    settings.last_url_file = path_value(
        "DSH_LAST_URL_FILE", bridge_home / "last-url.txt"
    )

    logs_text = raw("DSH_TOKEN_LOGS")
    if logs_text:
        settings.token_logs = [item.strip() for item in logs_text.split(":") if item.strip()]
    else:
        settings.token_logs = [
            str(Path(home) / "dsh-web-last.log"),
            str(Path(home) / "dsh-web.log"),
        ]

    settings.approvals_dir = path_value(
        "DSH_APPROVALS_DIR", bridge_home / "approvals"
    )
    settings.questions_dir = path_value(
        "DSH_QUESTIONS_DIR", bridge_home / "questions"
    )
    settings.notifications_dir = path_value(
        "DSH_NOTIFICATIONS_DIR", bridge_home / "notifications"
    )
    settings.runs_dir = path_value("DSH_RUNS_DIR", bridge_home / "runs")
    settings.registry_file = path_value(
        "DSH_REGISTRY_FILE", bridge_home / "session-registry.json"
    )
    settings.claims_dir = path_value("DSH_CLAIMS_DIR", bridge_home / "claims")
    # Last-observed execution state, written only when a state transition is
    # seen. It exists so a host that is DOWN can still show the last execution
    # state it had (marked stale) instead of reading as "task failed".
    settings.state_file = path_value(
        "DSH_STATE_FILE", bridge_home / "last-state.json"
    )
    # Coordination ledger (Agentlink Step 4): pointers only, one bounded file.
    # It is deliberately NOT one file per event — a cursor and a compacted ring
    # of coordination records, advanced by the commands that already read the
    # streams it covers.
    settings.coordination_file = path_value(
        "DSH_COORDINATION_FILE", bridge_home / "coordination-ledger.json"
    )
    return settings


if __name__ == "__main__":  # tiny manual probe: python3 dsh_env.py [dir]
    import json
    import sys

    target = sys.argv[1] if len(sys.argv) > 1 else str(Path(__file__).resolve().parent)
    print(json.dumps(load_settings(target).describe(), ensure_ascii=False, indent=2))
