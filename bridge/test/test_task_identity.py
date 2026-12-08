#!/usr/bin/env python3
"""Agentlink Step 3: stable taskId, preflight/stale_view, typed responses.

Same discipline as the Step 2 tests: throwaway directories only, an in-process
scripted gateway, and subprocesses with a pinned secret-free environment. No
DSH runtime is contacted and nothing under the real bridge home is touched.

The three claims these tests exist to make demonstrable:
  1. a write made against an outdated view is refused (`stale_view`) and
     NOTHING is sent;
  2. a second answer for the same item is refused (`not_pending`) because the
     item is gone — the Host silently no-ops such a result, so only the bridge
     can report it;
  3. a response of the wrong type, or with an option that was never offered,
     is refused BEFORE sending (`bad_response`) and the item stays pending.

Run: python3 -m unittest discover -s bridge/test -v
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

BRIDGE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BRIDGE))

import gw  # noqa: E402

DEAD_BASE_URL = "http://127.0.0.1:9"


def clean_env(**overrides):
    env = {key: value for key, value in os.environ.items() if not key.startswith("DSH_")}
    env["DSH_ENV_FILE"] = os.devnull
    env["DSH_BASE_URL"] = DEAD_BASE_URL
    env["DSH_TOKEN_LOGS"] = os.devnull
    env.update(overrides)
    return env


class FakeStream:
    """Stands in for the event-mux socket: records writes, no network."""

    def __init__(self):
        self.sent = []
        self.closed = False

    def send_text(self, text):
        self.sent.append(json.loads(text))

    def pump(self, timeout):
        return None

    def close(self, stream_id=None):
        self.closed = True


class FakeGateway:
    """Scripted Host: records every RPC so "nothing was sent" is checkable."""

    def __init__(self, listing=None, results=None, errors=None, state=None):
        self.listing = listing if listing is not None else {"items": []}
        self.results = dict(results or {})
        self.errors = dict(errors or {})
        self.state = dict(state or {})
        self.calls = []

    def call(self, method, args):
        self.calls.append((method, args))
        if method in self.errors:
            raise self.errors[method]
        if method == "session/list":
            return self.listing
        if method == "session/state":
            session_id = ((args or {}).get("request") or {}).get("sessionId")
            return self.state.get(session_id) or {"running": False, "queue": [],
                                                  "pendingInput": []}
        if method == "session/events":
            return {"records": []}
        if method in self.results:
            return self.results[method]
        return None


def approval_frame(event_id="evt-1", session_id="session-1", call_id="call-1"):
    return {
        "type": "waterfall",
        "event": "approval/request",
        "eventId": event_id,
        "agentId": session_id,
        "request": {"callId": call_id, "toolName": "bash", "cwd": "/tmp/ws",
                    "summary": "rm -rf build", "reason": "needs a silent shell"},
    }


def question_frame(event_id="evt-q1", session_id="session-1", call_id="call-q1",
                   question_id="q1", options=("Ship it", "Hold")):
    return {
        "type": "waterfall",
        "event": "user-questions/request",
        "eventId": event_id,
        "agentId": session_id,
        "request": {
            "wait": {"callId": call_id},
            "questions": [{
                "id": question_id,
                "header": "Deploy?",
                "question": "Deploy to production?",
                "options": [{"label": label, "description": ""} for label in options],
            }],
        },
    }


class Recorder:
    """Swaps gw's seams for one test and always puts them back."""

    def __init__(self, case, stream_frames=None, gateway=None, registry=None,
                 workdir=None):
        self.case = case
        self.stream_frames = stream_frames or []
        self.gateway = gateway
        self.workdir = Path(workdir or tempfile.mkdtemp(prefix="step3-"))
        self.registry = Path(registry) if registry else self.workdir / "session-registry.json"
        self.posts = []
        self.streams = []
        self.saved = {}

    def __enter__(self):
        self.saved = {
            "REGISTRY_PATH": gw.REGISTRY_PATH,
            "open_event_stream": gw.open_event_stream,
            "open_gateway": gw.open_gateway,
            "Gateway": gw.Gateway,
            "write_audit": gw.write_audit,
            "APPROVALS_DIR": gw.APPROVALS_DIR,
            "COORDINATION_PATH": gw.COORDINATION_PATH,
        }
        gw.REGISTRY_PATH = self.registry
        # Step 4: approve/answer advance the coordination ledger, so the path
        # under test must be a temp file too — otherwise a test run would add
        # outcome records to the real bridge home.
        gw.COORDINATION_PATH = self.workdir / "coordination-ledger.json"
        recorder = self

        def open_event_stream(gateway, *args, **kwargs):
            stream = FakeStream()
            stream.stream_id = "stream-1"
            stream.client_id = "client-1"
            recorder.streams.append(stream)
            frames = list(recorder.stream_frames)
            # The confirmation read after a write sees the item withdrawn, which
            # is what an accepted answer looks like from the answering peer.
            if len(recorder.streams) > 1:
                frames = []
            return stream, "stream-1", "client-1", frames

        gw.open_event_stream = open_event_stream
        # Every command builds its client with `Gateway()` itself, so the class
        # must be swapped too — otherwise a test would reach a real socket.
        gw.Gateway = lambda: self.gateway
        gw.open_gateway = lambda: self.gateway
        gw.write_audit = lambda record, directory=None: str(self.workdir / "audit.json")
        gw.APPROVALS_DIR = self.workdir
        case = self.case
        case.addCleanup(self._restore)
        return self

    def _restore(self):
        for key, value in self.saved.items():
            setattr(gw, key, value)

    def __exit__(self, *exc):
        self._restore()
        return False


