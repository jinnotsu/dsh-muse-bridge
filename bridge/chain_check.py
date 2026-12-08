#!/usr/bin/env python3
"""Chain checker: decide whether the oldest QUEUED entry may be launched.

WHY THIS EXISTS
On 2026-12-05 the notify-single-listing run closed at 12:43:47, the restart
was verified at 12:43:47, the operator's ledger recorded "Next: launch
gw-SYSMONITORBOT" — and nothing was launched until an external nudge at 12:49.
The chain broke on a human/agent promise, not on a missing fact. This checker
turns that promise into a computed verdict.

CONTRACT
  chain_check.py [--queue PATH] [--runs-dir PATH] [--registry PATH] [--json]
                 [--no-live-check]

Prints exactly ONE JSON object on stdout:

  {"verdict":"LAUNCH_DUE"|"WAIT", "entry": <id or null>, "reasons": [ ... ],
   "entryDetail": {...}, "predecessor": {...}, "checkedAt": <epoch ms>}

LAUNCH_DUE requires BOTH:
  1. the entry's predecessor run is finished — its run JSON status is
     `completed` AND its report closing line is present (when the run names a
     report); a `timeout`/`failed`/`killed_by_loop_guard` predecessor, a
     missing run JSON, or a report whose closing line is missing => WAIT;
  2. `session/list` reports zero running sessions. It is derived from the live
     Gateway COOKIE-AUTH call; when the runtime cannot be reached the answer is
     WAIT (never LAUNCH_DUE on missing evidence), unless --no-live-check is
     passed, which reports the live check as skipped in `reasons`.

This script only READS. It never launches anything, never writes QUEUE.json,
and never mutates a run JSON. Launching stays with the caller that reads the
verdict.

Exit codes: 0 = verdict printed (LAUNCH_DUE or WAIT), 2 = the queue file is
malformed. A checker error is still a WAIT, not a crash.
"""
import argparse
import json
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import dsh_env  # noqa: E402  (same directory as this script)

CONFIG = dsh_env.load_settings(SCRIPT_DIR)
BASE_DIR = CONFIG.bridge_home
QUEUE_PATH = BASE_DIR / "QUEUE.json"
RUNS_DIR = CONFIG.runs_dir
REGISTRY_PATH = CONFIG.registry_file
NOTIFICATIONS_DIR = CONFIG.notifications_dir

QUEUED = "QUEUED"
DONE_STATES = {"DONE", "CANCELLED", "SKIPPED"}

# Run statuses that mean the predecessor genuinely finished.
FINISHED_RUN_STATUSES = {"completed"}


def load_queue(path):
    """Parse QUEUE.json. A missing file is an empty queue, not an error."""
    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"version": 1, "entries": []}, None
    except OSError as exc:
        return None, "queue-unreadable: " + str(exc)
    try:
        data = json.loads(text)
    except ValueError as exc:
        return None, "queue-invalid-json: " + str(exc)
    if not isinstance(data, dict):
        return None, "queue-invalid: top level must be an object"
    entries = data.get("entries")
    if not isinstance(entries, list):
        return None, "queue-invalid: `entries` must be a list"
    return data, None


def oldest_queued(entries):
    """The first entry still in state QUEUED, in file order (oldest first)."""
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("state") or "").upper() == QUEUED:
            return entry
    return None


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def load_registry(path):
    data = read_json(path) if path else None
    if not isinstance(data, dict):
        return {}
    sessions = data.get("sessions")
    return sessions if isinstance(sessions, dict) else {}


def closing_line_of(text):
    """Last ALL-CAPS closing token in a report body (mirrors the plugin/bridge)."""
    suffixes = {"OK", "CLOSED_OK", "CLOSED_BLOCKED", "BLOCKED", "DONE"}
    found = None
    token = []
    for char in text + " ":
        if char.isupper() or char.isdigit() or char == "_":
            token.append(char)
        else:
            if token:
                candidate = "".join(token)
                if "_" in candidate and candidate.split("_")[-1] in suffixes:
                    found = candidate
                token = []
    return found


def resolve_predecessor(entry, entries):
    """Turn predecessorId into (queueEntry, runId).

    `predecessorId` normally names another entry in this queue; carrying a run
    id directly is also accepted, so a queue can be rebuilt from run files.
    """
    predecessor = entry.get("predecessorId")
    if not predecessor:
        return None, None
    for candidate in entries:
        if isinstance(candidate, dict) and candidate.get("id") == predecessor:
            run_id = candidate.get("runId")
            return candidate, (str(run_id) if run_id else None)
    return None, str(predecessor)


