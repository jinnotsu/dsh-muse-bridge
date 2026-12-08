#!/usr/bin/env python3
"""Agentlink Step 2: connection/execution state separation + cancel.

These tests use only throwaway directories, an in-process FAKE gateway, and
subprocesses with a pinned, secret-free environment: no DSH runtime is
contacted, no restart script is executed, and nothing under the real bridge
home is read or written.

Run: python3 -m unittest discover -s bridge/test -v
"""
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

# A discard port: nothing listens there, so a command that reaches the Gateway
# fails instantly at connect time and can never touch a live DSH runtime.
DEAD_BASE_URL = "http://127.0.0.1:9"


def clean_env(**overrides):
    """No ambient DSH_*, no repo `.env`, no real token logs, no live runtime."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("DSH_")}
    env["DSH_ENV_FILE"] = os.devnull
    env["DSH_BASE_URL"] = DEAD_BASE_URL
    env["DSH_TOKEN_LOGS"] = os.devnull
    env.update(overrides)
    return env


class FakeGateway:
    """A scripted gateway: records calls, returns queued answers, can fail.

    It is the seam `gw.open_gateway()` returns, so status/cancel run their real
    logic with no socket anywhere near them.
    """

    def __init__(self, listing=None, states=None, tails=None, errors=None,
                 cancel_error=None, update_queue=None):
        self.listing = listing if listing is not None else {"items": []}
        self.states = states or {}
        self.tails = tails or {}
        self.errors = dict(errors or {})
        self.cancel_error = cancel_error
        self.update_queue = dict(update_queue or {})
        self.calls = []
        self.cancelled = []
        self.removed = []

    def call(self, method, args):
        self.calls.append((method, args))
        if method in self.errors:
            raise self.errors[method]
        if method == "session/list":
            return self.listing
        if method == "session/state":
            session_id = ((args or {}).get("request") or {}).get("sessionId")
            value = self.states.get(session_id)
            if isinstance(value, Exception):
                raise value
            return value if value is not None else {
                "cursor": 0, "active": True, "running": False,
                "queue": [], "pendingInput": [],
            }
        if method == "session/events":
            session_id = (((args or {}).get("request") or {}).get("address") or {}).get("sessionId")
            value = self.tails.get(session_id)
            if isinstance(value, Exception):
                raise value
            return value if value is not None else {"cursor": 0, "records": []}
        if method == "session/cancel":
            session_id = ((args or {}).get("request") or {}).get("sessionId")
            if self.cancel_error is not None:
                raise self.cancel_error
            self.cancelled.append(session_id)
            return {"accepted": True}
        if method == "session/updateQueue":
            request = (args or {}).get("request") or {}
            item_id = request.get("itemId")
            plan = self.update_queue.get(item_id)
            if isinstance(plan, Exception):
                raise plan
            if plan == "not-found":
                raise _remote_error("session/queue-item-not-found", item_id)
            self.removed.append(item_id)
            return {"accepted": True}
        raise AssertionError("unexpected method " + str(method))


def _remote_error(code, item_id):
    import gw
    return gw.RemoteError(
        'remote error: {"code": "' + str(code) + '"}',
        code=code, details={"itemId": item_id},
    )


def _listing(*sessions):
    items = []
    for session_id, title, cwd, running, available in sessions:
        items.append({
            "sessionId": session_id,
            "cwd": cwd,
            "running": running,
            "agentAvailable": available,
            "updatedAt": 1796600000000,
            "projections": {"values": {"title": title}},
        })
    return {"items": items}


def _tail(kind, turn=1, detail=None, reason=None):
    data = {"turn": turn, "reason": dict({"kind": kind}, **({"reason": {"kind": detail}} if detail else {}))}
    if reason is not None:
        data["reason"] = reason
    return {"cursor": 9, "records": [
        {"type": "event", "event": {"type": "turn/end", "seq": 9, "data": data}},
    ]}


class StatusTest(unittest.TestCase):
    """Two axes: connection state and execution state are never conflated."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bridge_home = self.root / "bridge-home"
        self.state_file = self.bridge_home / "last-state.json"
        import gw
        self.gw = gw
        self._saved = {
            "CLAIMS_DIR": gw.CLAIMS_DIR,
            "STATE_PATH": gw.STATE_PATH,
            "open_gateway": gw.open_gateway,
        }
        gw.CLAIMS_DIR = self.bridge_home / "claims"
        gw.STATE_PATH = self.state_file
        self.addCleanup(self._restore)

    def _restore(self):
        self.gw.CLAIMS_DIR = self._saved["CLAIMS_DIR"]
        self.gw.STATE_PATH = self._saved["STATE_PATH"]
        self.gw.open_gateway = self._saved["open_gateway"]

    def use(self, fake):
        self.gw.open_gateway = lambda: fake
        return fake

    def test_a_running_turn_is_running(self):
        fake = self.use(FakeGateway(
            listing=_listing(("s1", "one", "/tmp/ws", True, True)),
            states={"s1": {"cursor": 5, "active": True, "running": True,
                           "queue": [], "pendingInput": []}},
        ))
        result = self.gw.collect_status(sessions=["s1"])
        self.assertEqual(result["connection"], "connected")
        self.assertEqual(result["sessions"][0]["execution"], "running")
        self.assertFalse(result["sessions"][0]["stale"])
        # A running turn needs no tail read at all.
        self.assertEqual([method for method, _ in fake.calls],
                         ["session/list", "session/state"])

    def test_approval_and_question_waiting_are_distinct_execution_states(self):
        fake = self.use(FakeGateway(
            listing=_listing(("s1", "a", "/tmp/ws", True, True),
                            ("s2", "b", "/tmp/ws", True, True),
                            ("s3", "c", "/tmp/ws", True, True)),
            states={
                "s1": {"cursor": 1, "running": True, "queue": [],
                       "pendingInput": ["approval"]},
                "s2": {"cursor": 1, "running": True, "queue": [],
                       "pendingInput": ["question"]},
                "s3": {"cursor": 1, "running": True, "queue": [],
                       "pendingInput": ["approval", "question"]},
            },
        ))
        rows = {row["sessionId"]: row for row in
                self.gw.collect_status(sessions=["s1", "s2", "s3"])["sessions"]}
        self.assertEqual(rows["s1"]["execution"], "awaiting_approval")
        self.assertEqual(rows["s2"]["execution"], "awaiting_question")
        # Pending input outranks `running`, and approval outranks question: the
        # next human action is what the state names.
        self.assertEqual(rows["s3"]["execution"], "awaiting_approval")
        for row in rows.values():
            self.assertTrue(row["pendingInput"])
        # The discriminator comes from session/state alone — no tail reads.
        self.assertEqual([method for method, _ in fake.calls].count("session/events"), 0)
        for row in rows.values():
            self.assertEqual(row["executionSource"], "session/state.pendingInput")

    def test_a_finished_turn_reports_its_turn_end_outcome(self):
        self.use(FakeGateway(
            listing=_listing(("s1", "done", "/tmp/ws", False, True),
                            ("s2", "failed", "/tmp/ws", False, True),
                            ("s3", "killed", "/tmp/ws", False, True)),
            states={
                "s1": {"cursor": 9, "running": False, "queue": [], "pendingInput": []},
                "s2": {"cursor": 9, "running": False, "queue": [], "pendingInput": []},
                "s3": {"cursor": 9, "running": False, "queue": [], "pendingInput": []},
            },
            tails={"s1": _tail("completed"), "s2": _tail("error"),
                   "s3": _tail("aborted", detail="user")},
        ))
        rows = {row["sessionId"]: row for row in
                self.gw.collect_status(sessions=["s1", "s2", "s3"])["sessions"]}
        self.assertEqual(rows["s1"]["execution"], "turn_completed")
        self.assertEqual(rows["s2"]["execution"], "turn_failed")
        self.assertEqual(rows["s3"]["execution"], "interrupted")
        self.assertEqual(rows["s3"]["turnEnd"]["detail"], "user")

    def test_queue_depth_is_counted_per_placement_kind(self):
        self.use(FakeGateway(
            listing=_listing(("s1", "q", "/tmp/ws", True, True)),
            states={"s1": {"cursor": 3, "running": True, "pendingInput": [], "queue": [
                {"id": "m1", "placement": "queued"},
                {"id": "m2", "placement": "queued"},
                {"id": "m3", "placement": "steering"},
                {"id": "m4", "placement": "context"},
            ]}},
        ))
        queue = self.gw.collect_status(sessions=["s1"])["sessions"][0]["queue"]
        self.assertEqual((queue["queued"], queue["steering"], queue["context"]), (2, 1, 1))
        self.assertEqual(queue["total"], 4)

    def test_an_unknown_session_is_session_not_found_not_host_unreachable(self):
        # The real host answers session/not-found for a session it does not
        # have; that is the host being alive, never "the PC is down".
        self.use(FakeGateway(
            listing=_listing(),
            errors={"session/state": _remote_error("session/not-found",
                                                  "session-missing")},
        ))
        result = self.gw.collect_status(sessions=["session-missing"])
        row = result["sessions"][0]
        self.assertEqual(result["connection"], "connected")
        self.assertIsNone(result["failure"])
        self.assertEqual(row["connection"], "session_not_found")
        self.assertEqual(row["execution"], "unknown")
        self.assertFalse(row["stale"])

    def test_host_down_keeps_the_last_execution_state_and_marks_it_stale(self):
        good = self.use(FakeGateway(
            listing=_listing(("s1", "one", "/tmp/ws", True, True)),
            states={"s1": {"cursor": 7, "running": True, "queue": [], "pendingInput": []}},
        ))
        first = self.gw.collect_status(sessions=["s1"])
        self.assertEqual(first["connection"], "connected")
        written, entries = self.gw.update_state_cache(first["sessions"])
        self.assertTrue(written)
        self.assertEqual(entries, 1)

        def boom():
            raise self.gw.HostUnreachable("ConnectionRefusedError: [Errno 111]")
        self.gw.open_gateway = boom
        result = self.gw.collect_status(sessions=["s1"])
        self.assertEqual(result["connection"], "host_unreachable")
        row = result["sessions"][0]
        self.assertEqual(row["execution"], "running")
        self.assertTrue(row["stale"])
        self.assertEqual(row["executionSource"], "cache")
        self.assertIsNotNone(row["observedAt"])
        self.assertEqual(row["title"], "one")
        self.assertEqual(row["cwd"], "/tmp/ws")
        # "PC is down" must never read as a task failure.
        self.assertNotEqual(row["execution"], "turn_failed")
        self.assertNotEqual(result.get("status"), "failed")
        self.assertEqual(good.states["s1"]["running"], True)

    def test_host_down_with_an_empty_cache_reports_stale_unknown(self):
        def boom():
            raise self.gw.HostUnreachable("ConnectionRefusedError: [Errno 111]")
        self.gw.open_gateway = boom
        result = self.gw.collect_status(sessions=["s1"])
        row = result["sessions"][0]
        self.assertEqual(result["connection"], "host_unreachable")
        self.assertEqual(row["execution"], "unknown")
        self.assertTrue(row["stale"])
        self.assertEqual(row["executionSource"], "none")

    def test_a_remote_refusal_is_connected_with_an_unknown_execution(self):
        self.use(FakeGateway(
            listing=_listing(("s1", "one", "/tmp/ws", False, False)),
            errors={"session/state": _remote_error("session/not-found", "s1")},
        ))
        row = self.gw.collect_status(sessions=["s1"])["sessions"][0]
        self.assertEqual(row["connection"], "session_not_found")
        self.assertEqual(row["execution"], "unknown")

    def test_a_host_that_rejects_the_token_is_auth_unavailable(self):
        def boom():
            # The real Gateway raises HostUnreachable with this exact legacy
            # message; the auth case must stay distinguishable from a dead host.
            raise self.gw.HostUnreachable(
                "gateway auth failed for all token candidates: 401", "auth")
        self.gw.open_gateway = boom
        self.assertEqual(self.gw.collect_status(sessions=["s1"])["connection"],
                         "auth_unavailable")

    def test_the_cache_is_folded_and_bounded(self):
        states = {}
        for index in range(500):
            states["session-" + str(index).zfill(3)] = {
                "execution": "running", "connection": "connected",
                "observedAt": "2026-12-07T02:00:%02d.000Z" % (index % 60),
                "cursor": index, "turnEnd": None, "queueTotal": 0,
                "title": "t" + str(index), "cwd": "/tmp/ws",
            }
        folded = self.gw._folded_states(states)
        self.assertEqual(len(folded), self.gw.STATE_MAX_ENTRIES)
        self.assertLessEqual(
            len(json.dumps({"version": 1, "states": folded})),
            self.gw.STATE_MAX_BYTES,
        )

    def test_the_cache_is_written_only_when_an_observation_changed(self):
        row = {"sessionId": "s1", "connection": "connected", "execution": "running",
               "observedAt": "2026-12-07T02:00:00.000Z", "cursor": 1,
               "turnEnd": None, "queue": {"total": 0}, "title": "t", "cwd": "/tmp/ws"}
        written, _ = self.gw.update_state_cache([row])
        self.assertTrue(written)
        self.assertTrue(self.state_file.exists())
        stamp = self.state_file.stat().st_mtime_ns
        same = dict(row, observedAt="2026-12-07T02:05:00.000Z", cursor=99)
        written, entries = self.gw.update_state_cache([same])
        self.assertFalse(written)
        self.assertEqual(entries, 1)
        self.assertEqual(self.state_file.stat().st_mtime_ns, stamp)

    def test_a_corrupt_cache_file_is_treated_as_empty(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.gw.read_state_cache()["states"], {})

    def test_the_claim_of_a_session_is_reported_and_never_released(self):
        claim, _conflict = self.gw.acquire_claim(
            str(self.root / "ws") if (self.root / "ws").exists() else str(self.bridge_home),
            run_id="gw-x")
        ws = self.root / "bridge-home"
        ws.mkdir(parents=True, exist_ok=True)
        path, _conflict = self.gw.acquire_claim(str(ws), run_id="gw-claim")
        record, _error = self.gw.read_claim(path)
        record = dict(record, sessionId="s1")
        path.write_text(json.dumps(record), encoding="utf-8")
        self.use(FakeGateway(
            listing=_listing(("s1", "one", str(ws), True, True)),
            states={"s1": {"cursor": 2, "running": True, "queue": [], "pendingInput": []}},
        ))
        row = self.gw.collect_status(sessions=["s1"])["sessions"][0]
        self.assertEqual(row["claim"]["runId"], "gw-claim")
        self.assertFalse(row["claim"]["released"])
        self.assertTrue(path.exists())