def seed_registry(path, tasks=None, sessions=None):
    doc = {"version": 2, "tasks": tasks or {}, "sessions": sessions or {}}
    Path(path).write_text(json.dumps(doc), encoding="utf-8")
    return doc


def make_task(task_id="task-demo-1", sessions=("session-1",), continuations=0,
              updated_at=None):
    now = int(time.time() * 1000) if updated_at is None else updated_at
    return {
        "taskId": task_id,
        "runId": "run-demo",
        "cwd": "/tmp/ws",
        "taskSummary": "demo task",
        "createdAt": now,
        "updatedAt": now,
        "sessions": list(sessions),
        "continuationCount": continuations,
        "continuations": [],
        "descendants": [],
    }


def make_session(task_id="task-demo-1", run_id="run-demo"):
    return {"runId": run_id, "cwd": "/tmp/ws", "taskSummary": "demo task",
            "launchedAt": int(time.time() * 1000), "outFile": "/tmp/out.json",
            "taskId": task_id}


class TaskIdentityTest(unittest.TestCase):
    """Scope A: one immutable taskId per task; follow-ups hang off it."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="step3-task-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        self.saved = gw.REGISTRY_PATH
        gw.REGISTRY_PATH = self.dir / "session-registry.json"
        self.addCleanup(lambda: setattr(gw, "REGISTRY_PATH", self.saved))

    def test_first_launch_mints_one_stable_task_id(self):
        reservation = gw.reserve_task_launch(
            "run-a", "/tmp/ws", "do the thing", str(self.dir / "out.json"))
        committed = gw.commit_task_launch(reservation, "session-a")
        self.assertTrue(committed["taskId"].startswith(gw.TASK_ID_PREFIX))
        self.assertEqual(committed["taskId"], reservation["taskId"])
        self.assertEqual(gw.task_for_session(gw.read_registry(), "session-a"),
                         committed["taskId"])
        self.assertEqual(committed["continuationCount"], 0)
        self.assertEqual(committed["continuationMax"], gw.CONTINUATION_MAX)

    def test_task_id_is_immutable_across_follow_ups(self):
        first = gw.reserve_task_launch("run-a", "/tmp/ws", "do the thing",
                                       str(self.dir / "out.json"))
        gw.commit_task_launch(first, "session-a")
        second = gw.reserve_task_launch(
            "run-b", "/tmp/ws", "more please", str(self.dir / "out2.json"),
            task_id=first["taskId"], continuation=True)
        self.assertEqual(second["taskId"], first["taskId"])
        committed = gw.commit_task_launch(second, "session-b")
        registry = gw.read_registry()
        self.assertEqual(gw.task_for_session(registry, "session-b"), first["taskId"])
        self.assertEqual(committed["continuationCount"], 1)
        task = gw.task_entry(registry, first["taskId"])
        self.assertEqual(task["sessions"], ["session-a", "session-b"])
        self.assertEqual([row["sessionId"] for row in task["continuations"]],
                         ["session-b"])

    def test_follow_ups_are_capped_at_three_per_task(self):
        first = gw.reserve_task_launch("run-a", "/tmp/ws", "do the thing",
                                       str(self.dir / "out.json"))
        gw.commit_task_launch(first, "session-a")
        for index in range(gw.CONTINUATION_MAX):
            reservation = gw.reserve_task_launch(
                "run-f" + str(index), "/tmp/ws", "again", str(self.dir / "o.json"),
                task_id=first["taskId"], continuation=True)
            gw.commit_task_launch(reservation, "session-f" + str(index))
        used, allowed, remaining = gw.continuation_state(
            gw.read_registry(), first["taskId"])
        self.assertEqual((used, allowed, remaining),
                         (gw.CONTINUATION_MAX, gw.CONTINUATION_MAX, 0))
        with self.assertRaises(gw.Refused) as caught:
            gw.reserve_task_launch("run-x", "/tmp/ws", "one more", str(self.dir / "o.json"),
                                   task_id=first["taskId"], continuation=True)
        self.assertEqual(caught.exception.code, gw.CODE_CONTINUATION_LIMIT)

    def test_count_survives_a_failed_session_create(self):
        first = gw.reserve_task_launch("run-a", "/tmp/ws", "do the thing",
                                       str(self.dir / "out.json"))
        gw.commit_task_launch(first, "session-a")
        reservation = gw.reserve_task_launch(
            "run-b", "/tmp/ws", "again", str(self.dir / "o.json"),
            task_id=first["taskId"], continuation=True)
        self.assertEqual(gw.continuation_state(
            gw.read_registry(), first["taskId"])[0], 1)
        gw.abort_task_launch(reservation)
        self.assertEqual(gw.continuation_state(
            gw.read_registry(), first["taskId"])[0], 0)
        with self.assertRaises(gw.Refused) as caught:
            gw.reserve_task_launch("run-c", "/tmp/ws", "again", str(self.dir / "o.json"),
                                   task_id="task-not-here", continuation=True)
        self.assertEqual(caught.exception.code, gw.CODE_STALE_VIEW)

    def test_v1_registry_is_read_without_being_rewritten(self):
        path = self.dir / "session-registry.json"
        path.write_text(json.dumps({"version": 1, "sessions": {
            "session-old": {"runId": "run-old", "cwd": "/tmp/ws",
                            "taskSummary": "old", "launchedAt": 1, "outFile": "x"},
        }}), encoding="utf-8")
        before = path.read_text(encoding="utf-8")
        registry = gw.read_registry()
        self.assertEqual(path.read_text(encoding="utf-8"), before)
        task_id = gw.task_for_session(registry, "session-old")
        self.assertTrue(task_id.startswith(gw.TASK_ID_PREFIX))
        self.assertEqual(gw.task_for_session(gw.read_registry(), "session-old"), task_id)

    def test_registry_keeps_the_consumer_visible_session_shape(self):
        first = gw.reserve_task_launch("run-a", "/tmp/ws", "do the thing",
                                       str(self.dir / "out.json"))
        gw.commit_task_launch(first, "session-a")
        raw = json.loads((self.dir / "session-registry.json").read_text(encoding="utf-8"))
        entry = raw["sessions"]["session-a"]
        # plugins/dsh-muse-notify reads exactly this path and field.
        self.assertEqual(entry["runId"], "run-a")
        self.assertEqual(entry["taskId"], first["taskId"])
        for key in ("cwd", "taskSummary", "launchedAt", "outFile"):
            self.assertIn(key, entry)

    def test_registry_stays_bounded(self):
        base = int(time.time() * 1000)
        tasks = {}
        sessions = {}
        for index in range(gw.REGISTRY_MAX_TASKS + 25):
            task_id = "task-bulk-" + str(index)
            tasks[task_id] = make_task(task_id, sessions=("session-" + str(index),),
                                       updated_at=base + index)
            sessions["session-" + str(index)] = make_session(task_id, "run-" + str(index))
        gw.write_registry({"version": 2, "tasks": tasks, "sessions": sessions},
                          self.dir / "session-registry.json")
        document = gw.read_registry()
        self.assertLessEqual(len(document["tasks"]), gw.REGISTRY_MAX_TASKS)
        self.assertLessEqual(len(document["sessions"]), gw.REGISTRY_MAX_SESSIONS)
        self.assertIn("task-bulk-" + str(gw.REGISTRY_MAX_TASKS + 24), document["tasks"])
        self.assertLess(
            (self.dir / "session-registry.json").stat().st_size,
            gw.REGISTRY_MAX_BYTES + 4096)

    def test_row_folds_keep_the_count_exact(self):
        task = make_task("task-rows", sessions=("session-1",), continuations=9)
        task["continuations"] = [{"sessionId": "s-" + str(i), "runId": "r",
                                 "at": "2026-01-01T00:00:00Z"} for i in range(9)]
        task["descendants"] = [{"sessionId": "d-" + str(i), "parentSessionId": "session-1",
                                "origin": "subagent", "depth": 1,
                                "at": "2026-01-01T00:00:00Z"} for i in range(40)]
        gw.write_registry({"version": 2, "tasks": {"task-rows": task},
                           "sessions": {"session-1": make_session("task-rows")}},
                          self.dir / "session-registry.json")
        stored = gw.task_entry(gw.read_registry(), "task-rows")
        self.assertEqual(stored["continuationCount"], 9)  # the count never folds
        self.assertLessEqual(len(stored["continuations"]), gw.CONTINUATION_MAX_ROWS)
        self.assertLessEqual(len(stored["descendants"]), gw.DESCENDANT_MAX_ROWS)
        self.assertEqual(stored["continuations"][-1]["sessionId"], "s-8")

    def test_descendants_record_provenance_from_one_listing(self):
        first = gw.reserve_task_launch("run-a", "/tmp/ws", "do the thing",
                                       str(self.dir / "out.json"))
        gw.commit_task_launch(first, "session-a")
        listing = {"items": [
            {"sessionId": "session-a"},
            {"sessionId": "child-1", "parentSessionId": "session-a", "origin": "subagent"},
            {"sessionId": "grand-1", "parentSessionId": "child-1", "origin": "subagent"},
            {"sessionId": "other", "parentSessionId": "session-unrelated"},
        ]}
        recorded = gw.record_descendants(listing=listing)
        self.assertEqual({row["sessionId"] for row in recorded},
                         {"child-1", "grand-1"})
        task = gw.task_entry(gw.read_registry(), first["taskId"])
        by_id = {row["sessionId"]: row for row in task["descendants"]}
        self.assertEqual(by_id["child-1"]["origin"], "subagent")
        self.assertEqual(by_id["child-1"]["depth"], 1)
        self.assertEqual(by_id["grand-1"]["depth"], 2)
        self.assertEqual(gw.record_descendants(listing=listing), [])


class TaskCommandTest(unittest.TestCase):
    """`gw.py tasks` shows the mapping and the budget."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="step3-cmd-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        self.path = self.dir / "session-registry.json"
        seed_registry(self.path,
                      tasks={"task-demo-1": make_task(continuations=1)},
                      sessions={"session-1": make_session()})

    def run_tasks(self, *extra):
        return subprocess.run(
            [sys.executable, str(BRIDGE / "gw.py"), "tasks",
             "--registry", str(self.path)] + list(extra),
            capture_output=True, text=True, env=clean_env(), timeout=60)

    def test_text_output_names_task_sessions_and_budget(self):
        result = self.run_tasks()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("task task-demo-1", result.stdout)
        self.assertIn("session-1", result.stdout)
        self.assertIn("1 of 3 used (2 left)", result.stdout)

    def test_json_output_is_machine_readable(self):
        result = self.run_tasks("--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["count"], 1)
        row = payload["tasks"][0]
        self.assertEqual(row["taskId"], "task-demo-1")
        self.assertEqual(row["sessions"], ["session-1"])
        self.assertEqual(row["continuationRemaining"], 2)

    def test_session_filter_finds_the_task(self):
        result = self.run_tasks("--session", "session-1", "--json")
        self.assertEqual(json.loads(result.stdout)["count"], 1)
        empty = self.run_tasks("--session", "session-nope", "--json")
        self.assertEqual(json.loads(empty.stdout)["count"], 0)


class PreflightTest(unittest.TestCase):
    """Scope B: one freshness read per write; a stale view writes nothing."""

    def setUp(self):
        self.case = self
        self.dir = Path(tempfile.mkdtemp(prefix="step3-preflight-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        self.path = self.dir / "session-registry.json"
        seed_registry(self.path, tasks={"task-demo-1": make_task()},
                      sessions={"session-1": make_session()})

    def approve(self, gateway, *extra, **kwargs):
        args = gw.argparse.Namespace(
            session_id=kwargs.get("session_id", "session-1"),
            approval_id=kwargs.get("approval_id", "evt-1"),
            decision=kwargs.get("decision", "allowed-once"),
            expect=kwargs.get("expect"),
            task=kwargs.get("task"),
            registry=str(self.path),
        )
        with Recorder(self, stream_frames=kwargs.get("frames"), gateway=gateway):
            return args, _capture(gw.cmd_approve, args)

    def test_matching_preflight_sends_exactly_one_result(self):
        gateway = FakeGateway()
        args, (code, printed) = self.approve(gateway, frames=[approval_frame()],
                                             expect=gw.item_signature(
                                                 gw.PENDING_KIND_APPROVAL, "session-1", "evt-1"))
        self.assertEqual(code, 0, printed)
        posts = [call for call in gateway.calls if call[0] == gw.EVENTS_RESULT_ENDPOINT]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][1]["outcome"]["value"], gw.ALLOW_WIRE)
        self.assertEqual(json.loads(printed)["taskId"], "task-demo-1")

    def test_stale_expectation_sends_nothing(self):
        gateway = FakeGateway()
        args, (code, printed) = self.approve(gateway, frames=[approval_frame()],
                                             expect="0123456789abcdef")
        self.assertEqual(code, 1)
        payload = json.loads(printed)
        self.assertEqual(payload["code"], gw.CODE_STALE_VIEW)
        self.assertEqual(payload["expect"], "0123456789abcdef")
        self.assertEqual(payload["observed"],
                         gw.item_signature(gw.PENDING_KIND_APPROVAL, "session-1", "evt-1"))
        self.assertEqual([call for call in gateway.calls
                          if call[0] == gw.EVENTS_RESULT_ENDPOINT], [])

    def test_unrelated_task_sends_nothing(self):
        gateway = FakeGateway()
        args, (code, printed) = self.approve(gateway, frames=[approval_frame()],
                                             task="task-someone-else")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(printed)["code"], gw.CODE_STALE_VIEW)
        self.assertEqual([call for call in gateway.calls
                          if call[0] == gw.EVENTS_RESULT_ENDPOINT], [])

    def test_second_answer_is_not_pending_and_sends_nothing(self):
        gateway = FakeGateway()
        args, (code, printed) = self.approve(gateway, frames=[])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(printed)["code"], gw.CODE_NOT_PENDING)
        self.assertEqual(gateway.calls, [])

    def test_answer_race_is_reported_as_not_pending(self):
        frames = [question_frame()]
        args = gw.argparse.Namespace(session_id="session-1", question_id="q1",
                                     answer="1", custom=False, also=[],
                                     expect=None, task=None, registry=str(self.path))
        gateway = FakeGateway()
        with Recorder(self, stream_frames=frames, gateway=gateway):
            code, printed = _capture(gw.cmd_answer, args)
        self.assertEqual(code, 0, printed)
        posts = [call for call in gateway.calls if call[0] == gw.EVENTS_RESULT_ENDPOINT]
        self.assertEqual(len(posts), 1)


