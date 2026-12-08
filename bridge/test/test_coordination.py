#!/usr/bin/env python3
"""Agentlink Step 4: pointer-only ledger, cursor, and explicit gap reporting.

The three things these tests exist to make demonstrable:

  1. POINTERS ONLY — a coordination record can only ever hold ids, cursors,
     timestamps and status codes. A prompt body, a tool argument or an
     assistant message text cannot be recorded, even when it is handed in.
  2. NO DOUBLE EFFECT — processing the same completion (or pending) twice is
     mechanically detectable: the second read reports `already_processed`,
     writes nothing, and does not move the cursor.
  3. NO SILENT GAP — a window that cannot be replayed is refused with
     `unrecoverable_gap` / `cursor_expired` / `cursor_ahead`, and a turn that
     ended with no assistant message is `terminal_missing_final` instead of an
     empty success.

Same discipline as the Step 2/3 tests: throwaway directories only, an
in-process scripted gateway, and subprocesses with a pinned secret-free
environment. Nothing under the real bridge home is touched — every ledger write
in this file names its own path.

Run: python3 -m unittest discover -s bridge/test -v
"""
import json
import os
import shutil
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


def _capture(fn, args):
    """Run a command function; return (exit code, output)."""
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


class LedgerCase(unittest.TestCase):
    """A temp directory plus the ledger helpers, with nothing global changed."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="step4-coord-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        self.path = self.dir / "coordination-ledger.json"

    def add(self, dedupe, stream="completion", kind="completion", **extra):
        return gw.append_coordination_many(
            [dict({"stream": stream, "kind": kind, "dedupe": dedupe}, **extra)],
            path=self.path,
        )

    def read(self):
        return gw.read_coordination(self.path)

    def tight_caps(self, entries=20, byte_budget=8192):
        """Shrink the caps for this test only.

        The fold code is the same at any cap, so exercising it at 20 records
        instead of 1000 proves the mechanism without a 40 s test run.
        """
        saved = {"COORDINATION_MAX_ENTRIES": gw.COORDINATION_MAX_ENTRIES,
                 "COORDINATION_MAX_BYTES": gw.COORDINATION_MAX_BYTES}
        gw.COORDINATION_MAX_ENTRIES = entries
        gw.COORDINATION_MAX_BYTES = byte_budget

        def restore():
            for key, value in saved.items():
                setattr(gw, key, value)

        self.addCleanup(restore)
        return entries


class PointerOnlyTest(LedgerCase):
    """Scope A: the ledger stores pointers, never bodies."""

    def test_body_fields_cannot_enter_the_ledger(self):
        gw.append_coordination_many(
            [
                {
                    "stream": "completion",
                    "kind": "completion",
                    "dedupe": "session-1:1",
                    "at": 1796000000000,
                    "sessionId": "session-1",
                    "turn": 1,
                    "status": "completed",
                    # None of these may be stored: they are bodies.
                    "prompt": "read the file and rewrite every module you find",
                    "final_texts": ["a whole assistant message " * 100],
                    "toolArgs": {"command": "rm -rf build"},
                    "lastAssistantMessage": "ALL DONE, here is the whole body",
                }
            ],
            path=self.path,
        )
        entry = self.read()["entries"][0]
        # Every stored key is an allow-listed pointer; nothing else can appear.
        self.assertLessEqual(set(entry), set(gw.COORDINATION_POINTER_KEYS))
        self.assertEqual(entry["sessionId"], "session-1")
        self.assertEqual(entry["turn"], 1)
        raw = self.path.read_text(encoding="utf-8")
        for body in ("rewrite every module", "whole assistant message", "rm -rf build",
                     "ALL DONE"):
            self.assertNotIn(body, raw)

    def test_a_long_pointer_is_truncated_not_stored_whole(self):
        self.add("session-1:1", reportPath="/tmp/" + "x" * 5000)
        entry = self.read()["entries"][0]
        self.assertEqual(len(entry["reportPath"]), gw.COORDINATION_FIELD_MAX)

    def test_an_unknown_stream_is_rejected_not_recorded(self):
        result = self.add("session-1:1", stream="assistant-chunk")
        self.assertEqual(result["results"]["session-1:1"]["status"], "rejected")
        self.assertEqual(result["cursor"], 0)
        self.assertFalse(self.path.exists())

    def test_a_run_file_records_pointers_instead_of_the_final_message(self):
        """`gw.py run` must write `final` pointers, never `final_texts`."""
        workdir = self.dir / "run"
        workdir.mkdir()
        out = workdir / "gw-120000.json"
        saved = {"CLAIMS_DIR": gw.CLAIMS_DIR, "REGISTRY_PATH": gw.REGISTRY_PATH,
                 "Gateway": gw.Gateway, "open_gateway": gw.open_gateway}
        gw.CLAIMS_DIR = workdir / "claims"
        gw.REGISTRY_PATH = workdir / "session-registry.json"

        class Scripted:
            def call(self, method, args):
                if method == "session/create":
                    return {"sessionId": "session-run-1"}
                if method == "session/events":
                    return {"records": []}
                if method == "session/state":
                    return {"running": False, "queue": [], "pendingInput": []}
                return None

        gw.Gateway = Scripted
        gw.open_gateway = lambda: Scripted()
        self.addCleanup(lambda: [setattr(gw, key, value) for key, value in saved.items()])
        args = gw.argparse.Namespace(
            cwd=str(workdir), session=None, preset=None, agent_teams=False,
            task="do the thing", out=str(out), max_wait=1,
            registry=str(gw.REGISTRY_PATH), task_id=None, follow_up=False,
        )
        code, printed = _capture(gw.cmd_run, args)
        self.assertEqual(code, 0, printed)
        written = json.loads(out.read_text(encoding="utf-8"))
        self.assertNotIn("final_texts", written)
        self.assertIn("final", written)
        self.assertEqual(set(written["final"]),
                         {"reportPath", "closingLine", "chars", "messages", "sha1"})
        self.assertEqual(written["final"]["messages"], 0)
        # No assistant message at all is its own terminal, not an empty success.
        self.assertEqual(written["final_terminal"], gw.TERMINAL_MISSING_FINAL)


class DedupeTest(LedgerCase):
    """Scope B: a repeated read is mechanically `already_processed`."""

    def test_the_same_completion_twice_records_once(self):
        first = self.add("session-1:1", at=1796000000000, sessionId="session-1")
        second = self.add("session-1:1", at=1796000000000, sessionId="session-1")
        self.assertEqual(first["results"]["session-1:1"]["status"], "recorded")
        self.assertEqual(second["results"]["session-1:1"]["status"], "already_processed")
        self.assertFalse(second["written"])
        document = self.read()
        self.assertEqual(len(document["entries"]), 1)
        self.assertEqual(document["cursor"], 1)
        self.assertEqual(document["count"], 1)

    def test_a_repeated_read_does_not_rewrite_the_file(self):
        self.add("session-1:1")
        before = self.path.stat().st_mtime_ns
        self.add("session-1:1")
        self.assertEqual(self.path.stat().st_mtime_ns, before)

    def test_an_empty_or_duplicate_batch_never_creates_the_file(self):
        result = gw.append_coordination_many([], path=self.path)
        self.assertFalse(result["written"])
        self.assertFalse(self.path.exists())
        # A duplicate of an item that was never written is still not a write.
        result = gw.append_coordination_many([{"stream": "completion",
                                              "dedupe": "", "at": 1}], path=self.path)
        self.assertFalse(result["written"])
        self.assertFalse(self.path.exists())

    def test_one_batch_with_a_repeated_key_records_it_once(self):
        result = gw.append_coordination_many(
            [{"stream": "completion", "dedupe": "session-1:1",
              "at": int(time.time() * 1000)},
             {"stream": "completion", "dedupe": "session-1:1",
              "at": int(time.time() * 1000)}],
            path=self.path,
        )
        self.assertEqual(len(result["created"]), 1)
        self.assertEqual(len(self.read()["entries"]), 1)

    def test_a_folded_record_still_dedupes(self):
        """Folding must not resurrect a duplicate: the hash is remembered."""
        cap = self.tight_caps(entries=5)
        for index in range(cap + 2):
            self.add("session-1:" + str(index), at=1796000000000 + index)
        document = self.read()
        self.assertGreater(document["folded"]["records"], 0)
        again = self.add("session-1:0", at=1796000000000)
        self.assertEqual(again["results"]["session-1:0"]["status"], "already_processed")
        self.assertEqual(again["results"]["session-1:0"]["cursor"], None)

    def test_completion_identity_is_the_same_function_on_both_sides(self):
        record = {"sessionId": "session-1", "turn": 2, "endedAt": 1796000000123}
        self.assertEqual(gw.completion_dedupe(record), "session-1:2")
        no_turn = {"sessionId": "session-1", "turn": None, "endedAt": 1796000000123}
        self.assertEqual(gw.completion_dedupe(no_turn), "session-1:1796000000123")

    def test_observe_completions_reports_the_repeat(self):
        record = {"sessionId": "session-1", "turn": 1, "endedAt": 1796000000000,
                  "terminal": "completed", "taskId": "task-1", "runId": "gw-120000",
                  "reportPath": "/tmp/report.md"}
        first = gw.observe_completions([record], path=self.path)
        second = gw.observe_completions([record], path=self.path)
        status = gw._ledger_status(second, gw.completion_dedupe(record))
        self.assertTrue(gw._ledger_status(first, gw.completion_dedupe(record))["recorded"])
        self.assertFalse(status["recorded"])
        self.assertEqual(status["status"], "already_processed")
        entry = self.read()["entries"][0]
        self.assertEqual(entry["taskId"], "task-1")
        self.assertEqual(entry["runId"], "gw-120000")
        self.assertEqual(entry["reportPath"], "/tmp/report.md")


class GapTest(LedgerCase):
    """Scope B: a window that cannot be replayed is refused, never empty."""

    def test_a_clean_window_reads_normally(self):
        self.add("session-1:1")
        self.add("session-1:2")
        window = gw.coordination_window(since_cursor=1, path=self.path)
        self.assertEqual(window["cursor"], 2)
        self.assertEqual([entry["cursor"] for entry in window["entries"]], [2])
        self.assertIsNone(window["gap"])
        self.assertEqual(window["retained"]["from"], 1)

    def test_a_folded_away_record_is_unrecoverable_gap(self):
        cap = self.tight_caps(entries=5)
        for index in range(cap + 2):
            self.add("session-1:" + str(index), at=1796000000000 + index)
        document = self.read()
        self.assertGreater(document["foldedThroughCursor"], 0)
        with self.assertRaises(gw.Refused) as caught:
            gw.coordination_window(since_cursor=0, path=self.path)
        self.assertEqual(caught.exception.code, gw.CODE_UNRECOVERABLE_GAP)
        self.assertEqual(caught.exception.detail["retainedFrom"],
                         document["foldedThroughCursor"] + 1)

    def test_a_cursor_behind_retention_is_cursor_expired(self):
        old = int(time.time() * 1000) - gw.COORDINATION_RETENTION_MS - 86400000
        self.add("session-1:old-1", at=old)
        self.add("session-1:old-2", at=old + 1)
        self.add("session-1:fresh", at=int(time.time() * 1000))
        document = self.read()
        self.assertEqual(document["expiredThroughCursor"], 2)
        with self.assertRaises(gw.Refused) as caught:
            gw.coordination_window(since_cursor=0, path=self.path)
        self.assertEqual(caught.exception.code, gw.CODE_CURSOR_EXPIRED)
        self.assertEqual(caught.exception.detail["expiredThroughCursor"], 2)
        # Right at the retained edge the read succeeds.
        window = gw.coordination_window(since_cursor=2, path=self.path)
        self.assertEqual([entry["cursor"] for entry in window["entries"]], [3])

    def test_a_cursor_beyond_the_high_water_mark_is_cursor_ahead(self):
        self.add("session-1:1")
        with self.assertRaises(gw.Refused) as caught:
            gw.coordination_window(since_cursor=99, path=self.path)
        self.assertEqual(caught.exception.code, gw.CODE_CURSOR_AHEAD)
        self.assertEqual(caught.exception.detail["highWater"], 1)

    def test_an_empty_ledger_reads_as_empty_not_as_a_gap(self):
        window = gw.coordination_window(since_cursor=0, path=self.path)
        self.assertEqual(window["entries"], [])
        self.assertEqual(window["cursor"], 0)
        self.assertIsNone(window["gap"])

    def test_a_stream_filter_never_hides_a_gap(self):
        cap = self.tight_caps(entries=5)
        for index in range(cap + 2):
            self.add("session-1:" + str(index), at=1796000000000 + index)
        with self.assertRaises(gw.Refused) as caught:
            gw.coordination_window(since_cursor=0, stream="pending", path=self.path)
        self.assertEqual(caught.exception.code, gw.CODE_UNRECOVERABLE_GAP)


class CapTest(LedgerCase):
    """Files stay within 1000 records and 256 KiB, folded oldest first."""

    def test_the_count_cap_holds_and_the_cursor_still_advances(self):
        cap = self.tight_caps(entries=10)
        for index in range(cap + 5):
            self.add("session-1:" + str(index), at=1796000000000 + index)
        document = self.read()
        self.assertLessEqual(len(document["entries"]), cap)
        self.assertEqual(document["cursor"], cap + 5)
        self.assertEqual(document["count"], cap + 5)
        self.assertLessEqual(self.path.stat().st_size, gw.COORDINATION_MAX_BYTES)
        # Oldest first: the retained records are the newest ones.
        self.assertEqual(document["entries"][-1]["cursor"], document["cursor"])

    def test_the_byte_cap_holds_even_with_maximal_pointers(self):
        self.tight_caps(entries=1000, byte_budget=8192)
        filler = "/tmp/" + "r" * (gw.COORDINATION_FIELD_MAX - 5)
        for index in range(60):
            self.add("session-1:" + str(index), at=1796000000000 + index,
                     reportPath=filler, sessionId="s" * gw.COORDINATION_FIELD_MAX)
        document = self.read()
        self.assertLessEqual(self.path.stat().st_size, gw.COORDINATION_MAX_BYTES)
        self.assertLessEqual(len(document["entries"]), gw.COORDINATION_MAX_ENTRIES)
        self.assertGreater(document["folded"]["records"], 0)
        self.assertEqual(document["folded"]["reason"], "bytes")

    def test_the_real_caps_hold_for_a_whole_ledger_at_once(self):
        """The shipped caps, exercised on a full-size document in one fold."""
        document = gw._empty_coordination()
        now = int(time.time() * 1000)
        document["entries"] = [
            {"cursor": index + 1, "stream": "completion", "kind": "completion",
             "dedupe": "session-1:" + str(index), "at": now,
             "sessionId": "session-1"}
            for index in range(gw.COORDINATION_MAX_ENTRIES + 25)
        ]
        document["cursor"] = gw.COORDINATION_MAX_ENTRIES + 25
        document["count"] = gw.COORDINATION_MAX_ENTRIES + 25
        folded = gw.fold_coordination(document, now_ms=now)
        gw._write_coordination(folded, self.path)
        reread = self.read()
        self.assertEqual(len(reread["entries"]), gw.COORDINATION_MAX_ENTRIES)
        self.assertLessEqual(self.path.stat().st_size, gw.COORDINATION_MAX_BYTES)
        self.assertEqual(reread["cursor"], gw.COORDINATION_MAX_ENTRIES + 25)
        self.assertEqual(reread["foldedThroughCursor"], 25)

    def test_a_document_that_lies_about_its_watermarks_is_repaired_upward(self):
        """The high-water mark is never silently lowered, in memory or on disk."""
        self.path.write_text(json.dumps({
            "version": 1,
            "cursor": 2,            # claims less than it holds
            "count": 1,
            "streamCursor": {"completion": 2},
            "foldedThroughCursor": 0,
            "entries": [{"cursor": index, "stream": "completion",
                         "kind": "completion", "dedupe": "s:" + str(index),
                         "at": 1796000000000 + index} for index in range(1, 6)],
        }), encoding="utf-8")
        document = self.read()
        self.assertEqual(document["cursor"], 5)   # highest retained cursor wins
        self.assertEqual(document["count"], 5)    # count can never be below cursor
        self.assertEqual(len(document["entries"]), 5)

    def test_folding_never_lowers_the_folded_watermark(self):
        cap = self.tight_caps(entries=5)
        for index in range(cap + 3):
            self.add("session-1:" + str(index), at=1796000000000 + index)
        document = self.read()
        folded = document["foldedThroughCursor"]
        self.assertGreater(folded, 0)
        # Already at the cap, so this fold removes nothing — and must not
        # forget where the earlier fold stopped.
        again = gw.fold_coordination(document, now_ms=1796000000000)
        self.assertGreaterEqual(again["foldedThroughCursor"], folded)
        self.assertEqual(again["cursor"], cap + 3)


class TerminalTest(LedgerCase):
    """Scope A: an ending with no final message is its own terminal."""

    def test_a_closed_turn_with_nothing_in_it_is_missing_final(self):
        self.assertEqual(gw.terminal_of(end_kind="completed"), gw.TERMINAL_MISSING_FINAL)
        self.assertEqual(gw.terminal_of(end_kind=None), gw.TERMINAL_MISSING_FINAL)

    def test_delivery_through_either_channel_counts(self):
        self.assertEqual(gw.terminal_of(end_kind="completed", final_text="done"), "completed")
        self.assertEqual(
            gw.terminal_of(end_kind="completed", last_message="done"), "completed")

    def test_a_waiter_timeout_does_not_outrank_a_real_ending(self):
        # The waiter gave up; the turn still ended and delivered.
        self.assertEqual(
            gw.terminal_of(end_kind="completed", run_status="timeout",
                           final_text="report written"),
            "completed",
        )

    def test_a_failure_or_a_loop_guard_kill_outranks_the_end_kind(self):
        self.assertEqual(
            gw.terminal_of(end_kind="completed", run_status="failed",
                           final_text="x"),
            "failed",
        )
        self.assertEqual(
            gw.terminal_of(end_kind="completed", run_status="killed_by_loop_guard",
                           final_text="x"),
            "killed_by_loop_guard",
        )

    def test_any_other_end_kind_is_reported_as_is(self):
        self.assertEqual(gw.terminal_of(end_kind="cancelled"), "cancelled")
        self.assertEqual(gw.terminal_of(end_kind="error"), "error")

    def _seed_note(self, name="session-x-1.json", **fields):
        notes = self.dir / "notifications"
        notes.mkdir(exist_ok=True)
        note = {"sessionId": "session-x", "kind": "turn-end", "turn": 1,
                "turnEndedAt": 1796000000000, "endKind": "completed",
                "title": "t", "schemaVersion": 2}
        note.update(fields)
        (notes / name).write_text(json.dumps(note), encoding="utf-8")
        return notes

    def test_collect_completions_reports_missing_final_for_an_empty_turn(self):
        notes = self._seed_note()
        records = gw.collect_completions(
            notifications_dir=notes, runs_dir=self.dir / "runs",
            registry_path=self.dir / "registry.json")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["terminal"], gw.TERMINAL_MISSING_FINAL)

    def test_collect_completions_reads_pointer_only_run_files(self):
        notes = self._seed_note(endKind=None)
        runs = self.dir / "runs"
        runs.mkdir()
        (runs / "gw-120000.json").write_text(json.dumps({
            "session_id": "session-x", "status": "completed",
            "final": {"reportPath": "/tmp/report.md", "closingLine": "STEP4_OK",
                      "chars": 42, "messages": 1, "sha1": "abc123"},
            "final_terminal": "completed",
        }), encoding="utf-8")
        records = gw.collect_completions(
            notifications_dir=notes, runs_dir=runs,
            registry_path=self.dir / "registry.json")
        self.assertEqual(records[0]["runId"], "gw-120000")
        self.assertEqual(records[0]["reportPath"], "/tmp/report.md")
        self.assertEqual(records[0]["closingLine"], "STEP4_OK")
        self.assertEqual(records[0]["terminal"], "completed")

    def test_a_legacy_run_file_still_yields_its_report_and_closing_line(self):
        notes = self._seed_note(endKind=None)
        runs = self.dir / "runs"
        runs.mkdir()
        (runs / "gw-120001.json").write_text(json.dumps({
            "session_id": "session-x", "status": "completed",
            "final_texts": ["wrote it\nREPORT: /tmp/legacy.md\nLEGACY_OK"],
        }), encoding="utf-8")
        records = gw.collect_completions(
            notifications_dir=notes, runs_dir=runs,
            registry_path=self.dir / "registry.json")
        self.assertEqual(records[0]["reportPath"], "/tmp/legacy.md")
        self.assertEqual(records[0]["closingLine"], "LEGACY_OK")
        self.assertEqual(records[0]["terminal"], "completed")


class WritersTest(LedgerCase):
    """Every command that already writes advances the ledger — four of them."""

    def setUp(self):
        super().setUp()
        # The Step 3 fixtures (Recorder/FakeGateway/frames) already know how to
        # fake a stream and a gateway, and Recorder now redirects the ledger to
        # its own workdir; reuse them instead of re-inventing the seam here.
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import test_task_identity as fixtures

        self.fx = fixtures
        self.fixtures_dir = self.dir / "seam"
        self.fixtures_dir.mkdir()
        fixtures.seed_registry(
            self.fixtures_dir / "session-registry.json",
            tasks={"task-demo-1": fixtures.make_task()},
            sessions={"session-1": fixtures.make_session()},
        )

    def seam(self, frames):
        return self.fx.Recorder(
            self, stream_frames=list(frames), gateway=self.fx.FakeGateway(),
            registry=self.fixtures_dir / "session-registry.json",
            workdir=self.fixtures_dir,
        )

    def ledger(self):
        return gw.read_coordination(self.fixtures_dir / "coordination-ledger.json")

    def test_approve_records_the_outcome_it_wrote(self):
        args = gw.argparse.Namespace(
            session_id="session-1", approval_id="evt-1", decision="allowed-once",
            expect=None, task=None,
            registry=str(self.fixtures_dir / "session-registry.json"))
        with self.seam([self.fx.approval_frame()]):
            code, printed = self.fx._capture(gw.cmd_approve, args)
        self.assertEqual(code, 0, printed)
        self.assertTrue(json.loads(printed)["ledger"]["recorded"])
        entry = self.ledger()["entries"][0]
        self.assertEqual(entry["stream"], "outcome")
        self.assertEqual(entry["kind"], "approval")
        self.assertEqual(entry["status"], "allowed-once")
        self.assertEqual(entry["sessionId"], "session-1")
        self.assertEqual(entry["taskId"], "task-demo-1")

    def test_answer_records_the_outcome_it_wrote(self):
        args = gw.argparse.Namespace(
            session_id="session-1", question_id="q1", answer="1", custom=False,
            also=[], expect=None, task=None,
            registry=str(self.fixtures_dir / "session-registry.json"))
        with self.seam([self.fx.question_frame()]):
            code, printed = self.fx._capture(gw.cmd_answer, args)
        self.assertEqual(code, 0, printed)
        entry = self.ledger()["entries"][0]
        self.assertEqual(entry["kind"], "question")
        self.assertEqual(entry["status"], "answered")

    def test_a_refused_write_records_nothing(self):
        """Nothing was sent, so nothing is recorded — the ledger follows the wire."""
        args = gw.argparse.Namespace(
            session_id="session-1", approval_id="evt-1", decision="allowed-once",
            expect=None, task=None,
            registry=str(self.fixtures_dir / "session-registry.json"))
        with self.seam([]):          # the item is already gone
            code, printed = self.fx._capture(gw.cmd_approve, args)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(printed)["code"], gw.CODE_NOT_PENDING)
        self.assertEqual(self.ledger()["entries"], [])

    def test_a_repeated_pending_read_is_already_processed(self):
        args = gw.argparse.Namespace(session=None, json=True, record=True,
                                     coordination=None)
        with self.seam([self.fx.approval_frame()]):
            code, first = self.fx._capture(gw.cmd_pending, args)
        self.assertEqual(code, 0, first)
        payload = json.loads(first)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["pending"][0]["ledger"]["status"], "recorded")
        entry = self.ledger()["entries"][0]
        self.assertEqual(entry["stream"], "pending")
        self.assertEqual(entry["kind"], "approval")
        with self.seam([self.fx.approval_frame()]):
            code, second = self.fx._capture(gw.cmd_pending, args)
        self.assertEqual(code, 0, second)
        self.assertEqual(json.loads(second)["pending"][0]["ledger"]["status"],
                         "already_processed")
        self.assertEqual(len(self.ledger()["entries"]), 1)


class CommandTest(LedgerCase):
    """The CLI: one JSON object in, one cursor out, refusals typed."""

    def gw(self, *argv, env=None):
        return subprocess.run(
            [sys.executable, str(BRIDGE / "gw.py")] + list(argv),
            capture_output=True, text=True, env=clean_env(**(env or {})), timeout=120)

    def seed(self):
        notes = self.dir / "notifications"
        notes.mkdir()
        (notes / "session-x-1.json").write_text(json.dumps({
            "sessionId": "session-x", "kind": "turn-end", "turn": 1,
            "turnEndedAt": 1796000000000, "endKind": "completed",
            "lastAssistantMessage": "done", "title": "t", "schemaVersion": 2,
        }), encoding="utf-8")
        (self.dir / "runs").mkdir()

    def run_completions(self, *extra):
        return self.gw("completions", "--notifications-dir", str(self.dir / "notifications"),
                       "--runs-dir", str(self.dir / "runs"),
                       "--registry", str(self.dir / "registry.json"),
                       "--coordination", str(self.path), *extra)

    def test_a_second_completions_read_is_already_processed(self):
        self.seed()
        first = self.run_completions()
        self.assertEqual(first.returncode, 0, first.stderr)
        record = json.loads(first.stdout.strip())
        self.assertEqual(record["ledger"]["status"], "recorded")
        self.assertEqual(record["terminal"], "completed")
        second = self.run_completions()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout.strip())["ledger"]["status"],
                         "already_processed")
        self.assertEqual(len(self.read()["entries"]), 1)

    def test_no_record_leaves_the_ledger_alone(self):
        self.seed()
        result = self.run_completions("--no-record")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout.strip())["ledger"],
                         {"recorded": False, "reason": "not_recorded"})
        self.assertFalse(self.path.exists())

    def test_the_coordination_command_reports_the_cursor(self):
        self.add("session-1:1")
        self.add("session-1:2")
        result = self.gw("coordination", "--coordination", str(self.path), "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["cursor"], 2)
        self.assertEqual(payload["retained"]["entries"], 2)
        self.assertIsNone(payload["gap"])
        text = self.gw("coordination", "--coordination", str(self.path))
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn("cursor      2", text.stdout)

    def test_the_coordination_command_refuses_a_gap_with_exit_1(self):
        # Built in-process so the fixture is cheap; the refusal itself is the
        # subprocess under test.
        document = gw._empty_coordination()
        document["entries"] = [{"cursor": 5, "stream": "completion",
                                "kind": "completion", "dedupe": "s:5",
                                "at": int(time.time() * 1000)}]
        document["cursor"] = 5
        document["count"] = 5
        document["foldedThroughCursor"] = 4
        document["folded"]["records"] = 4
        document["folded"]["reason"] = "entries"
        self.path.write_text(json.dumps(document), encoding="utf-8")
        result = self.gw("coordination", "--coordination", str(self.path), "--json")
        self.assertEqual(result.returncode, 1)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], gw.CODE_UNRECOVERABLE_GAP)
        self.assertGreater(payload["retainedFrom"], 0)

    def test_doctor_reports_the_coordination_ledger(self):
        self.add("session-1:1")
        home = self.dir / "bridge-home"
        home.mkdir(exist_ok=True)
        result = self.gw("doctor", "--json",
                         env={"DSH_BRIDGE_HOME": str(home),
                              "DSH_COORDINATION_FILE": str(self.path)})
        self.assertEqual(result.returncode, 0, result.stderr)
        ledger = json.loads(result.stdout)["ledger"]["coordination"]
        self.assertEqual(ledger["maxEntries"], gw.COORDINATION_MAX_ENTRIES)
        self.assertEqual(ledger["maxBytes"], gw.COORDINATION_MAX_BYTES)
        self.assertEqual(ledger["entries"], 1)
        self.assertEqual(ledger["cursor"], 1)
        self.assertTrue(ledger["streamCursor"]["completion"])


if __name__ == "__main__":
    unittest.main()
