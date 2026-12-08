#!/usr/bin/env python3
"""Tests that the bridge entrypoints actually consume the resolved config.

`test_dsh_env.py` proves the loader contract; this module proves the wiring:
`gw.py`, `chain_check.py` and `pending-supervisor.sh` no longer carry their own
absolute paths and take the alternates from `.env` / the environment.

Run: python3 -m unittest discover -s bridge/test -v
"""
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

BRIDGE = Path(__file__).resolve().parent.parent


def clean_env(**overrides):
    """A process environment with no DSH_* variable and a known HOME.

    The checkout may legitimately carry a repo-root `.env`: `setup.sh --apply`
    writes one so the deployed files and this tree stay in sync. These tests
    assert the *defaults* of the checked-in `bridge/` directory, so the ambient
    discovery is pinned at an empty file — otherwise a developer machine (or a
    machine that has already been set up) would leak its real configuration
    into the assertions. Precedence and discovery of `.env` files are covered
    by `test_dsh_env.py` against throwaway layouts.
    """
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("DSH_")
    }
    env["DSH_ENV_FILE"] = os.devnull
    env.update(overrides)
    return env


class GwWiringTest(unittest.TestCase):
    """gw.py module-level values must follow the contract."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.alt = self.root / "alt"
        (self.alt / "runs").mkdir(parents=True)

    def gw_values(self, **extra):
        """Import gw.py in a subprocess and dump the config it resolved."""
        script = textwrap.dedent(
            """
            import json, sys
            sys.path.insert(0, sys.argv[1])
            import gw
            print(json.dumps({
                "base": gw.BASE,
                "lastUrl": gw.LAST_URL,
                "tokenLogs": gw.TOKEN_LOGS,
                "approvals": str(gw.APPROVALS_DIR),
                "questions": str(gw.QUESTIONS_DIR),
                "notifications": str(gw.NOTIFICATIONS_DIR),
                "runs": str(gw.RUNS_DIR),
                "registry": str(gw.REGISTRY_PATH),
                "host": gw.CONFIG.host,
                "port": gw.CONFIG.port,
                "streamDefaults": list(gw.EventStream.__init__.__defaults__),
            }))
            """
        )
        environ = clean_env(HOME=str(self.home))
        environ.update(extra)
        completed = subprocess.run(
            [sys.executable, "-c", script, str(BRIDGE)],
            capture_output=True,
            text=True,
            env=environ,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        import json

        return json.loads(completed.stdout)

    def test_gw_defaults_are_the_historical_ones(self):
        values = self.gw_values()
        self.assertEqual(values["base"], "http://127.0.0.1:3080")
        self.assertEqual(values["lastUrl"], str(BRIDGE.resolve() / "last-url.txt"))
        self.assertEqual(
            values["tokenLogs"],
            [str(self.home / "dsh-web-last.log"), str(self.home / "dsh-web.log")],
        )
        self.assertEqual(values["approvals"], str(BRIDGE.resolve() / "approvals"))
        self.assertEqual(values["questions"], str(BRIDGE.resolve() / "questions"))
        self.assertEqual(
            values["notifications"], str(BRIDGE.resolve() / "notifications")
        )
        self.assertEqual(values["runs"], str(BRIDGE.resolve() / "runs"))
        self.assertEqual(
            values["registry"], str(BRIDGE.resolve() / "session-registry.json")
        )

    def test_gw_follows_environment_variables(self):
        values = self.gw_values(
            DSH_PORT="4999",
            DSH_BRIDGE_HOME=str(self.alt),
            DSH_TOKEN_LOGS=str(self.root / "a.log") + ":" + str(self.root / "b.log"),
        )
        self.assertEqual(values["base"], "http://127.0.0.1:4999")
        self.assertEqual(values["runs"], str(self.alt / "runs"))
        self.assertEqual(values["approvals"], str(self.alt / "approvals"))
        self.assertEqual(
            values["tokenLogs"],
            [str(self.root / "a.log"), str(self.root / "b.log")],
        )
        self.assertEqual(values["host"], "127.0.0.1")

    def test_gw_event_stream_follows_the_configured_host(self):
        values = self.gw_values(DSH_HOST="127.0.0.2", DSH_PORT="4998")
        self.assertEqual(values["base"], "http://127.0.0.2:4998")
        self.assertEqual(values["host"], "127.0.0.2")
        self.assertEqual(values["port"], 4998)
        # No baked-in host/port defaults: the stream defers to CONFIG.
        self.assertEqual(values["streamDefaults"], [None, None, 20])


class ChainCheckWiringTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.bridge_home = self.root / "bridge-home"
        (self.bridge_home / "runs").mkdir(parents=True)
        self.queue = {
            "version": 1,
            "entries": [
                {
                    "id": "entry-1",
                    "workdir": str(self.root),
                    "taskText": "do the thing",
                    "predecessorId": None,
                    "state": "QUEUED",
                }
            ],
        }
        import json

        (self.bridge_home / "QUEUE.json").write_text(
            json.dumps(self.queue), encoding="utf-8"
        )

    def run_check(self, **extra):
        environ = clean_env(HOME=str(self.home))
        environ.update(extra)
        completed = subprocess.run(
            [sys.executable, str(BRIDGE / "chain_check.py"), "--no-live-check", "--json"],
            capture_output=True,
            text=True,
            env=environ,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        import json

        return json.loads(completed.stdout)

    def test_chain_check_reads_the_configured_bridge_home(self):
        verdict = self.run_check(DSH_BRIDGE_HOME=str(self.bridge_home))
        self.assertEqual(verdict["entry"], "entry-1")
        self.assertEqual(verdict["predecessor"]["note"], "no predecessor declared; chain requirement satisfied")

    def test_chain_check_without_config_reads_its_own_directory(self):
        verdict = self.run_check()
        # The checked-in bridge/QUEUE.json has no QUEUED entry (both DONE).
        self.assertEqual(verdict["entry"], None)
        self.assertTrue(any("queue-empty" in reason for reason in verdict["reasons"]))


class SupervisorWiringTest(unittest.TestCase):
    """`pending-supervisor.sh --status` must resolve runs/ from the config."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.runs = self.root / "custom-runs"

    def status(self, **extra):
        environ = clean_env(HOME=str(self.home))
        environ.update(extra)
        completed = subprocess.run(
            ["bash", str(BRIDGE / "pending-supervisor.sh"), "--status"],
            capture_output=True,
            text=True,
            env=environ,
        )
        return completed

    def test_status_uses_dsh_runs_dir_and_creates_it(self):
        self.assertFalse(self.runs.exists())
        completed = self.status(DSH_RUNS_DIR=str(self.runs))
        # No supervisor is running, so --status exits 1 with "not running";
        # the point is that it resolved the configured runs dir.
        self.assertEqual(completed.returncode, 1)
        self.assertIn("not running", completed.stdout)
        self.assertTrue(self.runs.is_dir())


if __name__ == "__main__":
    unittest.main(verbosity=2)