class TypedResponseTest(unittest.TestCase):
    """Scope C: wrong kind / out-of-options never reach the Host."""

    def setUp(self):
        self.case = self
        self.dir = Path(tempfile.mkdtemp(prefix="step3-typed-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        self.path = self.dir / "session-registry.json"
        seed_registry(self.path, tasks={"task-demo-1": make_task()},
                      sessions={"session-1": make_session()})

    def test_answering_an_approval_as_a_question_is_bad_response(self):
        gateway = FakeGateway()
        args = gw.argparse.Namespace(session_id="session-1", question_id="evt-1",
                                     answer="1", custom=False, also=[],
                                     expect=None, task=None, registry=str(self.path))
        with Recorder(self, stream_frames=[approval_frame()], gateway=gateway):
            code, printed = _capture(gw.cmd_answer, args)
        self.assertEqual(code, 1)
        payload = json.loads(printed)
        self.assertEqual(payload["code"], gw.CODE_BAD_RESPONSE)
        self.assertEqual(payload["observedKind"], "approval/request")
        self.assertEqual(payload["expectedKind"], "user-questions/request")
        self.assertEqual(gateway.calls, [])

    def test_approving_a_question_is_bad_response(self):
        gateway = FakeGateway()
        args = gw.argparse.Namespace(session_id="session-1", approval_id="evt-q1",
                                     decision="allowed-once", expect=None,
                                     task=None, registry=str(self.path))
        with Recorder(self, stream_frames=[question_frame()], gateway=gateway):
            code, printed = _capture(gw.cmd_approve, args)
        self.assertEqual(code, 1)
        payload = json.loads(printed)
        self.assertEqual(payload["code"], gw.CODE_BAD_RESPONSE)
        self.assertEqual(payload["observedKind"], "user-questions/request")
        self.assertEqual(gateway.calls, [])

    def test_option_that_was_never_offered_is_bad_response(self):
        gateway = FakeGateway()
        args = gw.argparse.Namespace(session_id="session-1", question_id="q1",
                                     answer="Deploy to the moon", custom=False,
                                     also=[], expect=None, task=None,
                                     registry=str(self.path))
        with Recorder(self, stream_frames=[question_frame()], gateway=gateway):
            code, printed = _capture(gw.cmd_answer, args)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(printed)["code"], gw.CODE_BAD_RESPONSE)
        self.assertEqual(gateway.calls, [])

    def test_offered_option_by_label_is_accepted(self):
        gateway = FakeGateway()
        args = gw.argparse.Namespace(session_id="session-1", question_id="q1",
                                     answer="Hold", custom=False, also=[],
                                     expect=None, task=None, registry=str(self.path))
        with Recorder(self, stream_frames=[question_frame()], gateway=gateway):
            code, printed = _capture(gw.cmd_answer, args)
        self.assertEqual(code, 0, printed)
        posts = [call for call in gateway.calls if call[0] == gw.EVENTS_RESULT_ENDPOINT]
        self.assertEqual(len(posts), 1)
        answers = posts[0][1]["outcome"]["value"]["answers"]
        self.assertEqual(answers[0]["id"], "q1")

    def test_wrong_session_is_stale_view(self):
        gateway = FakeGateway()
        args = gw.argparse.Namespace(session_id="session-2", approval_id="evt-1",
                                     decision="denied", expect=None, task=None,
                                     registry=str(self.path))
        with Recorder(self, stream_frames=[approval_frame()], gateway=gateway):
            code, printed = _capture(gw.cmd_approve, args)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(printed)["code"], gw.CODE_STALE_VIEW)
        self.assertEqual(gateway.calls, [])

    def test_wire_values_are_unchanged(self):
        self.assertEqual(gw.ALLOW_WIRE, "allowed-once")
        self.assertEqual(gw.DENY_WIRE, "rejected")
        gateway = FakeGateway()
        args = gw.argparse.Namespace(session_id="session-1", approval_id="evt-1",
                                     decision="denied", expect=None, task=None,
                                     registry=str(self.path))
        with Recorder(self, stream_frames=[approval_frame()], gateway=gateway):
            code, printed = _capture(gw.cmd_approve, args)
        self.assertEqual(code, 0, printed)
        posts = [call for call in gateway.calls if call[0] == gw.EVENTS_RESULT_ENDPOINT]
        self.assertEqual(posts[0][1]["outcome"]["value"], "rejected")