class TextOutputTest(unittest.TestCase):
    """The operator-facing text must say the same things as the JSON."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        import gw
        self.gw = gw
        self._saved = {"STATE_PATH": gw.STATE_PATH, "CLAIMS_DIR": gw.CLAIMS_DIR}
        gw.STATE_PATH = self.root / "state.json"
        gw.CLAIMS_DIR = self.root / "claims"
        self.addCleanup(self._restore)

    def _restore(self):
        self.gw.STATE_PATH = self._saved["STATE_PATH"]
        self.gw.CLAIMS_DIR = self._saved["CLAIMS_DIR"]

    def capture(self, result):
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.gw.print_status(result)
        return buffer.getvalue()

    def test_host_down_text_says_stale_and_not_a_failure(self):
        text = self.capture({
            "checkedAt": "2026-12-07T02:00:00.000Z",
            "gateway": "http://127.0.0.1:9",
            "connection": "host_unreachable",
            "sessions": [{
                "sessionId": "s1", "title": "one", "cwd": "/tmp/ws",
                "connection": "host_unreachable", "execution": "running",
                "stale": True, "observedAt": "2026-12-07T01:59:00.000Z",
                "queue": {"queued": 0, "steering": 0, "context": 0,
                          "total": 0, "stale": True},
                "pendingInput": [], "turnEnd": None, "claim": None, "error": None,
            }],
            "cache": {"path": "/tmp/state.json", "written": False, "entries": 1},
            "failure": "HostUnreachable: refused",
        })
        self.assertIn("connection   host_unreachable", text)
        self.assertIn("STALE", text)
        self.assertIn("this is not a task failure", text)
        self.assertNotIn("failed", text)

    def test_queue_text_is_per_placement(self):
        text = self.capture({
            "checkedAt": "x", "gateway": "g", "connection": "connected",
            "sessions": [{
                "sessionId": "s1", "title": "", "cwd": "/tmp/ws",
                "connection": "connected", "execution": "running", "stale": False,
                "queue": {"queued": 2, "steering": 1, "context": 3, "total": 6,
                          "stale": False},
                "pendingInput": [], "turnEnd": None, "claim": None, "error": None,
            }],
            "cache": {"path": "p", "written": False, "entries": 0},
        })
        self.assertIn("queued 2", text)
        self.assertIn("steering 1", text)
        self.assertIn("context 3", text)
        self.assertIn("6 total", text)


class CancelTest(unittest.TestCase):
    """Turn cancel and queue cancel are separate, and honest about the rest."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        import gw
        self.gw = gw
        self._saved = {"STATE_PATH": gw.STATE_PATH, "CLAIMS_DIR": gw.CLAIMS_DIR,
                       "open_gateway": gw.open_gateway}
        gw.STATE_PATH = self.root / "state.json"
        gw.CLAIMS_DIR = self.root / "claims"
        self.addCleanup(self._restore)

    def _restore(self):
        self.gw.STATE_PATH = self._saved["STATE_PATH"]
        self.gw.CLAIMS_DIR = self._saved["CLAIMS_DIR"]
        self.gw.open_gateway = self._saved["open_gateway"]

    def args(self, **fields):
        class Args:
            pass
        parsed = Args()
        parsed.session = fields.get("session", "s1")
        parsed.cwd = fields.get("cwd")
        parsed.item = fields.get("item", [])
        parsed.settle_ms = fields.get("settle_ms", 0)
        parsed.json = True
        return parsed

    def use(self, fake):
        self.gw.open_gateway = lambda: fake
        return fake

    def test_turn_cancel_keeps_the_queue_and_does_not_claim_to_stop_jobs(self):
        fake = self.use(FakeGateway(
            states={
                "s1": {"cursor": 9, "running": False, "pendingInput": [],
                       "queue": [{"id": "m1", "placement": "queued"}]},
            },
            tails={"s1": _tail("aborted", detail="user")},
        ))
        # First state read is the running turn, everything after is settled.
        fake.states["s1"] = {"cursor": 8, "running": True, "pendingInput": [],
                             "queue": [{"id": "m1", "placement": "queued"}]}
        original_call = fake.call
        reads = {"state": 0}

        def call(method, args):
            if method == "session/state":
                reads["state"] += 1
                if reads["state"] > 1:
                    return {"cursor": 9, "running": False, "pendingInput": [],
                            "queue": [{"id": "m1", "placement": "queued"}]}
            return original_call(method, args)

        fake.call = call
        out, code = self.gw._turn_cancel(self.args())
        self.assertEqual(code, 0)
        self.assertTrue(out["ok"])
        self.assertFalse(out["backgroundJobsStopped"])
        self.assertIn("NOT stopped", out["backgroundJobsNote"])
        self.assertIn("claim-release", out["claimNote"])
        self.assertFalse(out["claimReleased"])
        self.assertTrue(out["queueRetained"])
        self.assertEqual(out["executionBefore"], "running")
        self.assertEqual(out["executionAfter"], "interrupted")
        self.assertEqual(out["turnEnd"]["kind"], "aborted")
        self.assertEqual(fake.cancelled, ["s1"])

    def test_turn_cancel_on_a_gone_session_is_session_not_found(self):
        self.use(FakeGateway(
            errors={"session/state": _remote_error("session/not-found", "s1")}))
        out, code = self.gw._turn_cancel(self.args())
        self.assertEqual(code, 1)
        self.assertEqual(out["connection"], "session_not_found")
        self.assertFalse(out["cancelAccepted"])

    def test_queue_cancel_reports_a_per_item_breakdown(self):
        fake = self.use(FakeGateway(
            update_queue={"m2": "not-found"},
        ))
        queue = [{"id": "m1", "placement": "queued"},
                 {"id": "m2", "placement": "queued"},
                 {"id": "m3", "placement": "steering"},
                 {"id": "m4", "placement": "context"}]
        original_call = fake.call
        reads = {"state": 0}

        def call(method, args):
            if method == "session/state":
                reads["state"] += 1
                if reads["state"] > 1:
                    return {"cursor": 10, "running": False, "pendingInput": [],
                            "queue": [{"id": "m4", "placement": "context"}]}
                return {"cursor": 9, "running": False, "pendingInput": [],
                        "queue": queue}
            return original_call(method, args)

        fake.call = call
        out, code = self.gw._queue_cancel(self.args())
        breakdown = out["breakdown"]
        self.assertEqual(breakdown["requested"], 3)      # context is not prompt input
        self.assertEqual(breakdown["removed"], 2)
        self.assertEqual(breakdown["alreadyClaimed"], 1)
        self.assertEqual(breakdown["failed"], 0)
        self.assertEqual(breakdown["contextSkipped"], 1)
        self.assertEqual(out["remaining"], 0)
        # Two removed and one already claimed is a complete outcome: nothing
        # was left behind, and the claimed item is no longer ours to cancel.
        self.assertTrue(out["complete"])
        self.assertEqual(code, 0)
        self.assertFalse(out["backgroundJobsStopped"])
        self.assertIn("NOT stopped", out["backgroundJobsNote"])

    def test_queue_cancel_says_incomplete_when_items_survive(self):
        fake = self.use(FakeGateway(update_queue={"m2": RuntimeError("boom")}))
        queue = [{"id": "m1", "placement": "queued"},
                 {"id": "m2", "placement": "queued"}]
        original_call = fake.call
        reads = {"state": 0}

        def call(method, args):
            if method == "session/state":
                reads["state"] += 1
                if reads["state"] > 1:
                    return {"cursor": 10, "running": False, "pendingInput": [],
                            "queue": [{"id": "m2", "placement": "queued"}]}
                return {"cursor": 9, "running": False, "pendingInput": [], "queue": queue}
            return original_call(method, args)

        fake.call = call
        out, code = self.gw._queue_cancel(self.args())
        self.assertEqual(code, 1)
        self.assertFalse(out["complete"])
        self.assertTrue(out["partial"])
        self.assertEqual(out["breakdown"]["removed"], 1)
        self.assertEqual(out["breakdown"]["failed"], 1)
        self.assertEqual(out["remaining"], 1)
        self.assertIn("NOT all requested queue items", out["warning"])

    def test_queue_cancel_of_an_unknown_item_claims_nothing(self):
        self.use(FakeGateway())
        queue = [{"id": "m1", "placement": "queued"}]
        fake = self.gw.open_gateway()
        fake.states["s1"] = {"cursor": 3, "running": False, "pendingInput": [],
                             "queue": queue}
        out, code = self.gw._queue_cancel(self.args(item=["nope"]))
        self.assertEqual(out["breakdown"]["requested"], 0)
        self.assertEqual(out["unknownIds"], ["nope"])
        self.assertFalse(out["complete"])
        self.assertEqual(code, 1)
        self.assertEqual(fake.removed, [])

    def test_queue_cancel_without_a_live_queue_removes_nothing(self):
        self.use(FakeGateway())
        fake = self.gw.open_gateway()
        fake.states["s1"] = {"cursor": 3, "running": False, "pendingInput": [],
                             "queue": None}
        out, code = self.gw._queue_cancel(self.args())
        self.assertEqual(code, 0)
        self.assertTrue(out["complete"])
        self.assertEqual(out["breakdown"]["requested"], 0)
        self.assertEqual(fake.removed, [])
        self.assertIn("nothing was", out["note"])

    def test_cancelling_does_not_release_the_workspace_claim(self):
        ws = self.root / "ws"
        ws.mkdir()
        path, conflict = self.gw.acquire_claim(str(ws), run_id="gw-held")
        self.assertIsNone(conflict)
        record, _error = self.gw.read_claim(path)
        path.write_text(json.dumps(dict(record, sessionId="s1")), encoding="utf-8")
        fake = self.use(FakeGateway())
        fake.states["s1"] = {"cursor": 3, "running": False, "pendingInput": [],
                             "queue": []}
        out, code = self.gw._turn_cancel(self.args(cwd=str(ws)))
        self.assertEqual(code, 0)
        self.assertEqual(out["claim"]["runId"], "gw-held")
        self.assertFalse(out["claimReleased"])
        self.assertEqual(out["claimGate"], "none")
        # The claim is still held afterwards: release is a separate operation.
        self.assertTrue(path.exists())
        self.assertEqual(self.gw.claim_for_session("s1", cwd=str(ws))["runId"], "gw-held")


    def test_a_failed_tail_read_is_unknown_not_no_turn_yet(self):
        # Missing evidence must never be promoted into a fact: an unreadable
        # tail is "not determined", not "no turn happened".
        self.use(FakeGateway(
            listing=_listing(("s1", "one", "/tmp/ws", True, True)),
            states={"s1": {"cursor": 4, "running": False, "queue": [],
                           "pendingInput": []}},
            tails={"s1": self.gw.RemoteError(
                "remote error: {\"code\": \"session/agent-busy\"}",
                code="session/agent-busy")},
        ))
        row = self.gw.collect_status(sessions=["s1"])["sessions"][0]
        self.assertEqual(row["execution"], "unknown")
        self.assertIn("unavailable", row["executionSource"])
        self.assertIn("agent-busy", row["error"])

    def test_detached_bulk_rows_reuse_the_cache_and_say_so(self):
        # A host with 200 old sessions must not re-attach every one of them
        # just to be listed: the listing already says no agent is attached.
        fake = self.use(FakeGateway(
            listing=_listing(("s1", "attached", "/tmp/ws", True, True),
                            ("s2", "detached", "/tmp/ws2", False, False)),
            states={"s1": {"cursor": 5, "running": True, "queue": [],
                           "pendingInput": []}},
        ))
        self.gw.update_state_cache([{
            "sessionId": "s2", "connection": "connected",
            "execution": "turn_completed", "observedAt": "2026-12-07T02:00:00.000Z",
            "cursor": 8, "turnEnd": {"kind": "completed"}, "queue": {"total": 0},
            "title": "detached", "cwd": "/tmp/ws2",
        }])
        rows = {row["sessionId"]: row for row in
                self.gw.collect_status(include_all=True)["sessions"]}
        self.assertEqual(rows["s2"]["execution"], "turn_completed")
        self.assertEqual(rows["s2"]["executionSource"], "cache")
        self.assertEqual(rows["s2"]["staleReason"], "no-live-agent")
        self.assertIn("no live agent", rows["s2"]["note"])
        # Only the attached session was read.
        asked = [args["request"]["sessionId"] for method, args in fake.calls
                 if method == "session/state"]
        self.assertEqual(asked, ["s1"])

    def test_an_explicitly_named_detached_session_is_still_read(self):
        fake = self.use(FakeGateway(
            listing=_listing(("s2", "detached", "/tmp/ws2", False, False)),
            states={"s2": {"cursor": 6, "running": False, "queue": [],
                           "pendingInput": ["approval"]}},
        ))
        row = self.gw.collect_status(sessions=["s2"])["sessions"][0]
        self.assertEqual(row["execution"], "awaiting_approval")
        self.assertFalse(row["stale"])
        self.assertIn("session/state", [method for method, _ in fake.calls])