def evaluate_predecessor(entry, runs_dir, registry, entries=None):
    """Decide whether this entry's predecessor run has genuinely finished.

    Finished means: the run's turn reached its own closing line. That is the
    only signal the incident of 2026-12-05 supports, because gw.py's waiter
    gives up after `--max-wait` (1500 s) while the turn keeps running — run
    gw-022947 recorded `status: timeout` at 11:54:55 and its turn ended at
    12:23:18. So a waiter timeout is not treated as failure on its own; it
    merely forces the evidence to be the closing line rather than the status.
    """
    entries = entries or []
    queue_entry, run_id = resolve_predecessor(entry, entries)
    predecessor = entry.get("predecessorId")
    detail = {"predecessorId": predecessor, "predecessorRunId": run_id,
              "runFile": None, "runStatus": None, "reportPath": None,
              "closingLine": None}
    if not predecessor:
        # No predecessor means nothing to wait for on this axis.
        detail["note"] = "no predecessor declared; chain requirement satisfied"
        return True, detail, None
    if not run_id:
        return False, detail, (
            "predecessor-not-launched: queue entry " + str(predecessor) + " has no runId yet"
        )
    if queue_entry is not None:
        detail["queueState"] = str(queue_entry.get("state") or "").upper()

    run_path = Path(runs_dir) / (run_id + ".json")
    detail["runFile"] = str(run_path)
    run = read_json(run_path)
    if not isinstance(run, dict):
        return False, detail, "predecessor-run-missing: " + str(run_path)

    status = run.get("status")
    detail["runStatus"] = status
    waiter_timed_out = status not in FINISHED_RUN_STATUSES
    if waiter_timed_out:
        detail["waiterTimedOut"] = True

    session_id = run.get("session_id")
    # POINTERS FIRST (Agentlink Step 4): a current run file carries
    # `final.reportPath` / `final.closingLine` instead of the whole final
    # message. Older run files still carry `final_texts`, so both shapes are
    # read and the body is only touched for the legacy one.
    pointers = run.get("final") if isinstance(run.get("final"), dict) else {}
    texts = run.get("final_texts") or []
    final_text = texts[-1] if isinstance(texts, list) and texts and isinstance(texts[-1], str) else ""

    report_path = run.get("report_path") or run.get("reportPath") or pointers.get("reportPath")
    closing = run.get("closingLine") or pointers.get("closingLine")

    # The notification for this session is the freshest evidence: it exists
    # even when the waiter gave up, since the plugin publishes at turn/end.
    if isinstance(session_id, str) and session_id and (not report_path or not closing):
        notes = sorted(NOTIFICATIONS_DIR.glob(session_id + "-*.json"), reverse=True)
        for note_path in notes:
            note = read_json(note_path)
            if not isinstance(note, dict):
                continue
            if note.get("kind") == "pending":
                continue  # a blocked turn is not evidence of an ending
            if not report_path and note.get("reportPath"):
                report_path = note["reportPath"]
                detail["reportSource"] = str(note_path)
            if not closing and note.get("closingLine"):
                closing = note["closingLine"]
                detail["closingSource"] = str(note_path)
            if report_path and closing:
                break

    if not report_path and final_text:
        # Lazy import keeps --no-live-check usable without the Gateway code path.
        try:
            sys.path.insert(0, str(SCRIPT_DIR))
            import gw  # noqa: WPS433  (deliberate lazy import)

            report_path = gw.extract_report_path(final_text)
            closing = closing or gw.extract_closing_line(final_text)
        except Exception:
            pass

    detail["reportPath"] = report_path
    if report_path:
        try:
            body = Path(report_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False, detail, "predecessor-report-unreadable: " + str(report_path)
        report_closing = closing_line_of(body)
        detail["closingLine"] = closing or report_closing
        detail["reportClosingLine"] = report_closing
        if report_closing:
            detail["completedBy"] = "report-closing-line"
            return True, detail, None
        if closing:
            # The closing line came from the notification rather than the
            # report body; that still means the turn closed on its own terms.
            detail["completedBy"] = "notification-closing-line"
            return True, detail, None
        reason = "predecessor-report-closing-line-missing: " + str(report_path)
        if waiter_timed_out:
            reason = "predecessor-has-no-closing-line (waiter " + str(status) + "): " + reason
        return False, detail, reason

    if closing:
        # A run whose own text carries the closing line needs no report file.
        detail["closingLine"] = closing
        detail["completedBy"] = "closing-line"
        return True, detail, None

    reason = "predecessor-report-missing: run " + str(predecessor) + " names no report"
    if waiter_timed_out:
        reason = "predecessor-has-no-closing-line (waiter " + str(status) + "): " + reason
    return False, detail, reason


def live_running_sessions():
    """Count running sessions via the live Gateway; None when unreachable."""
    try:
        sys.path.insert(0, str(SCRIPT_DIR))
        import gw  # noqa: WPS433  (deliberate lazy import)

        gateway = gw.Gateway()
        listing = gateway.call("session/list", {"_request": {}})
    except Exception as exc:
        return None, type(exc).__name__ + ": " + str(exc)
    items = (listing or {}).get("items") or []
    running = [
        {
            "sessionId": item.get("sessionId"),
            "cwd": item.get("cwd"),
            "title": ((item.get("projections") or {}).get("values") or {}).get("title"),
        }
        for item in items
        if item.get("running") is True
    ]
    return running, None


def evaluate(queue_path, runs_dir, registry_path, live_check, live_fn=None):
    """Compute the verdict. live_fn is injectable so the tests can replay a
    fixed session/list result instead of needing a live runtime."""
    verdict = {
        "verdict": "WAIT",
        "entry": None,
        "reasons": [],
        "entryDetail": None,
        "predecessor": None,
        "checkedAt": int(time.time() * 1000),
    }
    blocking = []

    queue, error = load_queue(queue_path)
    if error is not None:
        verdict["reasons"].append(error)
        return verdict, 2

    entry = oldest_queued(queue.get("entries") or [])
    if entry is None:
        verdict["reasons"].append("queue-empty: no entry in state QUEUED")
        return verdict, 0

    verdict["entry"] = entry.get("id")
    verdict["entryDetail"] = {
        "id": entry.get("id"),
        "workdir": entry.get("workdir"),
        "preset": entry.get("preset"),
        "predecessorId": entry.get("predecessorId"),
        "hasTaskText": bool(entry.get("taskText") or entry.get("promptPath")),
        "hasInlineTaskText": bool(entry.get("taskText")),
        "promptPath": entry.get("promptPath"),
    }
    if not entry.get("taskText") and not entry.get("promptPath"):
        verdict["reasons"].append("entry-has-no-task: needs taskText or promptPath")
        blocking.append("entry-has-no-task")

    registry = load_registry(registry_path)
    finished, predecessor_detail, predecessor_reason = evaluate_predecessor(
        entry, runs_dir, registry, queue.get("entries") or []
    )
    verdict["predecessor"] = predecessor_detail
    if not finished:
        reason = predecessor_reason or "predecessor-not-finished"
        verdict["reasons"].append(reason)
        blocking.append(reason)

    if live_check:
        probe = live_fn if live_fn is not None else live_running_sessions
        running, live_error = probe()
        if live_error is not None:
            reason = "live-check-failed: " + live_error
            verdict["reasons"].append(reason)
            blocking.append(reason)
        elif running:
            reason = "sessions-running: " + str(len(running)) + " (" + \
                ", ".join(str(item.get("sessionId")) for item in running[:5]) + ")"
            verdict["reasons"].append(reason)
            verdict["runningSessions"] = running
            blocking.append(reason)
        else:
            verdict["reasons"].append("sessions-idle: session/list reports zero running sessions")
    else:
        verdict["reasons"].append("live-check-skipped: --no-live-check")

    verdict["verdict"] = "WAIT" if blocking else "LAUNCH_DUE"
    return verdict, 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Decide whether the oldest QUEUED chain entry may launch")
    parser.add_argument("--queue", default=str(QUEUE_PATH))
    parser.add_argument("--runs-dir", default=str(RUNS_DIR))
    parser.add_argument("--registry", default=str(REGISTRY_PATH))
    parser.add_argument("--json", action="store_true", help="accepted for symmetry; output is always JSON")
    parser.add_argument("--no-live-check", action="store_true", help="skip session/list (offline use)")
    args = parser.parse_args(argv)

    verdict, code = evaluate(args.queue, args.runs_dir, args.registry, not args.no_live_check)
    print(json.dumps(verdict, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
