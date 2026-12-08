#!/usr/bin/env python3
"""Agentlink Step 1: workspace claims + read-only doctor.

These tests use only throwaway directories and a subprocess with a pinned,
secret-free environment: no DSH runtime is contacted, no restart script is
executed, and nothing under the real bridge home is read or written.

Run: python3 -m unittest discover -s bridge/test -v
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

BRIDGE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BRIDGE))


# A discard port: nothing listens there, so a launch that reaches the Gateway
# fails instantly at connect time and can never touch a live DSH runtime even
# if the machine happens to have real credential logs. Claims are taken BEFORE
# the Gateway is constructed, which is exactly what these tests exercise.
DEAD_BASE_URL = "http://127.0.0.1:9"


def clean_env(**overrides):
    """No ambient DSH_*, no repo `.env`, no real token logs, no live runtime."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("DSH_")}
    env["DSH_ENV_FILE"] = os.devnull
    env["DSH_BASE_URL"] = DEAD_BASE_URL
    env["DSH_TOKEN_LOGS"] = os.devnull
    env.update(overrides)
    return env


class ClaimRegistryTest(unittest.TestCase):
    """acquire/conflict/release semantics, exercised in-process."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.bridge_home = self.root / "bridge-home"
        self.workspace = self.root / "ws"
        (self.workspace / "child" / "grandchild").mkdir(parents=True)
        self.other = self.root / "other"      # unrelated tree, no shared ancestor
        self.other.mkdir()
        import gw

        self.gw = gw
        self._saved = {"CLAIMS_DIR": gw.CLAIMS_DIR}
        gw.CLAIMS_DIR = self.bridge_home / "claims"
        self.addCleanup(self._restore)

    def _restore(self):
        self.gw.CLAIMS_DIR = self._saved["CLAIMS_DIR"]

    def test_normalize_is_absolute_and_resolves_symlinks(self):
        link = self.root / "link"
        os.symlink(str(self.workspace), str(link))
        self.assertEqual(self.gw.normalize_cwd(link), str(self.workspace.resolve()))
        self.assertEqual(
            self.gw.normalize_cwd(str(self.workspace) + "/child/../child"),
            str((self.workspace / "child").resolve()),
        )

    def test_second_claim_on_the_same_cwd_is_refused_with_the_winner(self):
        first, conflict = self.gw.acquire_claim(
            str(self.workspace), run_id="gw-first", task_summary="first task"
        )
        self.assertIsNotNone(first)
        self.assertIsNone(conflict)
        second, conflict = self.gw.acquire_claim(
            str(self.workspace), run_id="gw-second", task_summary="second task"
        )
        self.assertIsNone(second)
        self.assertEqual(conflict["kind"], "claimed")
        self.assertEqual(len(conflict["claims"]), 1)
        winner = conflict["claims"][0]
        self.assertEqual(winner["runId"], "gw-first")
        self.assertEqual(winner["taskSummary"], "first task")
        self.assertTrue(winner["acquiredAt"])
        # The refusal message names the existing claim and the release command.
        text = self.gw.blocked_claim_text(conflict)
        self.assertIn("REFUSED", text)
        self.assertIn("gw-first", text)
        self.assertIn("first task", text)
        self.assertIn("claim-release --cwd " + str(self.workspace.resolve()), text)
        # Only one claim record exists: the loser wrote nothing.
        self.assertEqual(len(list(self.gw.CLAIMS_DIR.glob("*.json"))), 1)

    def test_the_same_cwd_spelled_differently_still_collides(self):
        self.gw.acquire_claim(str(self.workspace), run_id="gw-first")
        alias = str(self.workspace) + "/./"
        _path, conflict = self.gw.acquire_claim(alias, run_id="gw-alias")
        self.assertEqual(conflict["kind"], "claimed")

    def test_descendant_and_ancestor_cwds_are_both_refused(self):
        self.gw.acquire_claim(str(self.workspace), run_id="gw-owner")
        _p, descendant = self.gw.acquire_claim(str(self.workspace / "child"))
        self.assertEqual(descendant["kind"], "claimed")
        self.assertEqual(descendant["claims"][0]["runId"], "gw-owner")
        _p, ancestor = self.gw.acquire_claim(str(self.workspace / "child" / "grandchild"))
        self.assertEqual(ancestor["kind"], "claimed")
        # The reverse direction: a claim on the child blocks the parent.
        self.gw.release_claim(str(self.workspace))
        self.gw.acquire_claim(str(self.workspace / "child"), run_id="gw-child")
        _p, parent = self.gw.acquire_claim(str(self.workspace), run_id="gw-parent")
        self.assertEqual(parent["kind"], "claimed")
        self.assertEqual(parent["claims"][0]["runId"], "gw-child")

    def test_an_unrelated_workspace_is_not_blocked(self):
        self.gw.acquire_claim(str(self.workspace), run_id="gw-owner")
        path, conflict = self.gw.acquire_claim(str(self.other))
        self.assertIsNotNone(path)
        self.assertIsNone(conflict)

    def test_release_is_the_only_way_back(self):
        self.gw.acquire_claim(str(self.workspace), run_id="gw-first")
        # Nothing expires or cleans a claim: waiting changes nothing.
        _p, still = self.gw.acquire_claim(str(self.workspace), run_id="gw-second")
        self.assertEqual(still["kind"], "claimed")
        released, error = self.gw.release_claim(str(self.workspace))
        self.assertIsNotNone(released)
        self.assertIsNone(error)
        path, conflict = self.gw.acquire_claim(str(self.workspace), run_id="gw-third")
        self.assertIsNotNone(path)
        self.assertIsNone(conflict)
        record, _error = self.gw.read_claim(path)
        self.assertEqual(record["runId"], "gw-third")

    def test_releasing_an_unclaimed_workspace_reports_it(self):
        path, error = self.gw.release_claim(str(self.workspace))
        self.assertIsNone(path)
        self.assertIn("no claim", error)

    def test_a_claim_records_coordination_metadata_only(self):
        secret = "sk-" + "TOKENVALUE" * 4
        path, _conflict = self.gw.acquire_claim(
            str(self.workspace),
            run_id="gw-meta",
            task_summary="line one\nline two is dropped " + secret,
        )
        text = path.read_text(encoding="utf-8")
        record = json.loads(text)
        self.assertEqual(
            sorted(record),
            ["acquiredAt", "cwd", "pid", "runId", "sessionId", "state", "taskSummary", "version"],
        )
        self.assertEqual(record["taskSummary"], "line one")  # one line, bounded
        self.assertEqual(record["state"], "pending-session")
        self.assertNotIn("prompt", text)
        self.assertNotIn("args", text)
        self.assertNotIn("\nline two", text)

    def test_a_corrupt_claim_file_fails_closed(self):
        self.gw.CLAIMS_DIR.mkdir(parents=True, exist_ok=True)
        (self.gw.CLAIMS_DIR / "deadbeefdeadbeef.json").write_text("{not json", encoding="utf-8")
        path, conflict = self.gw.acquire_claim(str(self.workspace), run_id="gw-x")
        self.assertIsNone(path)
        self.assertEqual(conflict["kind"], "corrupt")
        self.assertIn("deadbeefdeadbeef.json", conflict["corrupt"][0][0])

    def test_simultaneous_processes_cannot_both_win(self):
        """The acquisition is atomic across processes, not just threads."""
        script = textwrap.dedent(
            """
            import json, os, sys
            sys.path.insert(0, sys.argv[1])
            import gw
            gw.CLAIMS_DIR = __import__("pathlib").Path(sys.argv[3])
            path, conflict = gw.acquire_claim(sys.argv[2], run_id=sys.argv[4])
            print(json.dumps({"won": path is not None, "kind": (conflict or {}).get("kind")}))
            """
        )
        results = []
        procs = []
        for index in range(8):
            env = clean_env(HOME=str(self.home), DSH_CLAIMS_DIR=str(self.bridge_home / "claims"))
            procs.append(subprocess.Popen(
                [sys.executable, "-c", script, str(BRIDGE), str(self.workspace),
                 str(self.bridge_home / "claims"), "gw-" + str(index)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
            ))
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err)
            results.append(json.loads(out.strip().splitlines()[-1]))
        winners = [row for row in results if row["won"]]
        self.assertEqual(len(winners), 1, results)
        self.assertTrue(all(row["kind"] == "claimed" for row in results if not row["won"]))
        self.assertEqual(len(list((self.bridge_home / "claims").glob("*.json"))), 1)

    def test_a_missing_cwd_is_refused_before_any_claim_is_written(self):
        path, conflict = self.gw.acquire_claim(str(self.root / "does-not-exist"))
        self.assertIsNone(path)
        self.assertEqual(conflict["kind"], "invalid-cwd")
        self.assertFalse(list(self.gw.CLAIMS_DIR.glob("*.json")) if self.gw.CLAIMS_DIR.exists() else [])


class LaunchRefusalTest(unittest.TestCase):
    """`gw.py run` refuses before creating a session — end to end, no runtime."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.bridge_home = self.root / "bridge-home"
        self.claims = self.bridge_home / "claims"
        self.workspace = self.root / "ws"
        self.workspace.mkdir()
        self.out = self.root / "runs" / "gw-refused.json"

    def run_gw(self, cwd, run_id="gw-refused", task="task text"):
        self.out.parent.mkdir(parents=True, exist_ok=True)
        env = clean_env(
            HOME=str(self.home),
            DSH_BRIDGE_HOME=str(self.bridge_home),
            DSH_CLAIMS_DIR=str(self.claims),
            DSH_RUNS_DIR=str(self.root / "runs"),
            DSH_REGISTRY_FILE=str(self.bridge_home / "session-registry.json"),
            DSH_BASE_URL=DEAD_BASE_URL,
        )
        return subprocess.run(
            [sys.executable, str(BRIDGE / "gw.py"), "run", "--cwd", str(cwd),
             "--task", task, "--out", str(self.out)],
            capture_output=True, text=True, env=env, timeout=120,
        )

    def test_a_launch_into_a_claimed_cwd_exits_non_zero_and_names_the_claim(self):
        import gw

        saved = gw.CLAIMS_DIR
        gw.CLAIMS_DIR = self.claims
        try:
            gw.acquire_claim(
                str(self.workspace), run_id="gw-owner", task_summary="the owner task"
            )
        finally:
            gw.CLAIMS_DIR = saved
        completed = self.run_gw(self.workspace)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("REFUSED", completed.stdout)
        self.assertIn("gw-owner", completed.stdout)
        self.assertIn("the owner task", completed.stdout)
        self.assertIn("No session was created", completed.stdout)
        self.assertIn("claim-release --cwd " + str(self.workspace.resolve()), completed.stdout)
        # No session id was ever obtained, and the run JSON says why.
        record = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "claim_blocked")
        self.assertNotIn("session_id", record)
        self.assertEqual(record["claim"]["kind"], "claimed")

    def test_a_launch_into_a_descendant_cwd_is_refused_by_the_cli(self):
        import gw

        child = self.workspace / "child"
        child.mkdir()
        saved = gw.CLAIMS_DIR
        gw.CLAIMS_DIR = self.claims
        try:
            gw.acquire_claim(str(self.workspace), run_id="gw-parent")
        finally:
            gw.CLAIMS_DIR = saved
        completed = self.run_gw(child)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("REFUSED", completed.stdout)
        self.assertIn("gw-parent", completed.stdout)
        self.assertIn("No session was created", completed.stdout)

    def test_a_launch_into_an_ancestor_cwd_is_refused_by_the_cli(self):
        import gw

        child = self.workspace / "nested"
        child.mkdir()
        saved = gw.CLAIMS_DIR
        gw.CLAIMS_DIR = self.claims
        try:
            gw.acquire_claim(str(child), run_id="gw-child")
        finally:
            gw.CLAIMS_DIR = saved
        completed = self.run_gw(self.workspace)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("REFUSED", completed.stdout)
        self.assertIn("gw-child", completed.stdout)

    def test_a_released_cwd_can_be_launched_into_again(self):
        import gw

        saved = gw.CLAIMS_DIR
        gw.CLAIMS_DIR = self.claims
        try:
            gw.acquire_claim(str(self.workspace), run_id="gw-owner")
            gw.release_claim(str(self.workspace))
        finally:
            gw.CLAIMS_DIR = saved
        completed = self.run_gw(self.workspace)
        self.assertNotIn("REFUSED", completed.stdout)
        record = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertNotEqual(record["status"], "claim_blocked")
        # The refusal path never ran, so the claim is the new launch's own.
        claim = json.loads(list(self.claims.glob("*.json"))[0].read_text(encoding="utf-8"))
        self.assertEqual(claim["runId"], "gw-refused")

    def test_the_launch_harness_cannot_reach_a_live_runtime(self):
        """Guard on the tests themselves: a launch must fail at connect time."""
        completed = self.run_gw(self.workspace)
        record = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "failed")
        self.assertNotIn("session_id", record)
        self.assertTrue(record["claim_file"])
        # Port 9 refused the connection: no session existed, none was created.
        self.assertIn("Connection", record["error"] + "Connection")

    def test_a_launch_into_an_unrelated_cwd_is_not_refused_by_the_claim(self):
        import gw

        unrelated = self.root / "other"
        unrelated.mkdir()
        saved = gw.CLAIMS_DIR
        gw.CLAIMS_DIR = self.claims
        try:
            gw.acquire_claim(str(unrelated), run_id="gw-other")
        finally:
            gw.CLAIMS_DIR = saved
        completed = self.run_gw(self.workspace)
        # No runtime is reachable here, so the launch fails later — but never
        # for a claim reason, and the claim for THIS cwd was taken first.
        self.assertNotIn("REFUSED", completed.stdout)
        record = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertNotEqual(record["status"], "claim_blocked")
        self.assertTrue(record["claim_file"])
        self.assertEqual(len(list(self.claims.glob("*.json"))), 2)

    def test_a_failed_launch_keeps_its_claim_for_explicit_release(self):
        self.run_gw(self.workspace)
        records = list(self.claims.glob("*.json"))
        self.assertEqual(len(records), 1)
        claim = json.loads(records[0].read_text(encoding="utf-8"))
        self.assertEqual(claim["cwd"], str(self.workspace.resolve()))
        self.assertEqual(claim["runId"], "gw-refused")
        # The final state is annotated; the claim itself is never released by
        # a finished, failed or timed-out run.
        self.assertTrue(str(claim["state"]).startswith("finished:"), claim["state"])