class PinnedSubprocessTest(unittest.TestCase):
    """The real CLI, in a subprocess, against a dead port and temp paths."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.bridge_home = self.root / "bridge-home"
        self.bridge_home.mkdir()

    def run_gw(self, *argv, **env_overrides):
        env = clean_env(HOME=str(self.home),
                        DSH_BRIDGE_HOME=str(self.bridge_home),
                        DSH_STATE_FILE=str(self.bridge_home / "last-state.json"),
                        **env_overrides)
        return subprocess.run(
            [sys.executable, str(BRIDGE / "gw.py")] + list(argv),
            capture_output=True, text=True, env=env, timeout=120,
        )

    def test_status_against_a_dead_host_is_host_unreachable_and_exit_zero(self):
        completed = self.run_gw("status", "--session", "session-test", "--json")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["connection"], "host_unreachable")
        row = payload["sessions"][0]
        self.assertTrue(row["stale"])
        self.assertEqual(row["connection"], "host_unreachable")
        self.assertNotEqual(row["execution"], "turn_failed")
        self.assertEqual(row["executionSource"], "none")

    def test_status_text_names_the_stale_state_and_never_says_failed(self):
        completed = self.run_gw("status", "--session", "session-test")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("host_unreachable", completed.stdout)
        self.assertIn("STALE", completed.stdout)
        self.assertIn("not a task failure", completed.stdout)
        # No state line may read as a failure. The note and the raw transport
        # error ("auth failed for all token candidates") are not state lines.
        for line in completed.stdout.lower().splitlines():
            if line.lstrip().startswith(("execution", "status", "connection")):
                self.assertNotIn("failed", line)

    def test_cancel_turn_against_a_dead_host_reports_the_connection(self):
        completed = self.run_gw("cancel", "turn", "--session", "session-test", "--json")
        self.assertEqual(completed.returncode, 1)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["connection"], "host_unreachable")
        self.assertFalse(payload["backgroundJobsStopped"])
        self.assertIn("NOT stopped", payload["backgroundJobsNote"])
        self.assertFalse(payload["claimReleased"])

    def test_cancel_queue_against_a_dead_host_reports_the_connection(self):
        completed = self.run_gw("cancel", "queue", "--session", "session-test", "--json")
        self.assertEqual(completed.returncode, 1)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["connection"], "host_unreachable")
        self.assertFalse(payload["complete"])

    def test_help_lists_both_cancel_operations(self):
        completed = self.run_gw("cancel", "--help")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("turn", completed.stdout)
        self.assertIn("queue", completed.stdout)
        completed = self.run_gw("status", "--help")
        self.assertIn("--session", completed.stdout)

    def test_state_file_follows_the_environment(self):
        alt = self.root / "alt-state.json"
        script = textwrap.dedent(
            """
            import json, sys
            sys.path.insert(0, sys.argv[1])
            import gw, dsh_env
            print(json.dumps({"state": str(gw.STATE_PATH),
                              "described": dsh_env.load_settings(sys.argv[1]).describe()["stateFile"]}))
            """
        )
        env = clean_env(HOME=str(self.home), DSH_BRIDGE_HOME=str(self.bridge_home),
                        DSH_STATE_FILE=str(alt))
        completed = subprocess.run([sys.executable, "-c", script, str(BRIDGE)],
                                   capture_output=True, text=True, env=env)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["state"], str(alt))
        self.assertEqual(payload["described"], str(alt))

    def test_default_state_file_sits_in_the_bridge_home(self):
        script = textwrap.dedent(
            """
            import json, sys
            sys.path.insert(0, sys.argv[1])
            import gw
            print(json.dumps({"state": str(gw.STATE_PATH)}))
            """
        )
        env = clean_env(HOME=str(self.home), DSH_BRIDGE_HOME=str(self.bridge_home))
        completed = subprocess.run([sys.executable, "-c", script, str(BRIDGE)],
                                   capture_output=True, text=True, env=env)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["state"],
                         str(self.bridge_home / "last-state.json"))


class ConnectionErrorTypingTest(unittest.TestCase):
    """The Gateway must TYPE its failures, not just describe them in text."""

    def setUp(self):
        import gw
        self.gw = gw

    def test_a_transport_failure_becomes_host_unreachable(self):
        self.assertEqual(
            self.gw.classify_connection_error(self.gw.HostUnreachable("refused")),
            "host_unreachable")
        self.assertEqual(
            self.gw.classify_connection_error(ConnectionRefusedError("nope")),
            "host_unreachable")
        import urllib.error
        self.assertEqual(
            self.gw.classify_connection_error(
                urllib.error.URLError(ConnectionRefusedError("nope"))),
            "host_unreachable")

    def test_a_remote_refusal_stays_connected(self):
        error = self.gw.RemoteError("remote error: {}", code="session/queue-item-not-found")
        self.assertEqual(self.gw.classify_connection_error(error), "connected")
        gone = self.gw.RemoteError("remote error: {}", code="session/not-found")
        self.assertEqual(self.gw.classify_connection_error(gone), "session_not_found")

    def test_the_legacy_message_prefix_is_preserved(self):
        error = self.gw.RemoteError('remote error: {"code": "x"}', code="x")
        self.assertTrue(str(error).startswith("remote error: "))


if __name__ == "__main__":
    unittest.main()