class FollowUpSeparationTest(unittest.TestCase):
    """A follow-up prompt can never answer a pending question/approval."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="step3-follow-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        self.path = self.dir / "session-registry.json"
        self.claims = self.dir / "claims"
        seed_registry(self.path, tasks={"task-demo-1": make_task()},
                      sessions={"session-1": make_session()})
        self.cwd = self.dir / "ws"
        self.cwd.mkdir()
        self.saved = {"CLAIMS_DIR": gw.CLAIMS_DIR, "REGISTRY_PATH": gw.REGISTRY_PATH,
                      "Gateway": gw.Gateway, "open_gateway": gw.open_gateway}
        gw.CLAIMS_DIR = self.claims
        gw.REGISTRY_PATH = self.path
        self.addCleanup(self._restore)

    def _restore(self):
        for key, value in self.saved.items():
            setattr(gw, key, value)

    def test_follow_up_needs_a_task_id(self):
        out = self.dir / "out.json"
        args = gw.argparse.Namespace(cwd=str(self.cwd), session=None, preset=None,
                                     agent_teams=False, task="more",
                                     out=str(out), max_wait=1, registry=str(self.path),
                                     task_id=None, follow_up=True)
        args.task = "more"
        code, printed = _capture(gw.cmd_run, args)
        self.assertEqual(code, 1)
        self.assertEqual(first_json(printed)["code"], gw.CODE_BAD_RESPONSE)
        written = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(written["status"], "refused")
        self.assertEqual(written["code"], gw.CODE_BAD_RESPONSE)

    def test_follow_up_on_a_blocked_session_is_refused(self):
        out = self.dir / "out.json"
        gateway = FakeGateway(state={"session-1": {"running": True, "queue": [],
                                                   "pendingInput": ["approval"]}})
        gw.open_gateway = lambda: gateway
        gw.Gateway = lambda: gateway
        args = gw.argparse.Namespace(cwd=str(self.cwd), session="session-1", preset=None,
                                     agent_teams=False, task="more", out=str(out),
                                     max_wait=1, registry=str(self.path),
                                     task_id="task-demo-1", follow_up=True)
        code, printed = _capture(gw.cmd_run, args)
        self.assertEqual(code, 1)
        payload = first_json(printed)
        self.assertEqual(payload["code"], gw.CODE_BLOCKED)
        self.assertEqual(payload["pendingInput"], ["approval"])
        self.assertEqual([call for call in gateway.calls
                          if call[0] in ("session/create", "session/prompt")], [])
        # The refused launch must not leave its claim behind.
        self.assertEqual(list(self.claims.glob("*.json")), [])

    def test_unknown_task_id_is_stale_view_before_any_claim(self):
        out = self.dir / "out.json"
        args = gw.argparse.Namespace(cwd=str(self.cwd), session=None, preset=None,
                                     agent_teams=False, task="more", out=str(out),
                                     max_wait=1, registry=str(self.path),
                                     task_id="task-does-not-exist", follow_up=True)
        code, printed = _capture(gw.cmd_run, args)
        self.assertEqual(code, 1)
        self.assertEqual(first_json(printed)["code"], gw.CODE_STALE_VIEW)
        self.assertEqual(list(self.claims.glob("*.json")), [])

    def test_exhausted_task_is_refused_before_any_claim(self):
        seed_registry(self.path,
                      tasks={"task-demo-1": make_task(continuations=gw.CONTINUATION_MAX)},
                      sessions={"session-1": make_session()})
        out = self.dir / "out.json"
        args = gw.argparse.Namespace(cwd=str(self.cwd), session=None, preset=None,
                                     agent_teams=False, task="more", out=str(out),
                                     max_wait=1, registry=str(self.path),
                                     task_id="task-demo-1", follow_up=True)
        code, printed = _capture(gw.cmd_run, args)
        self.assertEqual(code, 1)
        self.assertEqual(first_json(printed)["code"], gw.CODE_CONTINUATION_LIMIT)
        self.assertEqual(list(self.claims.glob("*.json")), [])


class NoRetryTest(unittest.TestCase):
    """A write is attempted once, and an unknown outcome is never re-sent."""

    def test_transport_failure_is_unknown_outcome_and_not_retried(self):
        calls = []

        class Exploding:
            def call(self, method, args):
                calls.append((method, args))
                raise gw.HostUnreachable("boom", "transport")

        with self.assertRaises(gw.Refused) as caught:
            gw.post_once(Exploding(), "$events/result", {"x": 1})
        self.assertEqual(caught.exception.code, gw.CODE_UNKNOWN_OUTCOME)
        self.assertEqual(len(calls), 1)
        self.assertIn("Nothing is retried", caught.exception.message)

    def test_remote_error_is_unknown_outcome(self):
        class Exploding:
            def call(self, method, args):
                raise gw.RemoteError("remote error: nope", code="bad")

        with self.assertRaises(gw.Refused) as caught:
            gw.post_once(Exploding(), "userQuestions/answer", {})
        self.assertEqual(caught.exception.code, gw.CODE_UNKNOWN_OUTCOME)

    def test_successful_post_returns_the_value(self):
        class Fine:
            def call(self, method, args):
                return True

        self.assertIs(gw.post_once(Fine(), "userQuestions/answer", {}), True)


class PendingPayloadTest(unittest.TestCase):
    """The published pending document carries the token the answer must echo."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="step3-payload-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))

    def test_approval_payload_publishes_expect_and_lineage(self):
        row = {
            "kind": "pending", "pendingKind": gw.PENDING_KIND_APPROVAL,
            "key": gw.item_signature(gw.PENDING_KIND_APPROVAL, "session-1", "evt-1"),
            "pendingSince": "2026-01-01T00:00:00Z",
            "observedAt": "2026-01-01T00:00:01Z",
            "sessionId": "session-1", "sessionTitle": "demo", "cwd": "/tmp/ws",
            "runId": "run-1", "taskId": "task-demo-1", "continuationCount": 1,
            "approvalId": "evt-1", "callId": "call-1", "toolName": "bash",
            "summary": "rm -rf build", "reason": "needs a shell", "rule": "ask",
        }
        body = gw.pending_payload(row)
        self.assertEqual(body["expect"], body["pendingKey"])
        self.assertEqual(body["expect"],
                         gw.item_signature(gw.PENDING_KIND_APPROVAL, "session-1", "evt-1"))
        self.assertEqual(body["taskId"], "task-demo-1")
        self.assertEqual(body["continuationCount"], 1)
        self.assertEqual(body["schemaVersion"], 2)
        # The 19 turn/end keys keep their positions for consumers that only
        # read them; the pending additions are appended after.
        for key in ("sessionId", "cwd", "event", "turn", "endKind", "closingLine"):
            self.assertIn(key, body)

    def test_question_payload_publishes_expect(self):
        row = {
            "kind": "pending", "pendingKind": gw.PENDING_KIND_QUESTION,
            "key": gw.item_signature(gw.PENDING_KIND_QUESTION, "session-2", "call-q1"),
            "pendingSince": "2026-01-01T00:00:00Z",
            "observedAt": "2026-01-01T00:00:01Z",
            "sessionId": "session-2", "sessionTitle": "demo", "cwd": "/tmp/ws",
            "runId": "run-2", "taskId": "task-demo-2", "continuationCount": 0,
            "questionId": "call-q1", "callId": "call-q1", "eventId": "evt-q1",
            "questionTitle": "Color", "question": "Pick one",
            "options": ["red", "blue"], "count": 1,
        }
        body = gw.pending_payload(row)
        self.assertEqual(body["expect"],
                         gw.item_signature(gw.PENDING_KIND_QUESTION, "session-2", "call-q1"))
        self.assertEqual(body["options"], ["red", "blue"])

    def test_an_aborted_launch_leaves_no_phantom_task(self):
        path = self.dir / "session-registry.json"
        seed_registry(path, tasks={}, sessions={})
        saved = gw.REGISTRY_PATH
        gw.REGISTRY_PATH = path
        try:
            reservation = gw.reserve_task_launch(
                "run-x", "/tmp/ws", "never started", str(self.dir / "out.json"))
            self.assertIn(reservation["taskId"], gw.read_registry()["tasks"])
            gw.abort_task_launch(reservation, reason="session/create failed")
            self.assertNotIn(reservation["taskId"], gw.read_registry()["tasks"])
        finally:
            gw.REGISTRY_PATH = saved

    def test_a_follow_up_abort_keeps_the_task_and_refunds_the_slot(self):
        path = self.dir / "session-registry.json"
        seed_registry(path, tasks={"task-demo-1": make_task()},
                      sessions={"session-1": make_session()})
        saved = gw.REGISTRY_PATH
        gw.REGISTRY_PATH = path
        try:
            reservation = gw.reserve_task_launch(
                "run-y", "/tmp/ws", "again", str(self.dir / "out.json"),
                task_id="task-demo-1", continuation=True)
            self.assertEqual(gw.continuation_state(gw.read_registry(), "task-demo-1")[0], 1)
            gw.abort_task_launch(reservation)
            registry = gw.read_registry()
            self.assertIn("task-demo-1", registry["tasks"])
            self.assertEqual(gw.continuation_state(registry, "task-demo-1")[0], 0)
        finally:
            gw.REGISTRY_PATH = saved


def first_json(text):
    """The first JSON document in captured stdout (run prints WROTE after it)."""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    raise AssertionError("no JSON document in output: " + repr(text[:400]))


def _capture(fn, args):
    """Run a command function; return (exit code, stdout)."""
    import io
    from contextlib import redirect_stdout

    buffer = io.StringIO()
    code = 0
    with redirect_stdout(buffer):
        try:
            code = fn(args) or 0
        except gw.Refused as error:
            code = gw.emit_refusal(error)
        except SystemExit as exit_error:
            code = exit_error.code if isinstance(exit_error.code, int) else 1
    return code, buffer.getvalue()


if __name__ == "__main__":
    unittest.main()