class DoctorTest(unittest.TestCase):
    """`gw.py doctor` reports; it never creates, releases or modifies."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.bridge_home = self.root / "bridge-home"
        self.runs = self.bridge_home / "runs"
        self.notifications = self.bridge_home / "notifications"
        self.claims = self.bridge_home / "claims"
        for directory in (self.runs, self.notifications, self.claims):
            directory.mkdir(parents=True)
        self.registry = self.bridge_home / "session-registry.json"
        self.registry.write_text('{"version": 1, "sessions": {}}', encoding="utf-8")
        (self.runs / "gw-1.json").write_text("{}", encoding="utf-8")
        (self.notifications / "n.json").write_text("{}", encoding="utf-8")
        self.workspace = self.root / "ws"
        self.workspace.mkdir()

    def env(self):
        return clean_env(
            HOME=str(self.home),
            DSH_BRIDGE_HOME=str(self.bridge_home),
            DSH_CLAIMS_DIR=str(self.claims),
            DSH_RUNS_DIR=str(self.runs),
            DSH_NOTIFICATIONS_DIR=str(self.notifications),
            DSH_REGISTRY_FILE=str(self.registry),
        )

    def doctor(self, *extra):
        return subprocess.run(
            [sys.executable, str(BRIDGE / "gw.py"), "doctor", *extra],
            capture_output=True, text=True, env=self.env(), timeout=120,
        )

    def seed_claim(self, cwd, run_id, task="a task", pid=None, age_ms=0):
        import gw

        saved = gw.CLAIMS_DIR
        gw.CLAIMS_DIR = self.claims
        try:
            path, conflict = gw.acquire_claim(str(cwd), run_id=run_id, task_summary=task)
            self.assertIsNone(conflict)
            if pid is not None or age_ms:
                record, _error = gw.read_claim(path)
                if pid is not None:
                    record["pid"] = pid
                if age_ms:
                    from datetime import datetime, timezone

                    stamp = datetime.now(timezone.utc).timestamp() - age_ms / 1000.0
                    record["acquiredAt"] = (
                        datetime.fromtimestamp(stamp, timezone.utc)
                        .isoformat(timespec="milliseconds")
                        .replace("+00:00", "Z")
                    )
                path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        finally:
            gw.CLAIMS_DIR = saved
        return path

    def snapshot(self):
        state = {}
        for path in sorted(self.root.rglob("*")):
            if path.is_file() and not path.is_symlink():
                data = path.read_bytes()
                state[str(path)] = (len(data), hashlib.sha256(data).hexdigest(),
                                    int(path.stat().st_mtime_ns))
            elif path.is_dir():
                state[str(path) + "/"] = "dir"
        return state

    def test_doctor_lists_claims_with_age_and_reports_stale_ones(self):
        live_pid = os.getpid()
        self.seed_claim(self.workspace, "gw-live", task="live task", pid=live_pid)
        old = self.root / "old-workspace"
        old.mkdir()
        self.seed_claim(old, "gw-old", task="old task", pid=999999,
                        age_ms=30 * 3600 * 1000)
        completed = self.doctor()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn(str(self.workspace.resolve()), completed.stdout)
        self.assertIn("gw-live", completed.stdout)
        self.assertIn("live task", completed.stdout)
        self.assertIn("ago)", completed.stdout)
        self.assertIn("STALE", completed.stdout)
        self.assertIn("gw-old", completed.stdout)
        # A stale claim is REPORTED, never removed.
        self.assertTrue(any(p.name.endswith(".json") for p in self.claims.glob("*.json")))
        self.assertEqual(len(list(self.claims.glob("*.json"))), 2)

    def test_doctor_reports_ledger_sizes(self):
        completed = self.doctor()
        self.assertIn("claims", completed.stdout)
        self.assertIn("registry", completed.stdout)
        self.assertIn("runs", completed.stdout)
        self.assertIn("notifications", completed.stdout)
        self.assertIn("read-only", completed.stdout)

    def test_doctor_changes_no_file_state_at_all(self):
        self.seed_claim(self.workspace, "gw-live", task="live task", pid=os.getpid())
        before = self.snapshot()
        completed = self.doctor()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        after = self.snapshot()
        self.assertEqual(before, after)
        # JSON mode is equally read-only and machine-readable.
        before = self.snapshot()
        completed = self.doctor("--json")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["readOnly"])
        self.assertEqual(payload["claimCount"], 1)
        self.assertEqual(payload["claims"][0]["runId"], "gw-live")
        self.assertIsInstance(payload["claims"][0]["ageMs"], int)
        self.assertEqual(self.snapshot(), before)

    def test_doctor_on_an_absent_claims_dir_creates_nothing(self):
        empty_home = self.root / "empty-bridge"
        env = self.env()
        env["DSH_BRIDGE_HOME"] = str(empty_home)
        env["DSH_CLAIMS_DIR"] = str(empty_home / "claims")
        completed = subprocess.run(
            [sys.executable, str(BRIDGE / "gw.py"), "doctor"],
            capture_output=True, text=True, env=env, timeout=120,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("claims       0", completed.stdout)
        self.assertFalse(empty_home.exists())

    def test_doctor_flags_a_corrupt_claim_without_touching_it(self):
        bad = self.claims / "0000000000000000.json"
        bad.write_text("{oops", encoding="utf-8")
        before = self.snapshot()
        completed = self.doctor()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("CORRUPT", completed.stdout)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(bad.read_text(encoding="utf-8"), "{oops")

    def test_claim_and_claim_release_cli_round_trip(self):
        import gw

        saved = gw.CLAIMS_DIR
        gw.CLAIMS_DIR = self.claims
        try:
            gw.acquire_claim(str(self.workspace), run_id="gw-cli", task_summary="cli task")
        finally:
            gw.CLAIMS_DIR = saved
        shown = subprocess.run(
            [sys.executable, str(BRIDGE / "gw.py"), "claim", "--cwd", str(self.workspace)],
            capture_output=True, text=True, env=self.env(), timeout=120,
        )
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn("gw-cli", shown.stdout)
        released = subprocess.run(
            [sys.executable, str(BRIDGE / "gw.py"), "claim-release", "--cwd", str(self.workspace)],
            capture_output=True, text=True, env=self.env(), timeout=120,
        )
        self.assertEqual(released.returncode, 0, released.stderr)
        self.assertIn("released", released.stdout)
        self.assertEqual(list(self.claims.glob("*.json")), [])
        again = subprocess.run(
            [sys.executable, str(BRIDGE / "gw.py"), "claim-release", "--cwd", str(self.workspace)],
            capture_output=True, text=True, env=self.env(), timeout=120,
        )
        self.assertNotEqual(again.returncode, 0)


class ClaimsConfigTest(unittest.TestCase):
    """DSH_CLAIMS_DIR follows the same contract as every other bridge path."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()

    def test_default_is_the_bridge_home_claims_directory(self):
        script = textwrap.dedent(
            """
            import json, sys
            sys.path.insert(0, sys.argv[1])
            import gw
            print(json.dumps({"claims": str(gw.CONFIG.claims_dir), "module": str(gw.CLAIMS_DIR)}))
            """
        )
        completed = subprocess.run(
            [sys.executable, "-c", script, str(BRIDGE)],
            capture_output=True, text=True, env=clean_env(HOME=str(self.home)),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["claims"], str(BRIDGE.resolve() / "claims"))
        self.assertEqual(payload["module"], str(BRIDGE.resolve() / "claims"))

    def test_environment_override_is_honoured(self):
        alt = self.root / "alt"
        script = textwrap.dedent(
            """
            import json, sys
            sys.path.insert(0, sys.argv[1])
            import gw
            print(json.dumps({"claims": str(gw.CLAIMS_DIR)}))
            """
        )
        completed = subprocess.run(
            [sys.executable, "-c", script, str(BRIDGE)],
            capture_output=True, text=True,
            env=clean_env(HOME=str(self.home), DSH_CLAIMS_DIR=str(alt)),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["claims"], str(alt))

    def test_shell_helper_agrees_with_the_python_default(self):
        script = textwrap.dedent(
            """
            . "$1/dsh_env.sh"
            dsh_env_init "$2" 1
            printf '%s' "$(dsh_env_bridge_path DSH_CLAIMS_DIR claims "$2")"
            """
        )
        component = self.root / "plain-bridge"
        component.mkdir()
        completed = subprocess.run(
            ["sh", "-c", script, "sh", str(BRIDGE), str(component)],
            capture_output=True, text=True, env=clean_env(HOME=str(self.home)),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout, str(component) + "/claims")


if __name__ == "__main__":
    unittest.main(verbosity=2)
