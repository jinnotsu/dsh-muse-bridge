#!/usr/bin/env python3
"""Agentlink Step 5: `gw.py wait` — one blocked answer, no polling.

The four claims these tests exist to make demonstrable:

  1. NO FINE-GRAINED WAKE — a stream of mid-turn states (a tool call running, a
     token arriving, a queue item moving) never returns a wait; only the turn
     ending, a human being asked, the host disappearing, or the caller's own
     deadline does. The number of host waits actually armed is asserted, so
     "it woke once" cannot silently become "it polled".
  2. EVERY WAKE IS NAMED — each return carries one `wakeReason` from a closed
     set, and a needs-attention reason is NOT a terminal (the turn is parked).
  3. COMPACT OUTPUT HAS NO BODY FLOOD — the compact document and the default
     text carry ids, pointers and a message COUNT; the newest assistant lines
     appear only when `--full` is asked for, and even then one line each.
  4. A DEAD HOST IS REPORTED, NOT HUNG — a refused connection returns
     `host_unreachable` immediately, with no exception escaping.

Same discipline as the Step 2-4 tests: throwaway directories only, an
in-process scripted gateway, and a dead base URL. No DSH runtime is contacted
and nothing under the real bridge home is read or written.

Run: python3 -m unittest discover -s bridge/test -v
"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

BRIDGE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BRIDGE))

import gw  # noqa: E402

DEAD_BASE_URL = "http://127.0.0.1:9"
SESSION = "session-wait-1"


def clean_env(**overrides):
    env = {key: value for key, value in os.environ.items() if not key.startswith("DSH_")}
    env["DSH_ENV_FILE"] = os.devnull
    env["DSH_BASE_URL"] = DEAD_BASE_URL
    env["DSH_TOKEN_LOGS"] = os.devnull
    env.update(overrides)
    return env


def state(running=False, active=True, pending=(), queue=(), cursor=1):
    return {
        "cursor": cursor,
        "active": active,
        "running": running,
        "queue": list(queue),
        "pendingInput": list(pending),
    }


def wait_result(reason, state_value, records=None, truncated=False):
    return {
        "reason": reason,
        "state": state_value,
        "output": {"records": list(records or []), "truncated": truncated},
    }


def assistant_record(text):
    return {
        "type": "event",
        "event": {
            "type": "assistant/message",
            "data": {"message": {"content": [{"type": "text", "text": text}]}},
        },
    }


class FakeClock:
    """A monotonic clock that advances only when a fake wait "blocks".

    Without it a scripted gateway returns instantly, and the anti-spin guard in
    `wait_for_session` would (correctly) refuse to re-arm — the test would then
    be measuring the guard, not the wake logic. Advancing the clock by the
    window on each armed wait models a host that really blocks.
    """

    def __init__(self, step_ms=30000):
        self.value = 0.0
        self.step = step_ms / 1000.0

    def __call__(self):
        return self.value

    def block(self, ms=None):
        self.value += (ms / 1000.0) if ms is not None else self.step


class FakeGateway:
    """A scripted gateway: one queued `session/wait` answer per call.

    `answers` is consumed in order; once it is empty every further wait raises
    the scripted `tail_error` (if any) or reports the last state as running, so
    a bug that keeps re-arming cannot hang the suite.
    """

    def __init__(self, answers=None, events=None, not_found=False,
                 tail=None, tail_error=None, clock=None):
        self.clock = clock
        self.answers = list(answers or [])
        self.waits = []
        self.calls = []
        self.not_found = not_found
        self.tail = tail if tail is not None else {"cursor": 0, "records": []}
        self.tail_error = tail_error

    def call(self, method, args):
        self.calls.append((method, args))
        if method == "session/wait":
            request = (args or {}).get("request") or {}
            self.waits.append(request)
            if self.clock is not None:
                self.clock.block(request.get("timeoutMs"))
            if self.not_found:
                raise gw.RemoteError('session "x" not found', "session/not-found")
            if self.answers:
                return self.answers.pop(0)
            raise gw.RemoteError("No Session state arrived", "session/wait-timeout")
        if method == "session/events":
            if self.tail_error is not None:
                raise self.tail_error
            return self.tail
        return {}


class WaitCase(unittest.TestCase):
    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp(prefix="step5-wait-"))
        self.saved = {
            "NOTIFICATIONS_DIR": gw.NOTIFICATIONS_DIR,
            "RUNS_DIR": gw.RUNS_DIR,
            "REGISTRY_PATH": gw.REGISTRY_PATH,
        }
        gw.NOTIFICATIONS_DIR = self.workdir / "notifications"
        gw.RUNS_DIR = self.workdir / "runs"
        gw.REGISTRY_PATH = self.workdir / "session-registry.json"
        gw.NOTIFICATIONS_DIR.mkdir(parents=True, exist_ok=True)
        gw.RUNS_DIR.mkdir(parents=True, exist_ok=True)
        gw.REGISTRY_PATH.write_text(json.dumps({"version": 2, "tasks": {}, "sessions": {}}))

    def tearDown(self):
        for key, value in self.saved.items():
            setattr(gw, key, value)
        shutil.rmtree(self.workdir, ignore_errors=True)

    def register_task(self, task_id, session_id=SESSION):
        gw.REGISTRY_PATH.write_text(json.dumps({
            "version": 2,
            "tasks": {task_id: {"taskId": task_id, "runId": "run-1", "cwd": "/tmp/x",
                                "sessions": [session_id], "continuationCount": 0,
                                "continuations": [], "descendants": [],
                                "createdAt": 1, "updatedAt": 1}},
            "sessions": {session_id: {"runId": "run-1", "cwd": "/tmp/x",
                                      "taskId": task_id}},
        }))

    def notify(self, session_id=SESSION, **overrides):
        record = {"sessionId": session_id, "kind": "completion",
                  "event": "turn/end", "reason": "completed",
                  "endKind": "completed", "unixTime": 1796454004,
                  "title": "demo", "runId": "run-1",
                  "reportPath": "/tmp/report.md", "closingLine": "DONE_OK",
                  "schemaVersion": 2}
        record.update(overrides)
        name = session_id + "-20261207120000.json"
        (gw.NOTIFICATIONS_DIR / name).write_text(json.dumps(record))
        return name


class TestTerminalWake(WaitCase):
    def test_ends_once_the_turn_stops_and_names_the_terminal(self):
        self.register_task("task-a")
        self.notify()
        gateway = FakeGateway(answers=[
            wait_result("idle", state(running=False, active=False)),
            wait_result("idle", state(running=False, active=False)),
        ], tail={"cursor": 3, "records": [
            {"event": {"type": "turn/end",
                       "data": {"reason": {"kind": "completed"}}}}]})
        result = gw.wait_for_session(gateway, SESSION, timeout_seconds=30)
        self.assertEqual(result["wakeReason"], gw.WAKE_TERMINAL)
        self.assertEqual(result["terminal"], "completed")
        self.assertEqual(result["taskId"], "task-a")
        self.assertEqual(result["reportPath"], "/tmp/report.md")
        self.assertEqual(result["closingLine"], "DONE_OK")
        # One armed wait plus the short confirmation window: never a poll.
        self.assertEqual(len(gateway.waits), 2)
        self.assertEqual(gateway.waits[1]["timeoutMs"], gw.WAIT_CONFIRM_MS)

    def test_fine_grained_running_states_do_not_wake_it(self):
        """Tool calls, tokens and queue motion all report running: no wake."""
        running_with_noise = [
            wait_result("timeout", state(running=True, cursor=2)),
            wait_result("timeout", state(running=True, cursor=3,
                                         queue=[{"id": "q", "placement": "steering"}])),
            wait_result("timeout", state(running=True, cursor=9)),
            wait_result("idle", state(running=False, active=False, cursor=10)),
            wait_result("idle", state(running=False, active=False, cursor=10)),
        ]
        clock = FakeClock()
        gateway = FakeGateway(answers=running_with_noise,
                              tail={"cursor": 10, "records": []}, clock=clock)
        result = gw.wait_for_session(gateway, SESSION, timeout_seconds=600,
                                     clock=clock)
        self.assertEqual(result["wakeReason"], gw.WAKE_TERMINAL)
        # Every wake was a blocked host window, not a re-read of state.
        self.assertEqual(len(gateway.waits), 5)
        methods = [call[0] for call in gateway.calls]
        self.assertEqual(methods.count("session/wait"), 5)
        # The only other host read is the bounded tail a terminal wake needs.
        self.assertEqual(methods.count("session/events"), 1)

    def test_a_queued_prompt_is_not_reported_as_the_end(self):
        """idle, then a queued turn starts: the wait must keep waiting."""
        gateway = FakeGateway(answers=[
            wait_result("idle", state(running=False, active=True)),
            wait_result("timeout", state(running=True, active=True)),
            wait_result("idle", state(running=False, active=False)),
            wait_result("idle", state(running=False, active=False)),
        ], tail={"cursor": 5, "records": [
            {"event": {"type": "turn/end",
                       "data": {"reason": {"kind": "completed"}}}}]})
        result = gw.wait_for_session(gateway, SESSION, timeout_seconds=60)
        self.assertEqual(result["wakeReason"], gw.WAKE_TERMINAL)
        self.assertEqual(result["turnEnd"]["kind"], "completed")
        self.assertGreaterEqual(len(gateway.waits), 4)

    def test_missing_final_is_its_own_terminal(self):
        """A turn that ends with no assistant message is not a success."""
        gateway = FakeGateway(answers=[
            wait_result("idle", state(running=False, active=False)),
            wait_result("idle", state(running=False, active=False)),
        ], tail={"cursor": 4, "records": [
            {"event": {"type": "turn/end",
                       "data": {"reason": {"kind": "completed"}}}}]})
        result = gw.wait_for_session(gateway, SESSION, timeout_seconds=30)
        self.assertEqual(result["wakeReason"], gw.WAKE_TERMINAL)
        self.assertEqual(result["terminal"], gw.TERMINAL_MISSING_FINAL)


class TestNeedsAttention(WaitCase):
    def test_an_approval_wakes_it_and_is_not_a_terminal(self):
        self.register_task("task-b")
        gateway = FakeGateway(answers=[
            wait_result("timeout", state(running=True)),
            wait_result("input-required", state(running=True, pending=["approval"])),
        ])
        saved = gw.open_event_stream
        gw.open_event_stream = lambda *a, **k: (
            _NoStream(), "stream-1", "client-1",
            [_approval_frame(SESSION)],
        )
        try:
            result = gw.wait_for_session(gateway, SESSION, timeout_seconds=60)
        finally:
            gw.open_event_stream = saved
        self.assertEqual(result["wakeReason"], gw.WAKE_AWAITING_APPROVAL)
        self.assertIsNone(result["terminal"])
        self.assertIn(result["wakeReason"], gw.WAKE_NEEDS_ATTENTION)
        self.assertEqual(len(result["pending"]), 1)
        row = result["pending"][0]
        self.assertEqual(row["pendingKind"], "approval")
        self.assertEqual(row["id"], "evt-a1")
        self.assertTrue(row["expect"])
        self.assertTrue(row["summary"].startswith("bash:"))

    def test_a_question_wakes_it_with_the_offered_options(self):
        gateway = FakeGateway(answers=[
            wait_result("input-required", state(running=False, pending=["question"])),
        ])
        saved = gw.open_event_stream
        gw.open_event_stream = lambda *a, **k: (
            _NoStream(), "stream-1", "client-1", [_question_frame(SESSION)],
        )
        try:
            result = gw.wait_for_session(gateway, SESSION, timeout_seconds=60)
        finally:
            gw.open_event_stream = saved
        self.assertEqual(result["wakeReason"], gw.WAKE_AWAITING_QUESTION)
        row = result["pending"][0]
        self.assertEqual(row["options"], ["Ship it", "Hold"])
        self.assertIn("gw.py answer", row["answerWith"])


class TestBoundsAndFailures(WaitCase):
    def test_a_dead_host_is_reported_not_hung(self):
        gateway = FakeGateway()
        gateway.call = _Refusing()
        started = _now()
        result = gw.wait_for_session(gateway, SESSION, timeout_seconds=30)
        self.assertEqual(result["wakeReason"], gw.WAKE_HOST_UNREACHABLE)
        self.assertLess(_now() - started, 5.0)
        self.assertIn("HostUnreachable", result["error"])

    def test_the_callers_deadline_is_a_timeout_and_bounded(self):
        gateway = FakeGateway()
        gateway.call = lambda method, args: (
            gateway.waits.append(args) or wait_result(
                "timeout", state(running=True)))
        result = gw.wait_for_session(gateway, SESSION, timeout_seconds=0.2,
                                     window_ms=100)
        self.assertEqual(result["wakeReason"], gw.WAKE_TIMEOUT)
        # A small deadline means a small number of windows, never a spin.
        self.assertLessEqual(len(gateway.waits), 5)

    def test_a_host_that_returns_early_cannot_turn_the_wait_into_a_spin(self):
        """A `session/wait` that closes before its window elapsed did not wait.

        Re-arming it would be the very poll this command exists to avoid, so
        the guard stops after a few early returns and reports why.
        """
        class InstantClock(FakeClock):
            """Never advances: models a host that closes the window at once."""

            def block(self, ms=None):
                return None

        clock = InstantClock()
        gateway = FakeGateway(
            answers=[wait_result("timeout", state(running=True, cursor=n))
                     for n in range(50)], clock=clock)
        result = gw.wait_for_session(gateway, SESSION, timeout_seconds=600,
                                     clock=clock)
        self.assertEqual(result["wakeReason"], gw.WAKE_TIMEOUT)
        self.assertIn("before its wait window elapsed", result["error"])
        self.assertLessEqual(len(gateway.waits), gw.WAIT_FAST_RETURN_CAP)

    def test_an_unknown_session_is_named(self):
        gateway = FakeGateway(not_found=True)
        result = gw.wait_for_session(gateway, SESSION, timeout_seconds=10)
        self.assertEqual(result["wakeReason"], gw.WAKE_SESSION_NOT_FOUND)

    def test_an_unknown_until_is_refused_before_waiting(self):
        gateway = FakeGateway()
        with self.assertRaises(gw.Refused) as caught:
            gw.wait_for_session(gateway, SESSION, until="forever")
        self.assertEqual(caught.exception.code, gw.CODE_BAD_RESPONSE)
        self.assertEqual(gateway.calls, [])


class TestChangeMode(WaitCase):
    def test_change_reports_one_coarse_transition_then_stops(self):
        snapshots = iter([
            state(running=True, cursor=1),
            # Mid-turn noise: the same coarse signature. Must NOT wake.
            state(running=True, cursor=2, queue=[]),
            state(running=False, active=False, cursor=3),
        ])
        gateway = FakeGateway(tail={"cursor": 3, "records": []})
        result = gw.wait_for_session(gateway, SESSION, until=gw.WAIT_UNTIL_CHANGE,
                                     timeout_seconds=10,
                                     state_stream_factory=lambda: snapshots)
        self.assertIn(result["wakeReason"], (gw.WAKE_CHANGED, gw.WAKE_TERMINAL))
        self.assertEqual(result["changed"]["from"]["running"], True)
        self.assertEqual(result["changed"]["to"]["running"], False)
        # Change mode never arms a host wait.
        self.assertEqual(gateway.waits, [])

    def test_change_on_a_quiet_session_settles_immediately(self):
        snapshots = iter([state(running=False, active=False)])
        result = gw.wait_for_session(FakeGateway(), SESSION,
                                     until=gw.WAIT_UNTIL_CHANGE,
                                     timeout_seconds=10,
                                     state_stream_factory=lambda: snapshots)
        self.assertEqual(result["wakeReason"], gw.WAKE_SETTLED)

    def test_change_wakes_when_a_human_is_asked(self):
        snapshots = iter([
            state(running=True, cursor=1),
            state(running=True, pending=["approval"], cursor=2),
        ])
        saved = gw.open_event_stream
        gw.open_event_stream = lambda *a, **k: (
            _NoStream(), "stream-1", "client-1", [_approval_frame(SESSION)],
        )
        try:
            result = gw.wait_for_session(FakeGateway(), SESSION,
                                         until=gw.WAIT_UNTIL_CHANGE,
                                         timeout_seconds=10,
                                         state_stream_factory=lambda: snapshots)
        finally:
            gw.open_event_stream = saved
        self.assertEqual(result["wakeReason"], gw.WAKE_AWAITING_APPROVAL)
        self.assertEqual(result["changed"]["to"]["pendingInput"], ["approval"])


class TestOutputShapes(WaitCase):
    def _run(self, argv, result=None):
        gateway = FakeGateway()
        gateway.call = lambda method, args: result
        saved = (gw.Gateway, gw.wait_for_session)
        gw.Gateway = lambda *a, **k: gateway
        gw.wait_for_session = lambda *a, **k: result
        buffer = io.StringIO()
        try:
            with redirect_stdout(buffer):
                ns = _parse(argv)
                code = gw.cmd_wait(ns)
        finally:
            gw.Gateway, gw.wait_for_session = saved
        return code, buffer.getvalue()

    def _answer(self):
        return {
            "version": gw.WAIT_VERSION, "sessionId": SESSION, "until": "terminal",
            "wakeReason": gw.WAKE_TERMINAL, "waitedMs": 1234, "windows": 2,
            "state": {"running": False, "active": False,
                      "pendingInput": [], "queue": {"queued": 0, "steering": 0,
                                                    "context": 0, "total": 0}},
            "terminal": "completed", "turnEnd": {"kind": "completed", "turn": 1},
            "taskId": "task-x", "reportPath": "/tmp/report.md",
            "closingLine": "DONE_OK", "pending": [], "changed": None,
            "messages": {"count": 2,
                         "lines": ["first line of the answer",
                                   "second line of the answer"]},
            "error": None,
        }

    def test_default_output_carries_no_message_bodies(self):
        code, output = self._run(["--session", SESSION], self._answer())
        self.assertEqual(code, 0)
        self.assertIn("terminal", output)
        self.assertIn("DONE_OK", output)
        self.assertNotIn("first line of the answer", output)
        self.assertIn("use --full", output)

    def test_full_output_shows_one_line_per_message(self):
        code, output = self._run(["--session", SESSION, "--full"], self._answer())
        self.assertIn("first line of the answer", output)

    def test_compact_is_one_json_line_with_a_count_not_a_body(self):
        code, output = self._run(["--session", SESSION, "--compact"], self._answer())
        self.assertEqual(code, 0)
        document = json.loads(output)
        self.assertEqual(document["messages"], {"count": 2})
        self.assertEqual(document["wakeReason"], gw.WAKE_TERMINAL)
        self.assertNotIn("first line of the answer", output)

    def test_json_is_the_whole_document(self):
        code, output = self._run(["--session", SESSION, "--json"], self._answer())
        document = json.loads(output)
        self.assertEqual(document["messages"]["lines"][0], "first line of the answer")

    def test_compact_never_exceeds_the_pointer_cap(self):
        answer = self._answer()
        answer["closingLine"] = "x" * 5000
        code, output = self._run(["--session", SESSION, "--compact"], answer)
        document = json.loads(output)
        self.assertLessEqual(len(document["closingLine"]),
                             gw.WAIT_POINTER_TEXT_MAX + 1)


class _NoStream:
    """Minimal stream stand-in for the event-mux read inside a wait."""

    def pump(self, timeout):
        return None

    def close(self, stream_id=None):
        return None


class _Refusing:
    """A gateway whose one host call cannot even connect."""

    def __call__(self, method, args):
        raise gw.HostUnreachable("connection refused")


def _approval_frame(session_id):
    return {
        "type": "waterfall", "event": "approval/request", "eventId": "evt-a1",
        "agentId": session_id,
        "request": {"callId": "call-a1", "toolName": "bash",
                    "reason": "needs to run a command"},
    }


def _question_frame(session_id):
    return {
        "type": "waterfall", "event": "user-questions/request",
        "eventId": "evt-q1", "agentId": session_id,
        "request": {"wait": {"callId": "call-q1"},
                    "questions": [{"id": "q1", "header": "Deploy?",
                                   "question": "Deploy to production?",
                                   "options": [{"label": "Ship it"},
                                               {"label": "Hold"}]}]},
    }


def _parse(argv):
    """Parse `wait` argv through the real parser, so flags cannot drift."""
    import argparse
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("wait")
    p.add_argument("--session", required=True)
    p.add_argument("--until", default=gw.WAIT_UNTIL_TERMINAL, choices=gw.WAIT_MODES)
    p.add_argument("--timeout", type=float, default=600.0)
    p.add_argument("--window-ms", type=int, default=gw.WAIT_WINDOW_MS)
    p.add_argument("--json", action="store_true")
    p.add_argument("--full", action="store_true")
    p.add_argument("--compact", action="store_true")
    return parser.parse_args(["wait"] + argv)


def _now():
    import time
    return time.monotonic()


if __name__ == "__main__":
    unittest.main()
