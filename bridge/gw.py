#!/usr/bin/env python3
"""Muse <-> DSH Web-runtime gateway bridge (runs on the host that runs DSH).

Talks to the ALREADY RUNNING DSH web runtime (default http://127.0.0.1:3080)
through its Typert API Gateway, the same RPC the WebUI uses. Tasks submitted
here run inside the web profile, so they are visible live in the WebUI.

Wire format (from @deepseek-ai/dsh-client-connection):
  POST <base-url>/api/<namespace>/<method>
  body: {"type":"client-request","rpcId":"<uuid>","method":"<ns>/<method>",
         "payload":{"args":{...named args...}}}
  resp: {"type":"server-response","rpcId":...,"result":{"ok":true,"value":...}}
Auth: exchange the runtime's token URL for a cookie. The last working token URL
is kept next to this script (last-url.txt, DSH_LAST_URL_FILE); if that file is
missing or stale, fall back to the newest token URL in the web runtime logs
(default ~/dsh-web-last.log, then ~/dsh-web.log; DSH_TOKEN_LOGS). The
Windows-side DeepSeekHarness launcher folder was removed on 2026-12-05 at the
owner's request, so nothing here may depend on /mnt/c paths anymore.

Environment: every host/port/path comes from `dsh_env.load_settings`, which
reads real environment variables, then a `.env` file, then defaults derived
from $HOME and this script's own directory. With no configuration at all the
behaviour is exactly the historical one on the original host. See
`dsh_env.py` for the variable list and precedence rules.
"""
import argparse, base64, contextlib, errno, hashlib, json, os, re, socket, struct, sys, time, traceback
try:  # POSIX advisory locks; the non-POSIX fallback still gets same-cwd safety
    import fcntl
except ImportError:  # pragma: no cover - the bridge host is POSIX
    fcntl = None
import urllib.error, urllib.request, uuid
from datetime import datetime, timezone
from http.cookiejar import CookieJar
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import dsh_env  # noqa: E402  (same directory as this script)

CONFIG = dsh_env.load_settings(SCRIPT_DIR)

BASE = CONFIG.base_url
LAST_URL = str(CONFIG.last_url_file)
TOKEN_LOGS = list(CONFIG.token_logs)


def _candidate_token_urls():
    urls = []
    try:
        saved = Path(LAST_URL).read_text(encoding="utf-8").strip()
        if saved:
            urls.append(saved)
    except OSError:
        pass
    for log in TOKEN_LOGS:
        try:
            text = Path(log).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        found = re.findall(r"http://[^\s\"']*token=[A-Za-z0-9_\-]+", text)
        if found:
            urls.append(found[-1])
    # Deduplicate, preserving order.
    seen = set()
    unique = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            unique.append(u)
    return unique


class Gateway:
    def __init__(self):
        self.jar = CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )
        self._auth()

    def _auth(self):
        from urllib.parse import urlsplit, urlunsplit

        last_error = None
        rejected = False
        candidates = _candidate_token_urls()
        for raw in candidates:
            parts = urlsplit(raw)
            local = urlunsplit(
                (CONFIG.scheme, CONFIG.netloc, parts.path, parts.query, parts.fragment)
            )
            req = urllib.request.Request(
                local, headers={"user-agent": "muse-gw-bridge"}
            )
            try:
                with self.opener.open(req, timeout=15) as resp:
                    resp.read()
                # Persist the working URL WSL-side for the next run.
                try:
                    Path(LAST_URL).write_text(raw + "\n", encoding="utf-8")
                except OSError:
                    pass
                return
            except Exception as exc:  # stale token -> try the next candidate
                last_error = exc
                if isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403):
                    rejected = True
        # The message is kept verbatim (consumers may match it) but the failure
        # is typed, so a caller can tell "host is down" from "session is gone"
        # and from "the host is up but rejected our credential".
        if not candidates:
            cause = "no-token"
        elif rejected:
            cause = "auth"
        else:
            cause = "transport"
        raise HostUnreachable(
            f"gateway auth failed for all token candidates: {last_error}", cause
        )

    def call(self, method, args):
        rpc_id = str(uuid.uuid4())
        body = json.dumps(
            {
                "type": "client-request",
                "rpcId": rpc_id,
                "method": method,
                "payload": {"args": args},
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            BASE + "/api/" + method,
            data=body,
            headers={"content-type": "application/json", "user-agent": "muse-gw-bridge"},
            method="POST",
        )
        try:
            with self.opener.open(req, timeout=120) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, ConnectionError, socket.timeout, TimeoutError) as exc:
            # Transport failure: nothing about the task is known from here.
            raise HostUnreachable(type(exc).__name__ + ": " + str(exc))
        if data.get("rpcId") != rpc_id:
            raise RuntimeError("rpcId mismatch: " + json.dumps(data)[:300])
        result = data.get("result") or {}
        if not result.get("ok"):
            error = result.get("error")
            text = json.dumps(error)
            detail = error if isinstance(error, dict) else {}
            raise RemoteError(
                "remote error: " + text[:600],
                code=detail.get("code"),
                details=detail.get("details") or {},
            )
        return result.get("value")


# ---------------------------------------------------------------------------
# Typed responses, preflight checks and stale views (Agentlink Step 3).
#
# WHY: every answering operation used to fail with a flat `SystemExit` string.
# A caller could not tell "somebody else already answered" (a race: do NOT
# retry) from "the answer was malformed" (retry with a corrected answer), and a
# caller acting on an outdated assumption about what was pending could only find
# out AFTER a write had been attempted.
#
# Three rules, applied only at the low-frequency write operations (launch,
# approve, answer, follow-up) so the per-event hot paths stay untouched:
#
#   1. PREFLIGHT — the operation reads reality exactly ONCE, reusing the read it
#      already needs (the event-mux frame set, the claim scan, the registry, one
#      session/state). If reality differs from the caller's assumption, nothing
#      is written and the failure code is `stale_view`.
#   2. TYPED FAILURE — every refusal carries a stable `code`, so a caller knows
#      whether a retry can even be meaningful:
#        stale_view          the world moved; re-read and decide again
#        not_pending         the item is gone (already answered / turn ended)
#        bad_response        malformed or wrong-kind; the pending item is intact
#        blocked             a follow-up cannot run while the session waits
#        continuation_limit  the task's follow-up budget is spent
#        not_confirmed       the Host accepted nothing (write outcome unclear)
#        unknown_outcome     the request may or may not have been applied
#   3. WRITE ONCE — no write is ever retried. `Gateway.call` has no retry loop
#      and none is added here; a transport failure after the request was sent is
#      reported as `unknown_outcome`, never silently replayed.
#
# `--expect <pendingKey>` is the preflight token: `gw.py pending --json` emits
# that key, and passing it back makes the answer conditional on the pending item
# still being the exact one the caller saw.
# ---------------------------------------------------------------------------

CODE_STALE_VIEW = "stale_view"
CODE_NOT_PENDING = "not_pending"
CODE_BAD_RESPONSE = "bad_response"
CODE_BLOCKED = "blocked"
CODE_CONTINUATION_LIMIT = "continuation_limit"
CODE_NOT_CONFIRMED = "not_confirmed"
CODE_UNKNOWN_OUTCOME = "unknown_outcome"


class Refused(Exception):
    """One refused write: a stable code plus the operator-facing message."""

    def __init__(self, code, message, **detail):
        Exception.__init__(self, message)
        self.code = code
        self.message = message
        self.detail = detail


def refuse(code, message, **detail):
    raise Refused(code, message, **detail)


def emit_refusal(error):
    """Print a refusal as one JSON document and return the exit code."""
    payload = {"ok": False, "code": getattr(error, "code", "error"),
               "error": getattr(error, "message", str(error))}
    payload.update(getattr(error, "detail", None) or {})
    print(json.dumps(payload, ensure_ascii=False))
    return 1


def item_signature(kind, session_id, item_id):
    """The stable identity `gw.py pending` publishes and `--expect` compares."""
    return _pending_key(kind, session_id, item_id)


def frame_kind(frame):
    """The wire event kind of one forwarded frame ('approval/request', ...)."""
    return (frame or {}).get("event")


def check_frame_kind(frame, expected):
    """Typed-response rule: the frame must be the kind this command answers."""
    observed = frame_kind(frame)
    if observed != expected:
        command = "approve" if expected == "approval/request" else "answer"
        target = "question" if expected == "approval/request" else "approval"
        refuse(
            CODE_BAD_RESPONSE,
            "refusing to " + command + ": the pending item is a "
            + str(observed) + ", which is a " + target + " and not a "
            + str(expected) + ". Nothing was answered.",
            expectedKind=expected, observedKind=observed,
        )


def preflight_pending(expected, observed, what="pending item"):
    """Compare the caller's `--expect` token with what is pending right now."""
    if expected and expected != observed:
        refuse(
            CODE_STALE_VIEW,
            what + " changed since it was read: expected " + str(expected)
            + ", now " + str(observed) + ". Nothing was written; re-read with "
            "`gw.py pending --json` and retry with the fresh key.",
            expect=expected, observed=observed,
        )


def still_pending_after_write(gw, kind, event_id):
    """One confirmation read AFTER a write: is the item still queued?

    This is deliberately the second and last read an answering operation does
    (the first is the stream open that supplied the preflight view). The
    Host's own `cancel` frame is NOT usable as the write-ack: `finishRemoteEvent`
    removes the answering client's delivery *before* it broadcasts the cancel
    frame, so the peer that answered never receives it (dsh-api-gateway
    `receiveRemoteEventResult` -> `finishRemoteEvent`). Re-opening the stream is
    therefore the cheapest honest confirmation.
    """
    frames = approval_frames if kind == PENDING_KIND_APPROVAL else question_frames
    stream, stream_id, _client_id, collected = open_event_stream(gw)
    try:
        return any(frame.get("eventId") == event_id for frame in frames(collected))
    finally:
        stream.close(stream_id)


def post_once(gw, endpoint, payload):
    """POST one non-idempotent result. Never retried; unknown outcome is typed.

    A transport failure here means the request may or may not have been
    applied — that is exactly the case where a blind retry would answer twice,
    so it is surfaced as `unknown_outcome` for the caller to re-read instead.
    """
    try:
        return gw.call(endpoint, payload)
    except HostUnreachable as exc:
        refuse(
            CODE_UNKNOWN_OUTCOME,
            "the Host could not be reached while sending the response ("
            + str(exc) + "); it may or may not have been applied. Nothing is "
            "retried. Re-read with `gw.py pending` before doing anything else.",
        )
    except RemoteError as exc:
        refuse(
            CODE_UNKNOWN_OUTCOME,
            "the Host refused the response request (" + str(exc) + "); it may "
            "or may not have been applied. Nothing is retried. Re-read with "
            "`gw.py pending` before doing anything else.",
        )


def expect_task_of_session(registry, session_id, expected_task):
    """Lineage preflight: the session must belong to the caller's task."""
    if not expected_task:
        return None
    actual = task_for_session(registry or {}, session_id)
    if actual != expected_task:
        refuse(
            CODE_STALE_VIEW,
            "session " + str(session_id) + " belongs to task " + str(actual)
            + ", not " + str(expected_task) + ". Nothing was written.",
            expectTask=expected_task, observedTask=actual,
        )
    return actual


# ---------------------------------------------------------------------------
# Browserless approvals (Jin, 2026-12-05).
#
# DSH has NO request/response approval RPC. The WebUI answers an approval by
# receiving the Host's forwarded `approval/request` waterfall over a WebSocket
# stream and posting a result for that event id:
#
#   GET /api/remote.mux (WebSocket, Cookie from the normal /?token= auth)
#     -> {"type":"open","streamId":...,"endpoint":"$events","payload":{"args":{}}}
#     <- {"type":"ready","clientId":...,"host":{...}}
#     <- {"type":"waterfall","event":"approval/request","eventId":...,"agentId":...,"request":{...}}
#   POST /api/$events/result
#     {"args":{"clientId":...,"eventId":...,"outcome":{"kind":"result","value":"allowed-once"}}}
#
# Pending waterfalls are replayed to every newly opened owner stream
# (api-gateway `openRemoteEvents`), so one short-lived stream can list what is
# pending and answer one of them without a browser and without a restart.
# Only the owner principal may answer, and the answering Peer must be the one
# that received the frame — the same browser cookie satisfies both.
# ---------------------------------------------------------------------------

APPROVALS_DIR = CONFIG.approvals_dir
EVENT_MUX_PATH = "/api/remote.mux"
EVENTS_ENDPOINT = "$events"
EVENTS_RESULT_ENDPOINT = "$events/result"
ALLOW_WIRE = "allowed-once"
DENY_WIRE = "rejected"
DECISION_SOURCE = "jin-via-claude-chat"


def _cookie_header(gw):
    parts = []
    for cookie in gw.jar:
        parts.append(cookie.name + "=" + cookie.value)
    return "; ".join(parts)


class EventStream:
    """Minimal stdlib WebSocket client for the DSH Remote stream mux."""

    def __init__(self, cookie, host=None, port=None, timeout=20):
        host = host or CONFIG.host
        port = port or CONFIG.port
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            "GET " + EVENT_MUX_PATH + " HTTP/1.1\r\n"
            "Host: " + host + ":" + str(port) + "\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: " + key + "\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "Cookie: " + cookie + "\r\n"
            "\r\n"
        )
        self.sock.sendall(request.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("event stream handshake: connection closed")
            buf += chunk
        head, rest = buf.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0].decode("latin-1")
        if " 101" not in status:
            raise RuntimeError("event stream handshake refused: " + head.decode("latin-1", "ignore")[:300])
        self.buf = rest

    def _read_exact(self, count):
        while len(self.buf) < count:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError("event stream closed")
            self.buf += chunk
        out, self.buf = self.buf[:count], self.buf[count:]
        return out

    def _send_frame(self, opcode, payload):
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", length)
        mask = os.urandom(4)
        header += mask
        masked = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send_text(self, text):
        self._send_frame(0x1, text.encode("utf-8"))

    def pump(self, timeout):
        """Return one complete text message, or None when the read timed out."""
        self.sock.settimeout(timeout)
        while True:
            try:
                first, second = self._read_exact(2)
            except socket.timeout:
                return None
            opcode = first & 0x0F
            masked = second & 0x80
            length = second & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else None
            data = self._read_exact(length) if length else b""
            if mask:
                data = bytes(byte ^ mask[i % 4] for i, byte in enumerate(data))
            if opcode == 0x9:
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x8:
                raise RuntimeError("event stream closed by the Host")
            if opcode == 0x1:
                return data.decode("utf-8")

    def close(self, stream_id=None):
        try:
            if stream_id is not None:
                self.send_text(json.dumps({"type": "cancel", "streamId": stream_id}))
        except Exception:
            pass
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


def open_event_stream(gw, drain_seconds=10.0, quiet_seconds=0.6):
    """Open `$events`, collect the replayed pending waterfalls, stay connected.

    Returns (stream, stream_id, client_id, frames). The caller MUST close the
    stream; an answer posted while it is open is bound to its Peer.
    """
    stream = EventStream(_cookie_header(gw))
    stream_id = str(uuid.uuid4())
    stream.send_text(
        json.dumps(
            {
                "type": "open",
                "streamId": stream_id,
                "endpoint": EVENTS_ENDPOINT,
                "payload": {"args": {}},
            }
        )
    )
    client_id = None
    frames = []
    deadline = time.time() + drain_seconds
    last_seen = time.time()
    while time.time() < deadline:
        try:
            text = stream.pump(0.25)
        except RuntimeError:
            break
        if text is None:
            if client_id is not None and (time.time() - last_seen) >= quiet_seconds:
                break
            continue
        last_seen = time.time()
        try:
            message = json.loads(text)
        except ValueError:
            continue
        if message.get("type") != "item":
            continue
        value = message.get("value") or {}
        kind = value.get("type")
        if kind == "ready":
            client_id = value.get("clientId")
        elif kind == "waterfall":
            frames.append(value)
        elif kind == "cancel":
            event_id = value.get("eventId")
            frames = [frame for frame in frames if frame.get("eventId") != event_id]
    if client_id is None:
        stream.close(stream_id)
        raise RuntimeError("event stream never reported ready (clientId)")
    return stream, stream_id, client_id, frames


def approval_frames(frames):
    return [frame for frame in frames if frame.get("event") == "approval/request"]


def _stamp(date):
    return (
        str(date.year)
        + str(date.month).zfill(2)
        + str(date.day).zfill(2)
        + str(date.hour).zfill(2)
        + str(date.minute).zfill(2)
        + str(date.second).zfill(2)
    )


def _safe_name(value):
    text = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in str(value))
    return text or "session"


def load_capture_records():
    """Read the approver plugin's per-decision capture records, indexed by callId."""
    by_call = {}
    try:
        paths = sorted(APPROVALS_DIR.glob("*.json"))
    except OSError:
        return by_call
    for path in paths:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        call_id = record.get("callId")
        if not call_id:
            continue
        current = by_call.get(call_id)
        if current is None or str(record.get("ts", "")) >= str(current.get("ts", "")):
            by_call[call_id] = record
    return by_call


def describe_approval(frame, captures):
    request = frame.get("request") or {}
    call_id = request.get("callId")
    capture = captures.get(call_id) if call_id else None
    reason = request.get("reason")
    summary = (capture or {}).get("summary")
    if not summary:
        summary = str(request.get("toolName") or "tool") + (": " + reason if reason else "")
    return {
        "approvalId": frame.get("eventId"),
        "sessionId": frame.get("agentId"),
        "toolName": request.get("toolName") or (capture or {}).get("toolName"),
        "callId": call_id,
        "cwd": (capture or {}).get("cwd"),
        "summary": summary,
        "reason": reason,
        "policyRule": (capture or {}).get("rule"),
        "pending": True,
    }


def _session_cwd(gw, session_id):
    try:
        listing = gw.call("session/list", {"_request": {}})
    except Exception:
        return None
    for item in (listing or {}).get("items", []):
        if item.get("sessionId") == session_id:
            return item.get("cwd")
    return None


def write_audit(record, directory=None):
    """Write one audit record in the same shape the decisions hook reads.

    `directory` defaults to the approvals folder so every existing caller keeps
    writing where it always did; the questions bridge passes its own folder.
    """
    target = Path(directory) if directory is not None else APPROVALS_DIR
    target.mkdir(parents=True, exist_ok=True)
    base = _safe_name(record.get("sessionId"))[:24] + "-" + _stamp(datetime.now())
    path = target / (base + ".json")
    suffix = 1
    while path.exists():
        path = target / (base + "-" + str(suffix) + ".json")
        suffix += 1
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


def cmd_approvals(args):
    gw = Gateway()
    stream, stream_id, client_id, frames = open_event_stream(gw)
    try:
        pending = approval_frames(frames)
    finally:
        stream.close(stream_id)
    captures = load_capture_records()
    rows = [describe_approval(frame, captures) for frame in pending]
    if args.session:
        rows = [row for row in rows if row.get("sessionId") == args.session]
    for row in rows:
        if row.get("cwd") is None:
            row["cwd"] = _session_cwd(gw, row.get("sessionId"))
    payload = {"clientId": client_id, "count": len(rows), "approvals": rows}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if not rows:
        print("no pending approvals")
        return
    for row in rows:
        print("approval " + str(row["approvalId"]))
        print("  session  " + str(row.get("sessionId")))
        print("  tool     " + str(row.get("toolName")))
        print("  call     " + str(row.get("callId")))
        print("  cwd      " + str(row.get("cwd")))
        print("  summary  " + str(row.get("summary")))
        if row.get("policyRule"):
            print("  rule     " + str(row.get("policyRule")))


def still_pending(gw, event_id):
    """Re-open the event stream and report whether `event_id` is still queued.

    The Host ignores a result for an event that is no longer pending, so a
    blind POST can look successful while answering nothing. This turns that
    into a loud failure.
    """
    stream, stream_id, _client_id, frames = open_event_stream(gw)
    try:
        return any(frame.get("eventId") == event_id for frame in approval_frames(frames))
    finally:
        stream.close(stream_id)


def cmd_approve(args):
    """Answer one pending approval exactly once, with a typed refusal.

    PREFLIGHT: the event-mux open that finds the frame IS the freshness read for
    this operation, so `--expect <pendingKey>` and `--task <taskId>` are checked
    against that one snapshot and nothing is fetched twice. A mismatch writes
    nothing and returns `stale_view`; a wrong-kind item returns `bad_response`
    and stays pending. The POST itself is never retried (`post_once`).
    """
    decision = args.decision
    wire = ALLOW_WIRE if decision == "allowed-once" else DENY_WIRE
    expect = getattr(args, "expect", None)
    expected_task = getattr(args, "task", None)
    registry = read_registry(getattr(args, "registry", None))
    gw = Gateway()
    stream, stream_id, client_id, frames = open_event_stream(gw)
    try:
        pending = approval_frames(frames)
        # A question sitting under the same id must be refused as wrong-kind,
        # not reported as absent: the caller's mistake is about TYPE, and the
        # pending item has to survive so it can still be answered correctly.
        if not pending:
            others = [frame for frame in question_frames(frames)
                      if args.approval_id in {
                          str(frame.get("eventId")),
                          str(_question_key(frame)),
                          str(((frame.get("request") or {}).get("wait") or {}).get("callId")),
                      }]
            if others:
                check_frame_kind(others[0], "approval/request")
            refuse(
                CODE_NOT_PENDING,
                "approval " + str(args.approval_id) + " is not pending: it never "
                "existed, was already answered, or the turn ended. Nothing was "
                "answered and nothing is retried.",
                approvalId=args.approval_id,
            )
        exact = [frame for frame in pending if frame.get("eventId") == args.approval_id]
        by_call = [
            frame
            for frame in pending
            if (frame.get("request") or {}).get("callId") == args.approval_id
        ]
        candidates = exact or by_call
        if not candidates:
            refuse(
                CODE_NOT_PENDING,
                "approval " + str(args.approval_id) + " is not pending: it never "
                "existed, was already answered, or the turn ended. Nothing was "
                "answered and nothing is retried.",
                approvalId=args.approval_id,
            )
        if len(candidates) > 1:
            ids = ", ".join(str(frame.get("eventId")) for frame in candidates)
            refuse(
                CODE_BAD_RESPONSE,
                "approval " + str(args.approval_id) + " is ambiguous (" + ids
                + "). Answer by approvalId. Nothing was answered.",
                candidates=[str(frame.get("eventId")) for frame in candidates],
            )
        frame = candidates[0]
        if str(frame.get("agentId")) != args.session_id:
            refuse(
                CODE_STALE_VIEW,
                "approval " + str(frame.get("eventId")) + " belongs to session "
                + str(frame.get("agentId")) + ", not " + args.session_id
                + ". Nothing was answered.",
                approvalId=frame.get("eventId"),
                observedSession=frame.get("agentId"),
            )
        check_frame_kind(frame, "approval/request")
        event_id = frame.get("eventId")
        # Lineage: the session must still belong to the task the caller named.
        expect_task_of_session(registry, frame.get("agentId"), expected_task)
        preflight_pending(
            expect,
            item_signature(PENDING_KIND_APPROVAL, frame.get("agentId"), event_id),
            "approval " + str(event_id),
        )
        post_once(
            gw,
            EVENTS_RESULT_ENDPOINT,
            {
                "clientId": client_id,
                "eventId": event_id,
                "outcome": {"kind": "result", "value": wire},
            },
        )
    finally:
        stream.close(stream_id)
    if still_pending_after_write(gw, PENDING_KIND_APPROVAL, event_id):
        refuse(
            CODE_NOT_CONFIRMED,
            "approval " + str(event_id) + " is still pending after answering: the "
            "Host did not accept the " + decision + " decision. Nothing is "
            "recorded as answered and nothing is retried.",
            approvalId=event_id, decision=decision,
        )
    captures = load_capture_records()
    described = describe_approval(frame, captures)
    audit = {
        # Same instant format as the plugin's own records (UTC, ISO with Z),
        # so the decisions hook reads both kinds without special-casing.
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "sessionId": described.get("sessionId"),
        "cwd": described.get("cwd") or _session_cwd(gw, args.session_id),
        "toolName": described.get("toolName"),
        "callId": described.get("callId"),
        "approvalId": described.get("approvalId"),
        "summary": described.get("summary"),
        "decision": decision,
        "wireOutcome": wire,
        "rule": "approval-answered:" + str(described.get("policyRule") or "unknown"),
        "via": "gw.py approve",
        "decisionSource": DECISION_SOURCE,
        "requestReason": described.get("reason"),
        "taskId": task_for_session(registry, described.get("sessionId")),
        "expect": expect,
    }
    audit_path = write_audit(audit)
    # Coordination outcome (Step 4): the answer is the event that RESOLVES a
    # pending item, so it is recorded once here — not on every re-read of the
    # approval stream. A repeated approve of the same item cannot resolve it
    # twice (the write above would have been refused as not_pending first).
    outcome = _observe_quietly(
        observe_outcome, PENDING_KIND_APPROVAL, audit["sessionId"],
        audit["approvalId"], decision, task_id=audit["taskId"],
        path=getattr(args, "coordination", None),
    )
    print(
        json.dumps(
            {
                "ok": True,
                "approvalId": audit["approvalId"],
                "sessionId": audit["sessionId"],
                "taskId": audit["taskId"],
                "toolName": audit["toolName"],
                "decision": decision,
                "wireOutcome": wire,
                "audit": audit_path,
                "ledger": _ledger_status(outcome),
            },
            ensure_ascii=False,
        )
    )
    return 0


# ---------------------------------------------------------------------------
# Browserless questions (Jin, 2026-12-05).
#
# `ask_user_question` reaches a Client over the SAME forwarded-event mux that
# carries approvals, under a different event name and with an answer shaped
# like the tool's own result:
#
#   <- {"type":"waterfall","event":"user-questions/request","eventId":...,
#       "agentId":...,"request":{"questions":[{"id","question","header",
#       "options":[{"label","description"}]}],"wait":{"callId":...,"timed":?}}}
#   POST /api/$events/result
#     {"args":{"clientId":...,"eventId":...,
#      "outcome":{"kind":"result",
#                 "value":{"answers":[{"id":"word","selected":["BETA"]}]}}}}
#
# Evidence: dsh-api-remotes/src/remote-events.ts:57 registers the event in
# 'waterfall' mode; dsh-user-questions/src/index.ts:346-352 awaits the
# waterfall; dsh-api-gateway/src/index.ts:673-689 builds the frame and
# :708-732 accepts a result only from the stream the frame was delivered to.
# The legacy (blocking) tool call never appears in the `userQuestions`
# projection, so a live frame is the only listing surface for it.
#
# A TIMED call that already returned `pending` is the other surface: its
# projection row is 'continued' and only the `userQuestions/answer` Remote can
# answer it, by steering a user message into the resumed session
# (dsh-user-questions/src/index.ts:170-211). This bridge answers live frames
# through $events/result and continued rows through that Remote.
# ---------------------------------------------------------------------------

QUESTIONS_DIR = CONFIG.questions_dir


def question_frames(frames):
    return [frame for frame in frames if frame.get("event") == "user-questions/request"]


def _question_key(frame):
    """Identity of one pending request: its tool call when it names one, else
    the forwarded event id (a legacy blocking call carries no call id)."""
    wait = (frame.get("request") or {}).get("wait") or {}
    return wait.get("callId") or frame.get("eventId")


def _question_items(request):
    """Project the wire question objects into the fields this bridge reads."""
    items = []
    for item in request.get("questions") or []:
        if not isinstance(item, dict):
            continue
        options = []
        for option in item.get("options") or []:
            if not isinstance(option, dict):
                continue
            options.append(
                {
                    "label": option.get("label"),
                    "description": option.get("description"),
                }
            )
        intent = item.get("intent")
        items.append(
            {
                "id": item.get("id"),
                "question": item.get("question"),
                "header": item.get("header"),
                "detail": item.get("detail"),
                "multiSelect": bool(item.get("multiSelect")),
                "intent": intent.get("kind") if isinstance(intent, dict) else None,
                "options": options,
            }
        )
    return items


def session_meta(gw):
    """sessionId -> title/cwd/running, read from the session list projections.

    Titles live in `projections.values.title`, not at the item top level, which
    is why the watcher's old top-level read showed an empty title.
    """
    meta = {}
    try:
        listing = gw.call("session/list", {"_request": {}})
    except Exception:
        return meta
    for item in (listing or {}).get("items") or []:
        session_id = item.get("sessionId")
        if not session_id:
            continue
        values = (item.get("projections") or {}).get("values") or {}
        meta[session_id] = {
            "title": values.get("title") or "",
            "cwd": item.get("cwd") or values.get("workingDirectory") or "",
            "running": item.get("running"),
            "updatedAt": item.get("updatedAt"),
        }
    return meta


def describe_question(session_id, call_id, event_id, transport, timed, questions, meta, state):
    """One row for `gw.py questions` and for the audit record."""
    info = (meta or {}).get(session_id) or {}
    primary = questions[0] if questions else {}
    return {
        "sessionId": session_id,
        "sessionTitle": info.get("title") or "",
        "cwd": info.get("cwd") or "",
        "questionId": call_id or event_id,
        "callId": call_id,
        "eventId": event_id,
        "transport": transport,
        "state": state,
        "timed": bool(timed),
        "questionTitle": primary.get("header") or primary.get("question") or "",
        "question": primary.get("question") or "",
        "detail": primary.get("detail"),
        "options": [option.get("label") for option in primary.get("options") or []],
        "optionDetails": primary.get("options") or [],
        "questions": questions,
    }


def continued_question_rows(gw, meta):
    """Timed questions whose foreground wait already ended ('continued' rows).

    These are the only ones the WebUI can still answer after the fact, and the
    only ones reached through the `userQuestions/answer` Remote rather than the
    event mux.
    """
    rows = []
    try:
        listing = gw.call("session/list", {"_request": {}})
    except Exception:
        return rows
    for item in (listing or {}).get("items") or []:
        session_id = item.get("sessionId")
        values = (item.get("projections") or {}).get("values") or {}
        active = (values.get("userQuestions") or {}).get("active") or []
        for row in active:
            if not isinstance(row, dict) or row.get("state") != "continued":
                continue
            rows.append(
                describe_question(
                    session_id,
                    row.get("callId"),
                    None,
                    "userQuestions/answer",
                    True,
                    _question_items(row),
                    meta,
                    "continued",
                )
            )
    return rows


def cmd_questions(args):
    gw = Gateway()
    stream, stream_id, client_id, frames = open_event_stream(gw)
    try:
        pending = question_frames(frames)
    finally:
        stream.close(stream_id)
    meta = session_meta(gw)
    rows = []
    for frame in pending:
        request = frame.get("request") or {}
        wait = request.get("wait") or {}
        rows.append(
            describe_question(
                frame.get("agentId"),
                wait.get("callId"),
                frame.get("eventId"),
                "$events/result",
                wait.get("timed"),
                _question_items(request),
                meta,
                "open",
            )
        )
    seen = {(row.get("sessionId"), row.get("questionId")) for row in rows}
    for row in continued_question_rows(gw, meta):
        if (row.get("sessionId"), row.get("questionId")) in seen:
            continue
        rows.append(row)
    if args.session:
        rows = [row for row in rows if row.get("sessionId") == args.session]
    payload = {"clientId": client_id, "count": len(rows), "questions": rows}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if not rows:
        print("no pending questions")
        return
    for row in rows:
        print("question " + str(row["questionId"]))
        print("  session  " + str(row.get("sessionId")))
        print("  title    " + str(row.get("sessionTitle")))
        print("  cwd      " + str(row.get("cwd")))
        print("  state    " + str(row.get("state")) + " (" + str(row.get("transport")) + ")")
        print("  asked    " + str(row.get("questionTitle")))
        if row.get("question") and row.get("question") != row.get("questionTitle"):
            print("  text     " + str(row.get("question")))
        if row.get("detail"):
            print("  detail   " + str(row.get("detail")))
        labels = row.get("options") or []
        if labels:
            print("  options  " + "  ".join(str(i + 1) + ") " + str(l) for i, l in enumerate(labels)))
        if len(row.get("questions") or []) > 1:
            print("  parts    " + ", ".join(str(part.get("id")) for part in row["questions"]))


class AnswerRejected(Exception):
    """An answer the pending question cannot accept; nothing was sent."""


def _answer_for(question, raw, force_custom):
    """One answer item for one question, resolving indices and exact labels."""
    question_id = question.get("id")
    options = question.get("options") or []
    labels = [option.get("label") for option in options if option.get("label") is not None]
    if force_custom or not labels:
        return {"id": question_id, "selected": [], "custom": raw}, raw
    text = str(raw).strip()
    if text.isdigit():
        index = int(text)
        if 1 <= index <= len(labels):
            return {"id": question_id, "selected": [labels[index - 1]]}, labels[index - 1]
        if 0 <= index < len(labels):
            return {"id": question_id, "selected": [labels[index]]}, labels[index]
        raise AnswerRejected(
            "answer " + json.dumps(raw) + " is not an option index of question "
            + json.dumps(question_id) + " (1-" + str(len(labels)) + ")"
        )
    if raw in labels:
        return {"id": question_id, "selected": [raw]}, raw
    folded = [label for label in labels if str(label).casefold() == text.casefold()]
    if len(folded) == 1:
        return {"id": question_id, "selected": [folded[0]]}, folded[0]
    raise AnswerRejected(
        "answer " + json.dumps(raw) + " matches no option of question "
        + json.dumps(question_id) + " (offered: " + ", ".join(str(l) for l in labels) + "); "
        "pass --custom to send it as free text"
    )


def build_answers(questions, args):
    """One answer item per question of the request, plus the answered one.

    `<questionId>` names either the request (call id / event id) or one of its
    question ids. A request with several questions needs `--also id=<answer>`
    for every remaining part, because the Host validates the whole batch.
    """
    target = None
    for question in questions:
        if str(question.get("id")) == str(args.question_id):
            target = question
            break
    if target is None and len(questions) == 1:
        target = questions[0]
    if target is None:
        raise AnswerRejected(
            "that pending request has " + str(len(questions)) + " questions ("
            + ", ".join(str(question.get("id")) for question in questions)
            + "); name one of those question ids"
        )
    extras = dict(args.also or {})
    answers = []
    answered = None
    for question in questions:
        question_id = str(question.get("id"))
        if question is target:
            item, label = _answer_for(question, args.answer, args.custom)
            answered = {
                "id": question_id,
                "question": question.get("question"),
                "header": question.get("header"),
                "raw": args.answer,
                "label": label,
                "selected": item["selected"],
                "custom": item.get("custom"),
            }
            answers.append(item)
        elif question_id in extras:
            item, _label = _answer_for(question, extras[question_id], args.custom)
            answers.append(item)
        else:
            raise AnswerRejected(
                "this request also asks " + json.dumps(question_id)
                + "; add --also " + question_id + "=<answer> so the batch is complete"
            )
    return answers, answered


def question_still_pending(gw, event_id):
    """After answering, confirm the Host actually withdrew the frame.

    The Host silently ignores a result for an event that is no longer pending
    (`api-gateway` receiveRemoteEventResult), so a blind POST can look
    successful while answering nothing.
    """
    stream, stream_id, _client_id, frames = open_event_stream(gw)
    try:
        return any(frame.get("eventId") == event_id for frame in question_frames(frames))
    finally:
        stream.close(stream_id)


def _question_identities(frame):
    """Every id a caller may use to name this pending question."""
    wait = (frame.get("request") or {}).get("wait") or {}
    identities = {str(_question_key(frame)), str(frame.get("eventId"))}
    if wait.get("callId"):
        identities.add(str(wait.get("callId")))
    for item in (frame.get("request") or {}).get("questions") or []:
        if item.get("id") is not None:
            identities.add(str(item.get("id")))
    return identities


def _refuse_not_pending(question_id):
    refuse(
        CODE_NOT_PENDING,
        "question " + str(question_id) + " is not pending: it never existed, was "
        "already answered, or the turn ended. Nothing was answered and nothing "
        "is retried.",
        questionId=question_id,
    )


def cmd_answer(args):
    """Answer one pending question exactly once, with a typed refusal.

    PREFLIGHT: the single event-mux open supplies both the pending frame and the
    freshness token, so `--expect <pendingKey>` / `--task <taskId>` cost no
    extra read; a mismatch writes nothing (`stale_view`). The answer is validated
    against the item's OWN options (`bad_response`, item stays pending), and the
    follow-up path refuses a session that is merely running (`blocked`) so a
    steering prompt can never be mistaken for an answer.
    """
    expect = getattr(args, "expect", None)
    expected_task = getattr(args, "task", None)
    registry = read_registry(getattr(args, "registry", None))
    gw = Gateway()
    stream, stream_id, client_id, frames = open_event_stream(gw)
    try:
        exact = []
        wrong_kind = []
        for frame in frames:
            if args.session_id and str(frame.get("agentId")) != args.session_id:
                continue
            if frame_kind(frame) == "approval/request":
                if str(args.question_id) in {
                    str(frame.get("eventId")),
                    str(((frame.get("request") or {}).get("callId"))),
                }:
                    wrong_kind.append(frame)
                continue
            if str(args.question_id) in _question_identities(frame):
                exact.append(frame)
        if len(exact) > 1:
            ids = ", ".join(str(frame.get("eventId")) for frame in exact)
            refuse(
                CODE_BAD_RESPONSE,
                "question " + str(args.question_id) + " is ambiguous (" + ids
                + "). Answer by questionId. Nothing was answered.",
                candidates=[str(frame.get("eventId")) for frame in exact],
            )
        frame = exact[0] if exact else None
        if frame is None and wrong_kind:
            check_frame_kind(wrong_kind[0], "user-questions/request")
        if frame is not None:
            check_frame_kind(frame, "user-questions/request")
            try:
                answers, answered = build_answers(
                    _question_items(frame.get("request") or {}), args
                )
            except AnswerRejected as error:
                refuse(CODE_BAD_RESPONSE,
                       "nothing was answered: " + str(error),
                       questionId=args.question_id)
            expect_task_of_session(registry, frame.get("agentId"), expected_task)
            preflight_pending(
                expect,
                item_signature(PENDING_KIND_QUESTION, frame.get("agentId"),
                               _question_key(frame)),
                "question " + str(_question_key(frame)),
            )
            meta = session_meta(gw)
            event_id = frame.get("eventId")
            post_once(
                gw,
                EVENTS_RESULT_ENDPOINT,
                {
                    "clientId": client_id,
                    "eventId": event_id,
                    "outcome": {"kind": "result", "value": {"answers": answers}},
                },
            )
            transport = "$events/result"
            session_id = frame.get("agentId")
            question_key = _question_key(frame)
            call_id = ((frame.get("request") or {}).get("wait") or {}).get("callId")
            question_title = answered.get("header") or answered.get("question") or ""
        else:
            meta = session_meta(gw)
            rows = [
                row
                for row in continued_question_rows(gw, meta)
                if not args.session_id or row.get("sessionId") == args.session_id
            ]
            matches = [
                row
                for row in rows
                if str(args.question_id)
                in {str(row.get("questionId")), str(row.get("callId"))}
                or any(str(part.get("id")) == str(args.question_id) for part in row.get("questions") or [])
            ]
            if not matches:
                _refuse_not_pending(args.question_id)
            row = matches[0]
            try:
                answers, answered = build_answers(row.get("questions") or [], args)
            except AnswerRejected as error:
                refuse(CODE_BAD_RESPONSE,
                       "nothing was answered: " + str(error),
                       questionId=args.question_id)
            expect_task_of_session(registry, row.get("sessionId"), expected_task)
            preflight_pending(
                expect,
                item_signature(PENDING_KIND_QUESTION, row.get("sessionId"),
                               row.get("questionId")),
                "question " + str(row.get("questionId")),
            )
            try:
                accepted = post_once(
                    gw,
                    "userQuestions/answer",
                    {
                        "agentId": row.get("sessionId"),
                        "callId": row.get("callId"),
                        "answer": {"answers": answers},
                    },
                )
            except Refused as failure:
                # unknown_outcome: the write may or may not have landed. Name
                # the item and the transport on the refusal so the operator can
                # re-read before deciding; never re-send.
                failure.detail = dict(failure.detail or {})
                failure.detail.setdefault("sessionId", row.get("sessionId"))
                failure.detail.setdefault("questionId", row.get("questionId"))
                failure.detail.setdefault("transport", "userQuestions/answer")
                raise
            if accepted is not True:
                # `answer()` returns false for a question that is no longer
                # continued: that is a race, so the typed code is not_pending.
                _refuse_not_pending(row.get("questionId"))
            transport = "userQuestions/answer"
            event_id = None
            session_id = row.get("sessionId")
            question_key = row.get("questionId")
            call_id = row.get("callId")
            question_title = answered.get("header") or answered.get("question") or ""
    finally:
        stream.close(stream_id)
    if event_id is not None and still_pending_after_write(gw, PENDING_KIND_QUESTION, event_id):
        refuse(
            CODE_NOT_CONFIRMED,
            "question " + str(event_id) + " is still pending after answering: the "
            "Host did not accept the answer. Nothing is recorded as answered and "
            "nothing is retried.",
            questionId=question_key,
        )
    info = meta.get(session_id) or {}
    audit = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "sessionId": session_id,
        "sessionTitle": info.get("title") or "",
        "cwd": info.get("cwd") or _session_cwd(gw, session_id),
        "questionId": question_key,
        "callId": call_id,
        "eventId": event_id,
        "transport": transport,
        "questionTitle": question_title,
        "answer": answered.get("raw"),
        "resolvedLabel": answered.get("label"),
        "answers": answers,
        "wireOutcome": "answered",
        "via": "gw.py answer",
        "decisionSource": DECISION_SOURCE,
        "taskId": task_for_session(registry, session_id),
        "expect": expect,
    }
    audit_path = write_audit(audit, QUESTIONS_DIR)
    # Same rule as `approve`: the answer is the event that resolves the item.
    outcome = _observe_quietly(
        observe_outcome, PENDING_KIND_QUESTION, session_id, question_key,
        "answered", task_id=audit["taskId"],
        path=getattr(args, "coordination", None),
    )
    print(
        json.dumps(
            {
                "ok": True,
                "sessionId": session_id,
                "taskId": audit["taskId"],
                "questionId": question_key,
                "answer": answered.get("raw"),
                "resolvedLabel": answered.get("label"),
                "transport": transport,
                "audit": audit_path,
                "ledger": _ledger_status(outcome),
            },
            ensure_ascii=False,
        )
    )
    return 0


def execute_command(gw, session_id, line):
    """Run a native slash command through the Commands Remote (the route
    the WebUI's live.command() uses). session/prompt would only queue the
    text as an ordinary user message, so commands must go through here."""
    return gw.call(
        "commands/execute",
        {"agentId": session_id, "line": line, "submittedAttachments": []},
    )


def current_preset(gw, session_id):
    listing = gw.call("session/list", {"_request": {}})
    for item in (listing or {}).get("items", []):
        if item.get("sessionId") == session_id:
            values = (item.get("projections") or {}).get("values") or {}
            perms = values.get("permissions") or {}
            return perms.get("currentValue")
    return None


def extract_texts(records):
    """Pull assistant text out of session/events records."""
    texts = []
    for rec in records or []:
        event = rec.get("event") or {}
        if event.get("type") != "assistant/message":
            continue
        msg = (event.get("data") or {}).get("message") or {}
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    texts.append(part.get("text", ""))
        elif isinstance(content, str):
            texts.append(content)
    return texts


def fetch_texts(gw, session_id):
    page = gw.call(
        "session/events",
        {
            "request": {
                "address": {"kind": "session", "sessionId": session_id},
                "maxMessages": 50,
            }
        },
    )
    records = (page or {}).get("records") or []
    return extract_texts(records), records


GUARDRAIL = ""
# Jin (2026-12-02): the @local/dsh-loop-guard plugin now handles loop
# prevention, so the anti-loop "Working rules" footer is no longer appended
# to gateway tasks.
# Jin (2026-12-05): gw.py's own loop watchdog (event polling, session/cancel
# + recovery re-prompts, "loop_detected" status) is REMOVED — gw.py never
# intervenes in a run. Loop protection is the loop-guard plugin's job alone;
# gw.py only records the plugin's outcomes in the run JSON at the end.


# ---------------------------------------------------------------------------
# Launch registry + stable task identity + cheap completions view.
#
# WHY (Jin, 2026-12-05): a turn/end notification only says a session finished.
# To surface one operator-side without archaeology you also need to know WHICH
# bridge run it belongs to and WHICH report artifact it produced.
#
# WHY v2 (Agentlink Step 3, 2026-12-07): a run id is not an identity. A task can
# be resumed in a second session, spawn subagents, and be followed up several
# times — and "how many continuations has THIS task had?" must not be answered
# by counting sessions or by trusting a caller's memory. So the registry now
# carries an immutable `taskId` with the sessions that belong to it:
#
#   ~/DSH/muse-bridge/session-registry.json
#     {"version":2,
#      "tasks":   {"<taskId>":{"taskId","runId","cwd","taskSummary","createdAt",
#                              "updatedAt","sessions":[...],"continuationCount",
#                              "continuations":[{"sessionId","runId","at"}],
#                              "descendants":[{"sessionId","parentSessionId",
#                                              "origin","depth","at"}]}},
#      "sessions":{"<sessionId>":{"runId","cwd","taskSummary","launchedAt",
#                                 "outFile","taskId"}}}
#
# `sessions` keeps its v1 shape and meaning — the notify plugin's
# `registry.sessions[sessionId].runId` lookup and the pending rows read it — and
# `taskId` is the only field added there. `tasks` is the new identity layer.
#
# POINTERS ONLY: a task stores ids, a 200-character one-line summary, and
# timestamps. No prompt body, no tool arguments, no message text ever enters
# this file; the run JSON / event log stay the place where bodies live.
#
# BOUNDED BY CONSTRUCTION: retention prune (30 days), a hard task cap, a hard
# session cap, per-task row folds, and a byte ceiling that folds again if the
# document is still too big. `fold_registry` is the single place that trims, and
# it runs on every write, so the file cannot grow without a cap.
#
# gw.py run writes the entry right after session/create succeeds — i.e. before
# the task prompt is queued — so every turn/end of a bridge-launched session can
# be joined to its run id. Writes merge under an advisory lock and land with an
# atomic replace, so concurrent launches never lose each other's entries.
# ---------------------------------------------------------------------------

REGISTRY_PATH = CONFIG.registry_file
REGISTRY_VERSION = 2
REGISTRY_RETENTION_MS = 30 * 24 * 60 * 60 * 1000
REGISTRY_MAX_TASKS = 200        # newest tasks kept; older ones fold away
REGISTRY_MAX_SESSIONS = 400     # newest session entries kept
REGISTRY_MAX_BYTES = 256 * 1024  # hard ceiling; folds harder when exceeded
CONTINUATION_MAX = 3            # follow-ups allowed per taskId, uniquely
CONTINUATION_MAX_ROWS = 5       # stored continuation rows per task (fold)
DESCENDANT_MAX_ROWS = 20        # stored descendant sessions per task (fold)
DESCENDANT_MAX_DEPTH = 3        # how far down the parentSessionId chain we walk
TASK_ID_PREFIX = "task-"
TASK_SUMMARY_MAX = 200
NOTIFICATIONS_DIR = CONFIG.notifications_dir
RUNS_DIR = CONFIG.runs_dir

# Closing-line grammar shared with the notify plugin: an ALL-CAPS token whose
# last underscore segment is a closing suffix. The LAST such token wins.
CLOSING_SUFFIXES = ("OK", "CLOSED_OK", "CLOSED_BLOCKED", "BLOCKED", "DONE")
CLOSING_TOKEN_RE = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")
REPORT_LINK_ANGLE_RE = re.compile(r"\]\(\s*<([^>]+)>")
REPORT_LINK_RE = re.compile(r"\]\(\s*([^)\s<>]+)")
REPORT_TICKED_RE = re.compile(r"`((?:~|/)[^`\n]*?\.(?:md|markdown|txt))`")
REPORT_BARE_RE = re.compile(
    r"(?:^|[\s(\[])((?:~|/)[^\s)\]\"'`,<>]*?\.(?:md|markdown|txt))(?=$|[\s)\]\"',.;:])",
    re.MULTILINE,
)


def _normalize_report_path(raw):
    """Trim prose punctuation, expand ~, and insist on an absolute path."""
    if not isinstance(raw, str):
        return None
    value = raw.strip().rstrip(".,;:!?])}")
    if not value:
        return None
    if value.startswith("~/"):
        value = str(Path.home()) + value[1:]
    # Markdown links are written as `(</abs/path>)` in some reports, which
    # normalizes to a doubled leading slash; keep exactly one.
    value = re.sub(r"^/+", "/", value) if value.startswith("/") else value
    if not value.startswith("/") or "\n" in value or "\t" in value:
        return None
    return value


def extract_report_path(text):
    """The report path a final message names (markdown link beats bare path)."""
    if not isinstance(text, str) or not text:
        return None
    for pattern in (REPORT_LINK_ANGLE_RE, REPORT_LINK_RE, REPORT_TICKED_RE, REPORT_BARE_RE):
        found = None
        for match in pattern.finditer(text):
            value = _normalize_report_path(match.group(1))
            if value is not None:
                found = value
        if found is not None:
            return found
    return None


def extract_closing_line(text):
    """The closing-line token a final message ends on, or None."""
    if not isinstance(text, str) or not text:
        return None
    found = None
    for match in CLOSING_TOKEN_RE.finditer(text):
        token = match.group(0)
        if token.split("_")[-1] in CLOSING_SUFFIXES:
            found = token
    return found


def _iso_to_ms(value):
    """Epoch milliseconds from an ISO-8601 timestamp, or None.

    Python 3.11+ accepts a trailing `Z`; older builds need it rewritten.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def _empty_registry():
    return {"version": REGISTRY_VERSION, "tasks": {}, "sessions": {}}


def _registry_document(path):
    """Parse the registry file into a dict, or an empty document."""
    target = Path(path) if path else REGISTRY_PATH
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_registry()
    if not isinstance(data, dict):
        return _empty_registry()
    return data


def _clean_task(task_id, entry):
    """One task record with v2 field types enforced. Pointers only, no bodies."""
    if not isinstance(entry, dict):
        return None
    summary = str(entry.get("taskSummary") or "")[:TASK_SUMMARY_MAX]
    sessions = [str(item) for item in entry.get("sessions") or [] if item]
    continuations = []
    for item in entry.get("continuations") or []:
        if isinstance(item, dict) and item.get("sessionId"):
            continuations.append({
                "sessionId": str(item["sessionId"]),
                "runId": item.get("runId"),
                "at": item.get("at"),
            })
    descendants = []
    for item in entry.get("descendants") or []:
        if isinstance(item, dict) and item.get("sessionId"):
            descendants.append({
                "sessionId": str(item["sessionId"]),
                "parentSessionId": item.get("parentSessionId"),
                "origin": item.get("origin"),
                "depth": int(item.get("depth") or 1),
                "at": item.get("at"),
            })
    clean = {
        "taskId": str(task_id),
        "runId": entry.get("runId"),
        "cwd": entry.get("cwd"),
        "taskSummary": summary,
        "createdAt": int(entry.get("createdAt") or entry.get("updatedAt") or 0),
        "updatedAt": int(entry.get("updatedAt") or entry.get("createdAt") or 0),
        "sessions": sessions,
        "continuationCount": int(entry.get("continuationCount") or 0),
        "continuations": continuations,
        "descendants": descendants,
    }
    # An in-flight follow-up reservation: the count is already spent, the
    # session does not exist yet. Keeping it here is what makes the count
    # exactly-once across concurrent launchers.
    reservation = entry.get("reservation")
    if isinstance(reservation, dict) and reservation.get("token"):
        clean["reservation"] = reservation
    return clean


def _clean_session(session_id, entry):
    """One v1-compatible session record (unchanged keys) plus its taskId."""
    if not isinstance(entry, dict):
        return None
    clean = {
        "runId": entry.get("runId"),
        "cwd": entry.get("cwd"),
        "taskSummary": str(entry.get("taskSummary") or "")[:TASK_SUMMARY_MAX],
        "launchedAt": int(entry.get("launchedAt") or 0),
        "outFile": entry.get("outFile"),
    }
    if entry.get("taskId"):
        clean["taskId"] = str(entry["taskId"])
    return clean


def legacy_task_id(session_id, run_id=None):
    """A stable taskId for a pre-v2 launch: derived, never random.

    Deterministic on purpose — reading the same v1 registry twice must produce
    the same id, otherwise a continuation count would depend on read order.
    """
    digest = hashlib.sha1(("legacy:" + str(session_id)).encode("utf-8")).hexdigest()[:8]
    base = _safe_name(run_id)[:32] if run_id else "session"
    return TASK_ID_PREFIX + base + "-" + digest


def read_registry(path=None):
    """Load the registry; a missing or corrupt file reads as empty.

    A v1 document is upgraded IN MEMORY (one derived task per launch session)
    without rewriting the file, so every reader sees both layers and an old
    registry keeps working without a migration step.
    """
    data = _registry_document(path)
    raw_sessions = data.get("sessions")
    if not isinstance(raw_sessions, dict):
        raw_sessions = {}
    sessions = {}
    for session_id, entry in raw_sessions.items():
        clean = _clean_session(session_id, entry)
        if clean is not None:
            sessions[session_id] = clean
    raw_tasks = data.get("tasks")
    if not isinstance(raw_tasks, dict):
        raw_tasks = {}
    tasks = {}
    for task_id, entry in raw_tasks.items():
        clean = _clean_task(task_id, entry)
        if clean is not None:
            tasks[clean["taskId"]] = clean
    for session_id, entry in sessions.items():
        if entry.get("taskId"):
            continue
        derived = legacy_task_id(session_id, entry.get("runId"))
        entry["taskId"] = derived
        if derived not in tasks:
            tasks[derived] = {
                "taskId": derived,
                "runId": entry.get("runId"),
                "cwd": entry.get("cwd"),
                "taskSummary": entry.get("taskSummary") or "",
                "createdAt": entry.get("launchedAt") or 0,
                "updatedAt": entry.get("launchedAt") or 0,
                "sessions": [session_id],
                "continuationCount": 0,
                "continuations": [],
                "descendants": [],
            }
    return {"version": REGISTRY_VERSION, "tasks": tasks, "sessions": sessions}


def write_registry(registry, path=None):
    """Fold, then publish atomically (temp file + os.replace)."""
    target = Path(path) if path else REGISTRY_PATH
    fold_registry(registry)
    target.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(registry, ensure_ascii=False, indent=2) + "\n"
    temp = target.with_name(target.name + ".tmp-" + str(os.getpid()) + "-" + uuid.uuid4().hex[:6])
    temp.write_text(body, encoding="utf-8")
    os.replace(temp, target)
    return target


def new_task_id(run_id, now_ms=None):
    """A fresh immutable taskId: readable prefix, collision-proof suffix."""
    stamp = int(now_ms if now_ms is not None else time.time() * 1000)
    base = _safe_name(run_id)[:32] if run_id else "task"
    return TASK_ID_PREFIX + base + "-" + str(stamp) + "-" + uuid.uuid4().hex[:8]


def task_for_session(registry, session_id):
    """The taskId a session belongs to, from either layer. None when unknown."""
    entry = ((registry or {}).get("sessions") or {}).get(session_id) or {}
    if entry.get("taskId"):
        return entry["taskId"]
    for task_id, task in ((registry or {}).get("tasks") or {}).items():
        if session_id in (task.get("sessions") or []):
            return task_id
        if session_id in [row.get("sessionId") for row in task.get("continuations") or []]:
            return task_id
        if session_id in [row.get("sessionId") for row in task.get("descendants") or []]:
            return task_id
    return None


def lineage_of(registry, session_id):
    """`{taskId, continuationCount}` for a session, resolved in one pass."""
    task_id = task_for_session(registry, session_id)
    if not task_id:
        return {"taskId": None, "continuationCount": None}
    return {"taskId": task_id,
            "continuationCount": continuation_state(registry, task_id)[0]}


def task_entry(registry, task_id):
    return ((registry or {}).get("tasks") or {}).get(task_id)


def continuation_state(registry, task_id):
    """`(used, allowed, remaining)` follow-up budget for one task."""
    task = task_entry(registry, task_id) or {}
    used = int(task.get("continuationCount") or 0)
    return used, CONTINUATION_MAX, max(0, CONTINUATION_MAX - used)


def fold_registry(registry, now_ms=None, byte_budget=None):
    """Trim `registry` in place: retention, row folds, hard caps, byte ceiling.

    The ONLY place the registry shrinks, and every write calls it, so the file
    has a bound independent of how many launches happen. Order matters:
    retention first (time is the owner's real intent), then per-task row folds
    (the count stays exact while old rows stop accumulating), then hard caps
    (newest wins), and only if the serialized document is still over budget,
    the oldest tasks go.
    """
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    budget = REGISTRY_MAX_BYTES if byte_budget is None else int(byte_budget)
    cutoff = now - REGISTRY_RETENTION_MS
    tasks = registry.get("tasks")
    if not isinstance(tasks, dict):
        tasks = {}
    sessions = registry.get("sessions")
    if not isinstance(sessions, dict):
        sessions = {}
    for task_id in [key for key, task in tasks.items()
                    if int((task or {}).get("updatedAt") or 0) < cutoff]:
        tasks.pop(task_id, None)
    for session_id in [key for key, entry in sessions.items()
                       if int((entry or {}).get("launchedAt") or 0) < cutoff]:
        sessions.pop(session_id, None)
    for task in tasks.values():
        rows = task.get("continuations") or []
        if len(rows) > CONTINUATION_MAX_ROWS:
            task["continuations"] = rows[-CONTINUATION_MAX_ROWS:]
        rows = task.get("descendants") or []
        if len(rows) > DESCENDANT_MAX_ROWS:
            # Keep shallow entries first so parents outlive grandchildren.
            rows = sorted(rows, key=lambda row: (int(row.get("depth") or 1),
                                                 str(row.get("at") or "")))
            task["descendants"] = rows[:DESCENDANT_MAX_ROWS]
    ordered = sorted(tasks.values(), key=lambda task: int(task.get("updatedAt") or 0))
    for task in ordered[:max(0, len(ordered) - REGISTRY_MAX_TASKS)]:
        tasks.pop(task.get("taskId"), None)
    ordered_sessions = sorted(sessions.items(),
                              key=lambda pair: int((pair[1] or {}).get("launchedAt") or 0))
    for session_id, _entry in ordered_sessions[:max(0, len(ordered_sessions) - REGISTRY_MAX_SESSIONS)]:
        sessions.pop(session_id, None)
    registry["tasks"] = tasks
    registry["sessions"] = sessions
    registry["version"] = REGISTRY_VERSION
    if budget > 0:
        while len(tasks) > 1:
            body = json.dumps(registry, ensure_ascii=False, indent=2)
            if len(body.encode("utf-8")) <= budget:
                break
            oldest = min(tasks.values(), key=lambda task: int(task.get("updatedAt") or 0))
            tasks.pop(oldest.get("taskId"), None)
    return registry


@contextlib.contextmanager
def _registry_lock(target):
    """Exclusive flock around read-modify-write of the registry document."""
    Path(str(target) + ".lock").parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(target) + ".lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _summary_of(task_text):
    text = (task_text or "").strip()
    return text.splitlines()[0][:TASK_SUMMARY_MAX] if text else ""


def reserve_task_launch(run_id, cwd, task_text, out_file, registry_path=None,
                        task_id=None, continuation=False):
    """Mint or join a task BEFORE any session exists; return the reservation.

    A first launch mints the immutable taskId. A follow-up (`continuation`)
    spends one slot of the task's budget here, under the registry lock, so two
    concurrent follow-ups can never both spend the last one — and a launch that
    then fails at session/create calls `abort_task_launch` to give the slot
    back. Nothing about the task is guessed from the caller's memory: a taskId
    that is not in the registry is a `stale_view`, not a new task.
    """
    target = Path(registry_path) if registry_path else REGISTRY_PATH
    now = int(time.time() * 1000)
    summary = _summary_of(task_text)
    token = uuid.uuid4().hex
    with _registry_lock(target):
        registry = read_registry(target)
        tasks = registry["tasks"]
        if task_id:
            task = tasks.get(task_id)
            if task is None:
                refuse(
                    CODE_STALE_VIEW,
                    "task " + str(task_id) + " is not in the launch registry: it "
                    "never existed or has aged out. Nothing was written; start a "
                    "new task instead of continuing a phantom one.",
                    taskId=task_id,
                )
            if continuation:
                used, allowed, remaining = continuation_state(registry, task_id)
                if remaining <= 0:
                    refuse(
                        CODE_CONTINUATION_LIMIT,
                        "task " + str(task_id) + " has used all " + str(allowed)
                        + " follow-ups (" + str(used) + " recorded). Nothing was "
                        "written; finish the task or start a new one.",
                        taskId=task_id, continuationCount=used,
                        continuationMax=allowed,
                    )
                task["continuationCount"] = used + 1
                task["reservation"] = {"token": token, "runId": run_id, "at": _iso_now()}
            else:
                task["reservation"] = {"token": token, "runId": run_id, "at": _iso_now()}
        else:
            task_id = new_task_id(run_id, now)
            while task_id in tasks:
                task_id = new_task_id(run_id, now)
            tasks[task_id] = {
                "taskId": task_id,
                "runId": run_id,
                "cwd": cwd,
                "taskSummary": summary,
                "createdAt": now,
                "updatedAt": now,
                "sessions": [],
                "continuationCount": 0,
                "continuations": [],
                "descendants": [],
                "reservation": {"token": token, "runId": run_id, "at": _iso_now()},
            }
            task = tasks[task_id]
        task["updatedAt"] = now
        if not task.get("cwd"):
            task["cwd"] = cwd
        if not task.get("runId"):
            task["runId"] = run_id
        if not task.get("taskSummary"):
            task["taskSummary"] = summary
        write_registry(registry, target)
        used, allowed, remaining = continuation_state(registry, task_id)
        return {
            "taskId": task_id,
            "task": task_entry(registry, task_id),
            "token": token,
            "continuation": bool(continuation),
            "continuationCount": used,
            "continuationMax": allowed,
            "continuationRemaining": remaining,
            "target": target,
            "registryPath": str(target),
        }


def commit_task_launch(reservation, session_id, registry_path=None):
    """Bind the created session to the reserved task; return the task record.

    One write: the session entry (v1 shape + taskId) plus the task's session
    list and — for a follow-up — its continuation row, in the same document so
    the mapping cannot end up half-recorded.
    """
    target = Path(registry_path) if registry_path else (
        Path(reservation.get("registryPath")) if reservation.get("registryPath") else REGISTRY_PATH)
    task_id = reservation["taskId"]
    with _registry_lock(target):
        registry = read_registry(target)
        task = registry["tasks"].get(task_id)
        if task is None:
            refuse(
                CODE_STALE_VIEW,
                "task " + str(task_id) + " vanished from the launch registry while "
                "its session was being created. The session " + str(session_id)
                + " exists but is not recorded; re-read with `gw.py tasks`.",
                taskId=task_id, sessionId=session_id,
            )
        if reservation.get("continuation"):
            task.setdefault("continuations", []).append({
                "sessionId": session_id,
                "runId": reservation.get("task", {}).get("runId"),
                "at": _iso_now(),
            })
        task.setdefault("sessions", [])
        if session_id not in task["sessions"]:
            task["sessions"].append(session_id)
        task.pop("reservation", None)
        task["updatedAt"] = int(time.time() * 1000)
        existing = registry["sessions"].get(session_id) or {}
        entry = {
            "runId": existing.get("runId") or (reservation.get("task") or {}).get("runId"),
            "cwd": existing.get("cwd") or task.get("cwd"),
            "taskSummary": existing.get("taskSummary") or task.get("taskSummary") or "",
            "launchedAt": existing.get("launchedAt") or int(time.time() * 1000),
            "outFile": existing.get("outFile"),
            "taskId": task_id,
        }
        registry["sessions"][session_id] = entry
        write_registry(registry, target)
        used, allowed, remaining = continuation_state(registry, task_id)
        return {
            "taskId": task_id,
            "task": task_entry(registry, task_id),
            "session": entry,
            "continuationCount": used,
            "continuationMax": allowed,
            "continuationRemaining": remaining,
            "registryPath": str(target),
        }


def abort_task_launch(reservation, registry_path=None, reason="session/create failed"):
    """Give back a reservation whose session never appeared. Never raises."""
    if not isinstance(reservation, dict) or not reservation.get("taskId"):
        return None
    target = Path(registry_path) if registry_path else (
        Path(reservation.get("registryPath")) if reservation.get("registryPath") else REGISTRY_PATH)
    try:
        with _registry_lock(target):
            registry = read_registry(target)
            task = registry["tasks"].get(reservation["taskId"])
            if task is None:
                return None
            if reservation.get("continuation"):
                if int(task.get("continuationCount") or 0) > 0:
                    task["continuationCount"] = int(task["continuationCount"]) - 1
            held = task.get("reservation") or {}
            if held.get("token") == reservation.get("token"):
                task.pop("reservation", None)
            # A launch that never produced a session leaves nothing behind: the
            # task was minted seconds ago, owns no session and has no follow-up,
            # so keeping it would only be a phantom row in `gw.py tasks`.
            if (not task.get("sessions") and not task.get("continuations")
                    and int(task.get("continuationCount") or 0) == 0):
                registry["tasks"].pop(reservation["taskId"], None)
                write_registry(registry, target)
                return {"taskId": reservation["taskId"], "removed": True,
                        "continuationCount": 0, "reason": reason}
            task["updatedAt"] = int(time.time() * 1000)
            write_registry(registry, target)
            return {"taskId": reservation["taskId"],
                    "continuationCount": int(task.get("continuationCount") or 0),
                    "reason": reason}
    except Exception:
        return None


def register_launch(session_id, run_id, cwd, task_text, out_file, registry_path=None):
    """One-shot v1-compatible launch record: reserve, commit, return the path.

    Kept because callers outside `gw.py run` (and older scripts) only need the
    registry path back; the reservation/abort pair is unavailable here, which is
    exactly why `cmd_run` uses the two-phase functions instead.
    """
    reservation = reserve_task_launch(run_id, cwd, task_text, out_file,
                                      registry_path=registry_path)
    committed = commit_task_launch(reservation, session_id, registry_path=registry_path)
    return Path(committed["registryPath"])


def record_descendants(registry_path=None, task_id=None, listing=None,
                       max_depth=DESCENDANT_MAX_DEPTH):
    """Record subagent/descendant sessions of a task from ONE session listing.

    DSH exposes lineage on the listing item itself (`parentSessionId` plus
    `origin:"subagent"`), so provenance costs no extra RPC when the caller
    passes a listing it already fetched. Only the low-frequency `gw.py tasks
    --refresh` fetches one. Returns the rows it added; never raises.
    """
    target = Path(registry_path) if registry_path else REGISTRY_PATH
    items = listing.get("items") if isinstance(listing, dict) else None
    if not isinstance(items, list):
        return []
    parent_of = {}
    for item in items:
        if isinstance(item, dict) and item.get("sessionId"):
            parent_of[str(item["sessionId"])] = {
                "parentSessionId": item.get("parentSessionId"),
                "origin": item.get("origin"),
            }
    try:
        with _registry_lock(target):
            registry = read_registry(target)
            tasks = registry["tasks"]
            wanted = [task_id] if task_id else list(tasks)
            recorded = []
            for wanted_id in wanted:
                task = tasks.get(wanted_id)
                if task is None:
                    continue
                known = {row.get("sessionId") for row in task.get("descendants") or []}
                frontier = list(task.get("sessions") or [])
                frontier.extend(row.get("sessionId") for row in task.get("continuations") or [])
                for depth in range(1, max_depth + 1):
                    children = [(sid, info) for sid, info in parent_of.items()
                                if info.get("parentSessionId") in frontier]
                    if not children:
                        break
                    for sid, info in children:
                        if sid in known:
                            continue
                        task.setdefault("descendants", []).append({
                            "sessionId": sid,
                            "parentSessionId": info.get("parentSessionId"),
                            "origin": info.get("origin") or "unknown",
                            "depth": depth,
                            "at": _iso_now(),
                        })
                        known.add(sid)
                        recorded.append({"taskId": wanted_id, "sessionId": sid,
                                         "origin": info.get("origin") or "unknown",
                                         "depth": depth})
                    frontier = [sid for sid, _info in children]
            if recorded:
                for wanted_id in wanted:
                    if wanted_id in tasks:
                        tasks[wanted_id]["updatedAt"] = int(time.time() * 1000)
                write_registry(registry, target)
            return recorded
    except Exception:
        return []


def task_rows(registry):
    """Every task as one printable row, newest first, with its lineage."""
    rows = []
    for task in (registry or {}).get("tasks", {}).values():
        used, allowed, remaining = continuation_state(registry, task.get("taskId"))
        rows.append({
            "taskId": task.get("taskId"),
            "runId": task.get("runId"),
            "cwd": task.get("cwd"),
            "taskSummary": task.get("taskSummary"),
            "createdAt": task.get("createdAt"),
            "updatedAt": task.get("updatedAt"),
            "sessions": list(task.get("sessions") or []),
            "continuationCount": used,
            "continuationMax": allowed,
            "continuationRemaining": remaining,
            "continuations": list(task.get("continuations") or []),
            "descendants": list(task.get("descendants") or []),
        })
    rows.sort(key=lambda row: int(row.get("updatedAt") or 0), reverse=True)
    return rows


def cmd_tasks(args):
    """`gw.py tasks`: taskId -> sessionId(s), follow-up budget, descendants."""
    registry = read_registry(getattr(args, "registry", None))
    refreshed = []
    if getattr(args, "refresh", False):
        gw = Gateway()
        refreshed = record_descendants(
            registry_path=getattr(args, "registry", None),
            task_id=getattr(args, "task_id", None),
            listing=gw.call("session/list", {"_request": {}}),
        )
        registry = read_registry(getattr(args, "registry", None))
    rows = task_rows(registry)
    if getattr(args, "task_id", None):
        rows = [row for row in rows if row.get("taskId") == args.task_id]
    if getattr(args, "session", None):
        wanted = args.session
        rows = [row for row in rows
                if wanted in (row.get("sessions") or [])
                or wanted in [item.get("sessionId") for item in row.get("continuations") or []]
                or wanted in [item.get("sessionId") for item in row.get("descendants") or []]]
    if getattr(args, "json", False):
        print(json.dumps({"count": len(rows), "tasks": rows,
                          "refreshed": refreshed}, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("no tasks in the launch registry")
        return 0
    for row in rows:
        print("task " + str(row["taskId"]))
        if row.get("runId"):
            print("  run           " + str(row.get("runId")))
        print("  cwd           " + str(row.get("cwd")))
        print("  summary       " + str(row.get("taskSummary") or ""))
        print("  continuations " + str(row.get("continuationCount"))
              + " of " + str(row.get("continuationMax"))
              + " used (" + str(row.get("continuationRemaining")) + " left)")
        for item in row.get("continuations") or []:
            print("    follow-up   " + str(item.get("sessionId"))
                  + "  run=" + str(item.get("runId")) + "  at=" + str(item.get("at")))
        print("  sessions      " + (", ".join(row.get("sessions") or []) or "none"))
        for item in row.get("descendants") or []:
            print("  descendant    " + str(item.get("sessionId"))
                  + "  parent=" + str(item.get("parentSessionId"))
                  + "  origin=" + str(item.get("origin"))
                  + "  depth=" + str(item.get("depth")))
    if refreshed:
        print("")
        print("recorded " + str(len(refreshed)) + " new descendant session(s)")
    return 0


# ---------------------------------------------------------------------------
# Coordination ledger and cursors (Agentlink Step 4, spec items 5+6, 2026-12-07).
#
# WHY: the bridge already knows, per finished turn, that a turn ended and what
# the bridge decided — but that knowledge lived in three unbounded, body-bearing
# places (run JSON, notifications, audit records), and nothing could tell a
# consumer "you already acted on this" or "you missed something". Nothing here
# is a second copy of the conversation: a record points at it.
#
# WHAT THIS IS: ONE bounded file of POINTERS plus a monotonic cursor per
# coordination stream. A record is exactly
#     cursor, stream, kind, dedupe, at, sessionId, seq, turn, status,
#     taskId, runId, reportPath
# and nothing else — no prompt text, no tool arguments, no assistant message.
# Conversation truth stays in DSH history; this ledger says only that a
# coordination event happened and what it points to. `_clean_coordination_entry`
# enforces that allow-list on BOTH the write and the read path, so a future
# caller cannot leak a body into it by accident.
#
# WHY ONE FILE AND NOT ONE PER EVENT: a per-event file would turn every
# completion into two writes and every read into a directory scan. One document
# is read once, appended in one atomic replace, and folded to its caps. Nothing
# here runs on its own: the cursor advances at the low-frequency commands that
# already read these streams (`completions`, `pending`), at the two writes that
# already happen (`approve`, `answer`), and `doctor` reports the size. There is
# no daemon, no timer, no polling and no per-token or per-event write.
#
# CAPS (decided up front, never silent): <= COORDINATION_MAX_ENTRIES records and
# <= COORDINATION_MAX_BYTES on disk, folded OLDEST FIRST on every write, plus
# COORDINATION_RETENTION_MS of age. `cursor`, `count`, `streamCursor` and the
# folded watermarks are NEVER folded away, so a reader can always tell where it
# stands — which is what makes an honest gap report possible:
#
#   already_processed  (sessionId, seq) is already in the ledger: do NOT act
#                      twice. Exact for every retained record and for the last
#                      COORDINATION_DEDUPE_MEMORY folded keys.
#   unrecoverable_gap  the requested cursor is behind records the count/byte
#                      caps folded away: the window cannot be reconstructed.
#                      Never reported as success.
#   cursor_expired     the requested cursor is behind records dropped for AGE:
#                      older than retention. Re-read the stream itself instead
#                      of expecting the ledger to replay it.
#   cursor_ahead       the cursor is beyond the high-water mark: the ledger was
#                      reset or recreated. Re-read from 0.
# ---------------------------------------------------------------------------

COORDINATION_PATH = Path(CONFIG.coordination_file)
COORDINATION_VERSION = 1
COORDINATION_MAX_ENTRIES = 1000
COORDINATION_MAX_BYTES = 256 * 1024
COORDINATION_RETENTION_MS = 30 * 24 * 60 * 60 * 1000
COORDINATION_DEDUPE_MEMORY = 512   # folded dedupe hashes remembered (bounded)
COORDINATION_FIELD_MAX = 400       # a pointer longer than this is not a pointer
COORDINATION_STREAMS = ("completion", "pending", "outcome")
CODE_UNRECOVERABLE_GAP = "unrecoverable_gap"
CODE_CURSOR_EXPIRED = "cursor_expired"
CODE_CURSOR_AHEAD = "cursor_ahead"
# A turn that ended without a final assistant message is its own outcome, not
# an empty success: "the waiter saw the turn close" is not "the agent delivered".
TERMINAL_MISSING_FINAL = "terminal_missing_final"
COORDINATION_POINTER_KEYS = (
    "cursor", "stream", "kind", "dedupe", "at", "sessionId", "seq", "turn",
    "status", "taskId", "runId", "reportPath",
)


def _pointer_text(value, limit=COORDINATION_FIELD_MAX):
    """A pointer field: a short string, never a body."""
    if value is None:
        return None
    text = str(value)
    return text[:limit]


def _clean_coordination_entry(raw):
    """One record with the pointer allow-list enforced. No body can enter."""
    if not isinstance(raw, dict):
        return None
    try:
        cursor = int(raw.get("cursor") or 0)
    except (TypeError, ValueError):
        return None
    if cursor <= 0:
        return None
    stream = str(raw.get("stream") or "")
    if stream not in COORDINATION_STREAMS:
        return None
    clean = {"cursor": cursor, "stream": stream}
    for key in ("kind", "dedupe", "sessionId", "status", "taskId", "runId",
                "reportPath"):
        cleaned = _pointer_text(raw.get(key))
        if cleaned is not None:
            clean[key] = cleaned
    try:
        clean["at"] = int(raw.get("at") or 0)
    except (TypeError, ValueError):
        clean["at"] = 0
    for key in ("seq", "turn"):
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            clean[key] = value
    # Field order is stable so the file reads in the documented order.
    return {key: clean[key] for key in COORDINATION_POINTER_KEYS if key in clean}


def _empty_coordination():
    return {
        "version": COORDINATION_VERSION,
        "cursor": 0,                 # monotonic high-water mark, never folded
        "count": 0,                  # records ever recorded, never folded
        "streamCursor": {name: 0 for name in COORDINATION_STREAMS},
        "foldedThroughCursor": 0,    # highest cursor whose record is gone
        "expiredThroughCursor": 0,   # highest cursor dropped for AGE
        "folded": {"records": 0, "throughCursor": 0, "throughAt": None,
                   "reason": None, "at": None},
        "foldedDedupe": [],
        "entries": [],
    }


def _coordination_int(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def read_coordination(path=None):
    """Load the ledger; a missing or corrupt file reads as empty.

    Read-side tolerance only: junk entries are dropped and a document that
    lies about its own watermarks is repaired in memory (the high-water mark is
    the MAX of the recorded value and the highest retained cursor), never
    silently lowered.
    """
    target = Path(path) if path else COORDINATION_PATH
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_coordination()
    if not isinstance(data, dict):
        return _empty_coordination()
    document = _empty_coordination()
    document["cursor"] = _coordination_int(data.get("cursor"))
    document["count"] = _coordination_int(data.get("count"))
    streams = data.get("streamCursor")
    if isinstance(streams, dict):
        for name in COORDINATION_STREAMS:
            document["streamCursor"][name] = _coordination_int(streams.get(name))
    document["foldedThroughCursor"] = _coordination_int(data.get("foldedThroughCursor"))
    document["expiredThroughCursor"] = _coordination_int(data.get("expiredThroughCursor"))
    folded = data.get("folded")
    if isinstance(folded, dict):
        document["folded"] = {
            "records": _coordination_int(folded.get("records")),
            "throughCursor": _coordination_int(folded.get("throughCursor")),
            "throughAt": folded.get("throughAt"),
            "reason": folded.get("reason"),
            "at": folded.get("at"),
        }
    seen = data.get("foldedDedupe")
    if isinstance(seen, list):
        document["foldedDedupe"] = [str(item)[:64] for item in seen[-COORDINATION_DEDUPE_MEMORY:]]
    entries = []
    for item in data.get("entries") or []:
        clean = _clean_coordination_entry(item)
        if clean is not None:
            entries.append(clean)
    entries.sort(key=lambda entry: entry["cursor"])
    if len(entries) > COORDINATION_MAX_ENTRIES:
        entries = entries[-COORDINATION_MAX_ENTRIES:]
    document["entries"] = entries
    highest = entries[-1]["cursor"] if entries else 0
    document["cursor"] = max(document["cursor"], highest,
                             document["foldedThroughCursor"])
    document["count"] = max(document["count"], document["cursor"])
    return document


def _write_coordination(document, target):
    """Publish atomically (temp file + os.replace), like the registry."""
    body = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(target.name + ".tmp-" + str(os.getpid())
                            + "-" + uuid.uuid4().hex[:6])
    temp.write_text(body, encoding="utf-8")
    os.replace(temp, target)
    return target


def _dedupe_hash(dedupe):
    return hashlib.sha1(str(dedupe).encode("utf-8")).hexdigest()[:16]


def fold_coordination(document, now_ms=None, byte_budget=None, max_entries=None):
    """Trim the ledger in place: age first, then count, then bytes.

    The ONLY place the ledger shrinks. Oldest first, because the newest
    coordination events are the ones a consumer still has to act on.
    `cursor`, `count`, `streamCursor`, `foldedThroughCursor` and
    `expiredThroughCursor` only ever move FORWARD, so a folded record is
    reported as a gap instead of disappearing quietly.
    """
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    budget = COORDINATION_MAX_BYTES if byte_budget is None else int(byte_budget)
    cap = COORDINATION_MAX_ENTRIES if max_entries is None else int(max_entries)
    cutoff = now - COORDINATION_RETENTION_MS
    document.update({"version": COORDINATION_VERSION,
                     "cursor": max(0, _coordination_int(document.get("cursor"))),
                     "count": max(0, _coordination_int(document.get("count")))})
    streams = document.get("streamCursor")
    if not isinstance(streams, dict):
        streams = {}
    for name in COORDINATION_STREAMS:
        streams[name] = max(0, _coordination_int(streams.get(name)))
    document["streamCursor"] = streams
    document["foldedThroughCursor"] = max(
        0, _coordination_int(document.get("foldedThroughCursor")))
    document["expiredThroughCursor"] = max(
        0, _coordination_int(document.get("expiredThroughCursor")))
    folded = document.get("folded")
    if not isinstance(folded, dict):
        folded = {"records": 0, "throughCursor": 0, "throughAt": None,
                  "reason": None, "at": None}
    folded["records"] = max(0, _coordination_int(folded.get("records")))
    folded["throughCursor"] = max(0, _coordination_int(folded.get("throughCursor")))
    document["folded"] = folded
    entries = [entry for entry in document.get("entries") or []
               if isinstance(entry, dict)]
    entries.sort(key=lambda entry: _coordination_int(entry.get("cursor")))
    remembered = document.get("foldedDedupe")
    if not isinstance(remembered, list):
        remembered = []

    def remove(count, reason):
        if count <= 0:
            return
        removed = entries[:count]
        del entries[:count]
        for entry in removed:
            cursor = _coordination_int(entry.get("cursor"))
            document["foldedThroughCursor"] = max(
                document["foldedThroughCursor"], cursor)
            if reason == "retention":
                document["expiredThroughCursor"] = max(
                    document["expiredThroughCursor"], cursor)
            folded["throughCursor"] = max(folded["throughCursor"], cursor)
            if entry.get("at"):
                previous = folded.get("throughAt")
                folded["throughAt"] = (max(str(previous), str(entry["at"]))
                                       if previous else str(entry["at"]))
            if entry.get("dedupe"):
                remembered.append(_dedupe_hash(entry["dedupe"]))
        folded["records"] += len(removed)
        folded["reason"] = reason
        folded["at"] = int(now)
        if len(remembered) > COORDINATION_DEDUPE_MEMORY:
            del remembered[:-COORDINATION_DEDUPE_MEMORY]

    # (1) AGE: only the leading run, because entries are cursor-ordered and a
    # retained tail must stay contiguous with foldedThroughCursor. A record
    # with no timestamp (at <= 0) is NOT old: "we do not know when" must never
    # expire data early, so it stops the age pass and the caps below handle it.
    expired = 0
    for entry in entries:
        stamp = _coordination_int(entry.get("at"))
        if 0 < stamp < cutoff:
            expired += 1
        else:
            break
    remove(expired, "retention")
    # (2) COUNT.
    remove(len(entries) - cap, "entries")
    # (3) BYTES: the serialized document, as it will actually be written.
    document["entries"] = entries
    while entries and len(json.dumps(document, ensure_ascii=False, indent=2)
                          .encode("utf-8")) > budget:
        remove(1, "bytes")
        document["entries"] = entries
    document["entries"] = entries
    document["foldedDedupe"] = [str(item)[:64] for item in remembered]
    return document


def append_coordination_many(items, path=None):
    """Append coordination records in ONE lock/read/fold/write cycle.

    `items` are dicts with stream/kind/dedupe/at and optional pointers. Returns
    per-dedupe outcomes plus the ledger's new state. Nothing is written when
    every item is already recorded (a repeated read stays a read), and the file
    is not created at all for an empty stream.
    """
    target = Path(path) if path else COORDINATION_PATH
    results = {}
    pending_items = []
    for item in items or []:
        dedupe = _pointer_text((item or {}).get("dedupe"), 300)
        if not dedupe:
            continue
        if dedupe not in results:
            results[dedupe] = {"status": "already_processed", "cursor": None,
                               "folded": True}
            pending_items.append(item)
        # A stream that repeats the same key inside one call is one record.
    if not pending_items:
        document = read_coordination(target)
        for dedupe in results:
            results[dedupe] = {"status": "already_processed", "cursor": None,
                               "folded": False}
        return {"written": False, "cursor": document["cursor"],
                "count": document["count"], "created": [],
                "duplicates": sorted(results), "results": results}
    with _registry_lock(target):
        document = read_coordination(target)
        created = []
        for item in pending_items:
            dedupe = _pointer_text(item.get("dedupe"), 300)
            if _dedupe_hash(dedupe) in (document.get("foldedDedupe") or []):
                results[dedupe] = {"status": "already_processed", "cursor": None,
                                   "folded": True}
                continue
            existing = [entry for entry in document["entries"]
                        if entry.get("dedupe") == dedupe]
            if existing:
                results[dedupe] = {"status": "already_processed",
                                   "cursor": existing[0]["cursor"],
                                   "folded": False}
                continue
            cursor = _coordination_int(document.get("cursor")) + 1
            # A record written now IS from now: an absent timestamp would make
            # the retention pass treat it as "unknown age" and never expire it.
            written_at = item.get("at")
            entry = _clean_coordination_entry({
                "cursor": cursor,
                "stream": item.get("stream"),
                "kind": item.get("kind") or item.get("stream"),
                "dedupe": dedupe,
                "at": int(written_at) if written_at is not None else int(time.time() * 1000),
                "sessionId": item.get("sessionId"),
                "seq": item.get("seq"),
                "turn": item.get("turn"),
                "status": item.get("status"),
                "taskId": item.get("taskId"),
                "runId": item.get("runId"),
                "reportPath": item.get("reportPath"),
            })
            if entry is None:   # unknown stream: nothing is recorded for it
                results[dedupe] = {"status": "rejected", "cursor": None,
                                   "folded": False}
                continue
            document["entries"].append(entry)
            document["cursor"] = cursor
            document["count"] = _coordination_int(document.get("count")) + 1
            document["streamCursor"][entry["stream"]] = cursor
            created.append(dedupe)
            results[dedupe] = {"status": "recorded", "cursor": cursor,
                               "folded": False}
        written = False
        if created:
            fold_coordination(document)
            _write_coordination(document, target)
            written = True
        return {"written": written, "cursor": document["cursor"],
                "count": document["count"], "created": created,
                "duplicates": sorted(key for key in results
                                     if results[key]["status"] == "already_processed"),
                "results": results}


def append_coordination(stream, kind, dedupe, at=None, session_id=None, seq=None,
                        turn=None, status=None, task_id=None, run_id=None,
                        report_path=None, path=None):
    """Record ONE coordination event. A duplicate is reported, never re-added."""
    item = {
        "stream": stream, "kind": kind, "dedupe": dedupe,
        "at": int(at if at is not None else time.time() * 1000),
        "sessionId": session_id, "seq": seq, "turn": turn, "status": status,
        "taskId": task_id, "runId": run_id, "reportPath": report_path,
    }
    result = append_coordination_many([item], path=path)
    outcome = (result.get("results") or {}).get(_pointer_text(dedupe, 300)) or {}
    outcome = dict(outcome)
    outcome["cursor"] = result.get("cursor")
    return outcome


def coordination_window(since_cursor=0, stream=None, limit=None, path=None):
    """Read the ledger from `since_cursor`; refuse a window it cannot replay.

    A gap is never returned as an empty (and therefore "successful") list.
    """
    document = read_coordination(path)
    since = max(0, _coordination_int(since_cursor))
    high = document["cursor"]
    if since > high:
        refuse(
            CODE_CURSOR_AHEAD,
            "cursor " + str(since) + " is ahead of the coordination ledger "
            "high-water mark " + str(high) + ": this ledger never issued it "
            "(it was reset or recreated). Re-read from 0; nothing is reported "
            "as complete for that cursor.",
            cursor=since, highWater=high, ledger=str(Path(path) if path else COORDINATION_PATH),
        )
    folded_through = document["foldedThroughCursor"]
    if since < folded_through:
        retained_from = folded_through + 1
        if since < document["expiredThroughCursor"]:
            refuse(
                CODE_CURSOR_EXPIRED,
                "cursor " + str(since) + " is behind retention: records "
                + str(since + 1) + "-" + str(folded_through) + " were dropped "
                "for age (retention " + str(COORDINATION_RETENTION_MS) + " ms). "
                "The retained window starts at " + str(retained_from) + "; the "
                "streams themselves still hold the history. Nothing is reported "
                "as gap-free.",
                cursor=since, retainedFrom=retained_from,
                expiredThroughCursor=document["expiredThroughCursor"],
                retentionMs=COORDINATION_RETENTION_MS,
                ledger=str(Path(path) if path else COORDINATION_PATH),
            )
        refuse(
            CODE_UNRECOVERABLE_GAP,
            "cursor " + str(since) + " cannot be reconciled: records "
            + str(since + 1) + "-" + str(folded_through) + " were folded away "
            "by the " + str(document["folded"].get("reason") or "cap")
            + " cap and cannot be reconstructed. The retained window starts at "
            + str(retained_from) + ". This is a gap, not an empty window.",
            cursor=since, retainedFrom=retained_from,
            foldedThroughCursor=folded_through,
            foldReason=document["folded"].get("reason"),
            maxEntries=COORDINATION_MAX_ENTRIES,
            maxBytes=COORDINATION_MAX_BYTES,
            ledger=str(Path(path) if path else COORDINATION_PATH),
        )
    entries = [entry for entry in document["entries"]
               if entry["cursor"] > since
               and (stream is None or entry.get("stream") == stream)]
    if limit is not None:
        entries = entries[:max(0, int(limit))]
    return {
        "cursor": high,
        "sinceCursor": since,
        "stream": stream,
        "streamCursor": dict(document["streamCursor"]),
        "count": document["count"],
        "retained": {"from": folded_through + 1, "to": high,
                     "entries": len(document["entries"])},
        "folded": dict(document["folded"],
                       foldedThroughCursor=folded_through,
                       expiredThroughCursor=document["expiredThroughCursor"]),
        "gap": None,
        "entries": entries,
    }


def cmd_coordination(args):
    """`gw.py coordination`: the pointer ledger, with honest gap reporting."""
    window = coordination_window(
        since_cursor=getattr(args, "since_cursor", None) or 0,
        stream=getattr(args, "stream", None),
        limit=getattr(args, "limit", None),
        path=getattr(args, "coordination", None),
    )
    if getattr(args, "json", False):
        print(json.dumps(window, ensure_ascii=False, indent=2))
        return 0
    print("cursor      " + str(window["cursor"])
          + "  (count " + str(window["count"]) + ", retained "
          + str(window["retained"]["from"]) + "-" + str(window["retained"]["to"])
          + ", " + str(window["retained"]["entries"]) + " record(s))")
    print("streams     " + "  ".join(key + "=" + str(value)
                                     for key, value in window["streamCursor"].items()))
    folded = window["folded"]
    if folded.get("records"):
        print("folded      " + str(folded.get("records")) + " record(s) through cursor "
              + str(folded.get("foldedThroughCursor"))
              + " (" + str(folded.get("reason")) + "); expired through "
              + str(folded.get("expiredThroughCursor")))
    if not window["entries"]:
        print("no coordination records after cursor " + str(window["sinceCursor"]))
        return 0
    for entry in window["entries"]:
        line = (str(entry.get("cursor")).rjust(6) + "  "
                + str(entry.get("stream") or "?").ljust(10) + " "
                + str(entry.get("kind") or "?").ljust(12) + " "
                + str(entry.get("status") or "-").ljust(22) + " "
                + str(entry.get("sessionId") or "-"))
        print(line)
        if entry.get("taskId") or entry.get("runId") or entry.get("reportPath"):
            print("             task=" + str(entry.get("taskId") or "-")
                  + " run=" + str(entry.get("runId") or "-")
                  + " report=" + str(entry.get("reportPath") or "-"))
    return 0


def completion_dedupe(record):
    """Identity of one finished turn: (sessionId, seq).

    `seq` is the turn number when the notification names one, else the ending
    timestamp in ms — both stable across replays, neither a body. Kept in ONE
    place so the reader and the writer can never disagree about identity.
    """
    turn = record.get("turn")
    seq = turn if isinstance(turn, int) and not isinstance(turn, bool) else record.get("endedAt")
    return str(record.get("sessionId")) + ":" + str(seq)


def observe_completions(records, path=None):
    """Record every completion the command just read; duplicates are flagged."""
    items = []
    for record in records or []:
        items.append({
            "stream": "completion", "kind": "completion",
            "dedupe": completion_dedupe(record),
            "at": record.get("endedAt"), "sessionId": record.get("sessionId"),
            "seq": record.get("endedAt"), "turn": record.get("turn"),
            "status": record.get("terminal"),
            "taskId": record.get("taskId"), "runId": record.get("runId"),
            "reportPath": record.get("reportPath"),
        })
    return append_coordination_many(items, path=path)


def observe_pending(rows, path=None):
    """Record every user-blocking pending the snapshot just showed."""
    items = []
    for row in rows or []:
        at = row.get("pendingSinceMs")
        if not isinstance(at, int):
            at = _iso_to_ms(row.get("pendingSince")) or int(time.time() * 1000)
        items.append({
            "stream": "pending", "kind": row.get("pendingKind") or "pending",
            "dedupe": str(row.get("sessionId")) + ":" + str(row.get("key")),
            "at": at, "sessionId": row.get("sessionId"), "seq": at,
            "status": "pending", "taskId": row.get("taskId"),
            "runId": row.get("runId"),
        })
    return append_coordination_many(items, path=path)


def observe_outcome(kind, session_id, item_id, status, at=None, task_id=None,
                    run_id=None, path=None):
    """Record one answered approval/question (kind = approval|question)."""
    when = int(at if at is not None else time.time() * 1000)
    return append_coordination(
        "outcome", kind, str(session_id) + ":" + str(item_id), at=when,
        session_id=session_id, seq=when, status=status, task_id=task_id,
        run_id=run_id, path=path,
    )


def terminal_of(end_kind=None, run_status=None, final_text=None,
                last_message=None):
    """How a finished turn ended, from a reader's point of view.

    `terminal_missing_final` exists because "the waiter saw the turn close" is
    not "the agent delivered": a turn that ends completed with no assistant
    message at all used to reach a consumer as an empty success. It is reported
    as its own terminal instead, so a caller can retry or escalate rather than
    mark work done.
    """
    kind = (str(end_kind).strip().lower() if end_kind else "") or None
    # A genuine failure or a loop-guard kill outranks the endKind: the turn may
    # have "ended", but the bridge's own verdict says it did not deliver. A
    # waiter TIMEOUT does not outrank an ending — the waiter gave up waiting,
    # the turn still ended, and `endKind`/delivery decide what it delivered.
    if run_status in ("failed", "killed_by_loop_guard"):
        return run_status
    if kind in (None, "completed"):
        delivered = bool((final_text or "").strip()) or bool((last_message or "").strip())
        return "completed" if delivered else TERMINAL_MISSING_FINAL
    return kind


def _assistant_text_from_record(record):
    """Join the text blocks of one assistant/message record."""
    data = record.get("data") or {}
    message = data.get("message") or {}
    blocks = message.get("content")
    if not isinstance(blocks, list):
        return ""
    parts = []
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(parts).strip()


def read_run_records(path):
    """Read one run JSON; unreadable or malformed files yield None."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def index_runs_by_session(runs_dir=None):
    """Map sessionId -> best run JSON path, for notifications with no runId.

    Notifications written before schema v2 (and any turn that ended after its
    gw.py waiter gave up) carry no run id. The run JSONs still record
    `session_id`, so one directory scan recovers the join. A `completed` run
    wins over a `timeout` one; ties break on the newest file.
    """
    runs = Path(runs_dir) if runs_dir else RUNS_DIR
    try:
        paths = sorted(runs.glob("gw-*.json"))
    except OSError:
        return {}
    best = {}
    for path in paths:
        run = read_run_records(path)
        if not isinstance(run, dict):
            continue
        session_id = run.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            continue
        rank = 1 if run.get("status") == "completed" else 0
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        current = best.get(session_id)
        if current is None or (rank, mtime) >= (current[0], current[1]):
            best[session_id] = (rank, mtime, path, run)
    return {key: (value[2], value[3]) for key, value in best.items()}


def collect_completions(since_ms=None, notifications_dir=None, runs_dir=None, registry_path=None):
    """Join notifications x runs x registry into one completion record each.

    Pure read: nothing here writes, launches, or mutates any state, so it is
    safe to call while sessions are running. A notification drives the record
    (one per finished turn); the run JSON supplies the bridge's own verdict and
    final text; the registry supplies the run id and the task summary.
    """
    notes_dir = Path(notifications_dir) if notifications_dir else NOTIFICATIONS_DIR
    runs = Path(runs_dir) if runs_dir else RUNS_DIR
    registry = read_registry(registry_path)
    registered = registry.get("sessions") or {}
    by_session = index_runs_by_session(runs)

    try:
        note_paths = sorted(notes_dir.glob("*.json"))
    except OSError:
        note_paths = []

    records = []
    for note_path in note_paths:
        try:
            note = json.loads(note_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(note, dict):
            continue
        if note.get("kind") == "pending":
            # A pending notification says a turn is BLOCKED, not finished; it
            # must never appear as a completion (see the pending-surfacing note
            # above `pending_payload`).
            continue
        ended_ms = note.get("turnEndedAt")
        if not isinstance(ended_ms, int):
            unix_time = note.get("unixTime")
            ended_ms = int(unix_time) * 1000 if isinstance(unix_time, (int, float)) else None
        if ended_ms is None:
            # Pre-v2 payloads only carry the ISO fields; `unixTime` floors to
            # the second, so `endedAt` keeps sub-second ordering honest.
            ended_ms = _iso_to_ms(note.get("endedAt")) or _iso_to_ms(note.get("time"))
        if ended_ms is None:
            try:
                ended_ms = int(note_path.stat().st_mtime * 1000)
            except OSError:
                continue
        if since_ms is not None and ended_ms < since_ms:
            continue

        session_id = note.get("sessionId")
        entry = registered.get(session_id) or {}
        run_id = note.get("runId") or entry.get("runId")

        run = None
        run_path = None
        if isinstance(run_id, str) and run_id:
            candidate = runs / (run_id + ".json")
            if candidate.exists():
                run = read_run_records(candidate)
                run_path = candidate
        if run is None:
            # No registry entry (pre-v2 launch, or an external session).
            fallback = by_session.get(session_id)
            if fallback is not None:
                run_path, run = fallback
                if not run_id:
                    run_id = run_path.stem
        # A current run file carries POINTERS (`final.reportPath` /
        # `final.closingLine`) plus the bridge's own `final_terminal`, not the
        # body. Older run files still carry `final_texts` and keep working:
        # that is the only way an already-written history stays readable, and
        # the body is then read only to extract the same two pointers.
        run_pointers = {}
        final_text = ""
        if isinstance(run, dict):
            if isinstance(run.get("final"), dict):
                run_pointers = run["final"]
            else:
                texts = run.get("final_texts") or []
                if isinstance(texts, list) and texts:
                    final_text = texts[-1] if isinstance(texts[-1], str) else ""

        report = (note.get("reportPath") or run_pointers.get("reportPath")
                  or extract_report_path(final_text))
        closing = (note.get("closingLine") or run_pointers.get("closingLine")
                   or extract_closing_line(final_text))
        run_status = run.get("status") if isinstance(run, dict) else None
        if isinstance(run, dict) and run.get("final_terminal"):
            # The launcher already decided this with the whole turn in hand.
            terminal = run["final_terminal"]
        else:
            terminal = terminal_of(
                end_kind=note.get("endKind"),
                run_status=run_status,
                final_text=final_text or run_pointers.get("closingLine"),
                last_message=note.get("lastAssistantMessage"),
            )

        records.append(
            {
                "sessionId": session_id,
                "runId": run_id,
                "cwd": note.get("cwd") or entry.get("cwd"),
                "endedAt": ended_ms,
                "reportPath": report,
                "closingLine": closing,
                "turn": note.get("turn"),
                "endKind": note.get("endKind"),
                "terminal": terminal,
                "reason": note.get("reason"),
                "title": note.get("title"),
                "taskId": entry.get("taskId"),
                "runStatus": run_status,
                "runFile": str(run_path) if run_path else None,
                "notification": str(note_path),
            }
        )

    records.sort(key=lambda item: item["endedAt"], reverse=True)
    return records


def _observe_quietly(action, *args, **kwargs):
    """Record coordination state without ever failing the command it rides on.

    The caller already did the work that matters (it read, it answered, it
    wrote the audit record). Failing that command because a bookkeeping file
    could not be written would turn an observability aid into a new failure
    mode, so a refused or broken ledger degrades to `recorded: false` and says
    why — never to an exception, never to a silent "fine".
    """
    try:
        return action(*args, **kwargs)
    except Refused as error:
        return {"written": False, "error": error.code, "message": str(error)}
    except Exception as error:      # noqa: BLE001 - bookkeeping must not abort
        return {"written": False, "error": type(error).__name__,
                "message": str(error)[:200]}


def _ledger_status(result, dedupe=None):
    """The one-line, consumer-facing view of a coordination write.

    Accepts both shapes this module returns: the batch result of
    `append_coordination_many` (looked up by dedupe) and the single outcome of
    `append_coordination` (already resolved).
    """
    if not isinstance(result, dict) or not result:
        # Nothing was asked of the ledger (e.g. `--no-record`): say so instead
        # of implying a duplicate.
        return {"recorded": False, "reason": "not_recorded"}
    if result.get("error"):
        return {"recorded": False, "reason": result.get("error"),
                "message": result.get("message")}
    if "results" not in result and result.get("status"):
        status = result["status"]
        return {"recorded": status == "recorded", "status": status,
                "cursor": result.get("cursor"),
                "folded": bool(result.get("folded"))}
    outcome = (result.get("results") or {}).get(dedupe) if dedupe else None
    status = (outcome or {}).get("status") or ("recorded" if result.get("written")
                                              else "already_processed")
    return {"recorded": status == "recorded", "status": status,
            "cursor": (outcome or {}).get("cursor") or result.get("cursor"),
            "folded": bool((outcome or {}).get("folded"))}


def cmd_completions(args):
    """Print one JSON completion per finished turn — no session archaeology.

    This is one of the low-frequency reads that advances the coordination
    cursor: the completion it just read is recorded once, and a REPEATED read
    reports `already_processed` instead of looking like fresh work. The record
    itself is unchanged apart from the pointer/terminal additions.
    """
    records = collect_completions(
        since_ms=args.since,
        notifications_dir=args.notifications_dir,
        runs_dir=args.runs_dir,
        registry_path=args.registry,
    )
    if args.limit is not None:
        records = records[: args.limit]
    observed = {}
    if getattr(args, "record", True) and records:
        observed = _observe_quietly(observe_completions, records,
                                    path=getattr(args, "coordination", None))
    for record in records:
        dedupe = completion_dedupe(record)
        record["ledger"] = _ledger_status(observed, dedupe)
        print(json.dumps(record, ensure_ascii=False))


# ---------------------------------------------------------------------------
# Pending surfacing (Jin, 2026-12-05).
#
# WHY: on 2026-12-05 16:41:31 the approver plugin delegated an outbound curl in
# session-f9f528c5-7569-4f00-8ddb-380afaf455ee and the turn blocked. The audit
# record appeared instantly, but NOTHING was pushed anywhere: approvals were
# only visible by polling `pending_watch.py` every 60 s from the operator side,
# and the notify plugin's turn/end channel had no idea an approval existed. The
# operator found out ~100 s later by accident (the user asked for a check).
#
# WHAT OBSERVES A PENDING: the Gateway's forwarded-event mux, not a plugin.
# A user-blocking approval only becomes pending once the waterfall reaches the
# api-remotes forwarder, which parks the chain on a promise until the human
# answers (dsh-api-remotes/src/index.ts:forwardWaterfall). Any plugin listener
# registered AFTER that forwarder therefore never runs while the item is
# pending, and one registered BEFORE it (approver/prepend) sees the request
# before the policy verdict, so it cannot tell an auto-approved call from a
# delegated one. The forwarder is also what publishes the frame to every owner
# `$events` stream, so an out-of-process stream sees EXACTLY the user-blocking
# set: an approval the approver answers itself never reaches the forwarder and
# never produces a frame. That is why the emitter lives here in the bridge and
# not in a plugin — and why it needs no runtime restart.
#
# TWO SURFACES:
#   gw.py pending        one call, one live snapshot of everything blocking.
#   gw.py pending-watch  a long-lived stream that writes a notification the
#                        instant a pending frame arrives.
#
# The notification is schema v2 EXTENDED, never replaced: every existing key
# keeps its position and meaning (turn/end files are byte-identical to before),
# and the pending additions come after `schemaVersion`. `kind: "pending"` is the
# discriminator; `gw.py completions` and chain_check.py skip these files so the
# completion feed stays a completion feed.
# ---------------------------------------------------------------------------

PENDING_KIND_APPROVAL = "approval"
PENDING_KIND_QUESTION = "question"
PENDING_EVENTS = {
    "approval/request": PENDING_KIND_APPROVAL,
    "user-questions/request": PENDING_KIND_QUESTION,
}
PENDING_SEEN_CAP = 400


def _pending_key(pending_kind, session_id, item_id):
    """Deterministic identity of one pending item, used for exactly-once files.

    The notification filename is derived from this hash, so a reconnect replay,
    a second watcher, or a restart all resolve to the same name and the
    exclusive publish refuses to write it twice.
    """
    raw = str(pending_kind) + ":" + str(session_id) + ":" + str(item_id)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _iso_now(when=None):
    moment = when or datetime.now(timezone.utc)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _wait_capture(call_id, captures, timeout=1.5):
    """The approver logs its verdict without awaiting the write, so the audit
    record can land a few ms AFTER the frame we are reacting to. Poll briefly so
    the notification carries the real summary, rule and pending-since instead of
    the frame's fallback text. Bounded well inside the surfacing budget."""
    if not call_id:
        return {}
    found = (captures or {}).get(call_id)
    if found:
        return found
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.1)
        found = load_capture_records().get(call_id)
        if found:
            return found
    return {}


def _pending_row_approval(frame, captures, meta, registry, observed_at):
    described = describe_approval(frame, captures)
    session_id = described.get("sessionId")
    info = (meta or {}).get(session_id) or {}
    entry = ((registry or {}).get("sessions") or {}).get(session_id) or {}
    lineage = lineage_of(registry, session_id)
    capture = _wait_capture(described.get("callId"), captures)
    if capture:
        # The audit record outranks the frame: it carries the policy rule and
        # the decision timestamp, which is the true pending-since.
        described["summary"] = capture.get("summary") or described.get("summary")
        described["policyRule"] = capture.get("rule") or described.get("policyRule")
        described["cwd"] = capture.get("cwd") or described.get("cwd")
        described["toolName"] = capture.get("toolName") or described.get("toolName")
    return {
        "kind": "pending",
        "pendingKind": PENDING_KIND_APPROVAL,
        "key": item_signature(PENDING_KIND_APPROVAL, session_id,
                             described.get("approvalId")),
        # Same value as `key`, named for its only use: hand it back as
        # `--expect` so a write made against this exact view is accepted and a
        # write made against an older one is refused as stale_view.
        "expect": item_signature(PENDING_KIND_APPROVAL, session_id,
                                 described.get("approvalId")),
        "pendingSince": capture.get("ts") or _iso_now(observed_at),
        "observedAt": _iso_now(observed_at),
        "sessionId": session_id,
        "sessionTitle": info.get("title") or "",
        "cwd": described.get("cwd") or info.get("cwd") or "",
        "runId": entry.get("runId"),
        "taskId": lineage.get("taskId"),
        "continuationCount": lineage.get("continuationCount"),
        "approvalId": described.get("approvalId"),
        "callId": described.get("callId"),
        "toolName": described.get("toolName"),
        "summary": described.get("summary"),
        "reason": described.get("reason"),
        "rule": described.get("policyRule"),
    }


def _pending_row_question(frame, meta, registry, observed_at):
    request = frame.get("request") or {}
    wait = request.get("wait") or {}
    questions = _question_items(request)
    primary = questions[0] if questions else {}
    session_id = frame.get("agentId")
    info = (meta or {}).get(session_id) or {}
    entry = ((registry or {}).get("sessions") or {}).get(session_id) or {}
    question_id = _question_key(frame)
    lineage = lineage_of(registry, session_id)
    return {
        "kind": "pending",
        "pendingKind": PENDING_KIND_QUESTION,
        "key": item_signature(PENDING_KIND_QUESTION, session_id, question_id),
        "expect": item_signature(PENDING_KIND_QUESTION, session_id, question_id),
        # A question has no audit record; the frame's arrival IS the moment it
        # started blocking, so observedAt is the pending-since within ms.
        "pendingSince": _iso_now(observed_at),
        "observedAt": _iso_now(observed_at),
        "sessionId": session_id,
        "sessionTitle": info.get("title") or "",
        "cwd": info.get("cwd") or "",
        "runId": entry.get("runId"),
        "taskId": lineage.get("taskId"),
        "continuationCount": lineage.get("continuationCount"),
        "questionId": question_id,
        "callId": wait.get("callId"),
        "eventId": frame.get("eventId"),
        "questionTitle": primary.get("header") or primary.get("question") or "",
        "question": primary.get("question") or "",
        "options": [option.get("label") for option in primary.get("options") or []],
        "count": len(questions),
    }


def pending_rows(frames, captures=None, meta=None, registry=None, observed_at=None):
    """Every user-blocking pending in `frames`, approvals before questions."""
    when = observed_at or datetime.now(timezone.utc)
    rows = [
        _pending_row_approval(frame, captures or {}, meta or {}, registry or {}, when)
        for frame in approval_frames(frames)
    ]
    rows.extend(
        _pending_row_question(frame, meta or {}, registry or {}, when)
        for frame in question_frames(frames)
    )
    rows.sort(key=lambda row: (row.get("pendingKind") != PENDING_KIND_APPROVAL, str(row.get("sessionId"))))
    return rows


def collect_pending(gw):
    """One live read of the forwarded-event mux plus one session listing.

    Approvals that the approver plugin answered itself never reach the mux, so
    this listing IS the user-blocking set: no policy duplication, no second
    source of truth.
    """
    stream, stream_id, _client_id, frames = open_event_stream(gw)
    try:
        pending = list(frames)
    finally:
        stream.close(stream_id)
    return pending_rows(
        pending,
        captures=load_capture_records(),
        meta=session_meta(gw),
        registry=read_registry(),
    )


def publish_exclusive(path, body):
    """Publish `body` at `path` atomically, claiming the name exclusively.

    Same contract as the notify plugin's `publishExclusive`: a private temp file
    in the same directory is hard-linked onto the final name, so a reader never
    sees a partial document and a second writer cannot overwrite the first.
    Filesystems without hard links fall back to an exclusive create followed by
    an atomic replace.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp-" + str(os.getpid()) + "-" + uuid.uuid4().hex[:8])
    temp.write_text(body, encoding="utf-8")
    try:
        try:
            os.link(temp, path)
            return True
        except FileExistsError:
            return False
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.ENOSYS, errno.EXDEV, errno.EOPNOTSUPP, errno.EMLINK):
                raise
            try:
                with open(path, "x", encoding="utf-8"):
                    pass
            except FileExistsError:
                return False
            os.replace(temp, path)
            return True
    finally:
        try:
            temp.unlink()
        except OSError:
            pass


def pending_payload(row):
    """The schema-v2 shape plus the pending additions (existing keys untouched).

    Keys 1-19 keep the exact positions and meanings the turn/end contract gave
    them; a consumer that only reads those reads an empty ending for a pending
    item and must switch on `kind`. Everything pending-specific is appended.
    """
    when = _iso_to_ms(row.get("observedAt")) or int(time.time() * 1000)
    observed = datetime.fromtimestamp(when / 1000, tz=timezone.utc)
    since_iso = row.get("pendingSince")
    since_ms = _iso_to_ms(since_iso) if isinstance(since_iso, str) else None
    body = {
        "sessionId": row.get("sessionId"),
        "cwd": row.get("cwd") or None,
        "event": "pending",
        "reason": None,
        "unixTime": int(observed.timestamp()),
        "time": _iso_now(observed),
        "turn": None,
        "lastAssistantMessage": None,
        "endKind": None,
        "endedAt": None,
        "reasonDetail": None,
        "detail": None,
        "trigger": "pending",
        "turnEndedAt": None,
        "title": row.get("sessionTitle") or None,
        "runId": row.get("runId") or None,
        "reportPath": None,
        "closingLine": None,
        "schemaVersion": 2,
        # --- pending additions (schema v2 extended, never replaced) ---
        "kind": "pending",
        "pendingKind": row.get("pendingKind"),
        "pendingKey": row.get("key"),
        "pendingSince": since_iso,
        "pendingSinceMs": since_ms,
        "observedAt": _iso_now(observed),
        "replay": bool(row.get("replay")),
        # Identity the answering commands accept as `--expect`, so a consumer
        # can hand back exactly the item it saw instead of just its id.
        "expect": row.get("key"),
        "taskId": row.get("taskId"),
        "continuationCount": row.get("continuationCount"),
    }
    if row.get("pendingKind") == PENDING_KIND_APPROVAL:
        body.update(
            {
                "approvalId": row.get("approvalId"),
                "callId": row.get("callId"),
                "toolName": row.get("toolName"),
                "summary": row.get("summary"),
                "rule": row.get("rule"),
                "requestReason": row.get("reason"),
            }
        )
    else:
        body.update(
            {
                "questionId": row.get("questionId"),
                "callId": row.get("callId"),
                "eventId": row.get("eventId"),
                "questionTitle": row.get("questionTitle"),
                "question": row.get("question"),
                "options": row.get("options") or [],
                "questionCount": row.get("count"),
            }
        )
    return body


def write_pending_notification(row, directory=None, logger=None):
    """Write the pending notification once; return its path, or None.

    The name is keyed by the pending identity, not by the clock, so exactly one
    file exists per (session, approvalId|questionId) for all time — a replayed
    frame, a restarted watcher, or a second watcher cannot duplicate it.
    """
    target = Path(directory) if directory is not None else NOTIFICATIONS_DIR
    name = (
        _safe_name(row.get("sessionId"))[:24]
        + "-pending-"
        + str(row.get("pendingKind") or "pending")
        + "-"
        + str(row.get("key") or "0")
        + ".json"
    )
    path = target / name
    body = json.dumps(pending_payload(row), ensure_ascii=False, indent=2) + "\n"
    try:
        created = publish_exclusive(path, body)
    except OSError as exc:
        if logger is not None:
            logger("pending notification write failed for " + str(path) + ": " + str(exc))
        return None
    if not created:
        return None
    return str(path)


def _emit_pending(row, directory, replayed, logger):
    path = write_pending_notification(row, directory, logger=None)
    record = {
        "ts": _iso_now(),
        "emitted": path,
        "duplicate": path is None,
        "replay": bool(replayed),
        "pendingKind": row.get("pendingKind"),
        "sessionId": row.get("sessionId"),
        "key": row.get("key"),
        "approvalId": row.get("approvalId"),
        "questionId": row.get("questionId"),
        "pendingSince": row.get("pendingSince"),
        "observedAt": row.get("observedAt"),
        "runId": row.get("runId"),
    }
    print(json.dumps(record, ensure_ascii=False), flush=True)
    return path


def cmd_pending(args):
    """One call: everything currently blocking on a human, across sessions.

    The same read advances the `pending` coordination stream: the item is
    recorded once per (sessionId, pendingKey), so a second `pending` call that
    still sees the same blocked item reports `already_processed` rather than
    looking like a new block. Answering is what resolves it (see
    `observe_outcome` in `approve` / `answer`).
    """
    gw = Gateway()
    rows = collect_pending(gw)
    if getattr(args, "session", None):
        rows = [row for row in rows if row.get("sessionId") == args.session]
    observed = {}
    if getattr(args, "record", True) and rows:
        observed = _observe_quietly(observe_pending, rows,
                                    path=getattr(args, "coordination", None))
    if getattr(args, "json", False):
        for row in rows:
            row["ledger"] = _ledger_status(
                observed, str(row.get("sessionId")) + ":" + str(row.get("key")))
        print(json.dumps({"count": len(rows), "pending": rows}, ensure_ascii=False, indent=2))
        return
    if not rows:
        print("no pending user-blocking items")
        return
    for row in rows:
        print(str(row.get("pendingKind")) + " " + str(row.get("approvalId") or row.get("questionId")))
        print("  session  " + str(row.get("sessionId")))
        if row.get("runId"):
            print("  run      " + str(row.get("runId")))
        if row.get("taskId"):
            print("  task     " + str(row.get("taskId"))
                  + "  (follow-ups " + str(row.get("continuationCount") or 0) + ")")
        print("  expect   " + str(row.get("key")))
        print("  cwd      " + str(row.get("cwd")))
        if row.get("pendingKind") == PENDING_KIND_APPROVAL:
            print("  tool     " + str(row.get("toolName")))
            print("  call     " + str(row.get("callId")))
            print("  summary  " + str(row.get("summary")))
            if row.get("rule"):
                print("  rule     " + str(row.get("rule")))
            if row.get("reason"):
                print("  reason   " + str(row.get("reason"))[:300])
        else:
            print("  title    " + str(row.get("questionTitle")))
            if row.get("question") and row.get("question") != row.get("questionTitle"):
                print("  text     " + str(row.get("question")))
            labels = row.get("options") or []
            if labels:
                print("  options  " + "  ".join(str(i + 1) + ") " + str(label) for i, label in enumerate(labels)))
        if row.get("pendingSince"):
            print("  since    " + str(row.get("pendingSince")))


def watch_pending(directory, reconnect_seconds=2.0, max_rounds=None):
    """Hold one owner `$events` stream and emit a notification per new pending.

    A pending frame exists only while the item is unanswered, and every owner
    stream receives it the moment the forwarder parks it — so the file appears
    as soon as the block starts, not when a poll happens to look.
    """
    gw = Gateway()
    seen = []
    rounds = 0
    while True:
        rounds += 1
        stream = None
        try:
            stream = EventStream(_cookie_header(gw))
            stream_id = str(uuid.uuid4())
            stream.send_text(
                json.dumps(
                    {
                        "type": "open",
                        "streamId": stream_id,
                        "endpoint": EVENTS_ENDPOINT,
                        "payload": {"args": {}},
                    }
                )
            )
            client_id = None
            replay_open = False
            while True:
                text = stream.pump(0.5)
                if text is None:
                    if client_id is not None:
                        replay_open = False
                    continue
                try:
                    message = json.loads(text)
                except ValueError:
                    continue
                if message.get("type") != "item":
                    continue
                value = message.get("value") or {}
                kind = value.get("type")
                if kind == "ready":
                    client_id = value.get("clientId")
                    replay_open = True
                    continue
                if kind == "cancel":
                    print(
                        json.dumps(
                            {"ts": _iso_now(), "resolved": value.get("eventId")},
                            ensure_ascii=False,
                        ),
                        flush=True,
                    )
                    continue
                if kind != "waterfall":
                    continue
                event = value.get("event")
                pending_kind = PENDING_EVENTS.get(event)
                if pending_kind is None:
                    continue
                event_id = value.get("eventId")
                if event_id in seen:
                    continue
                seen.append(event_id)
                if len(seen) > PENDING_SEEN_CAP:
                    del seen[: len(seen) - PENDING_SEEN_CAP]
                observed_at = datetime.now(timezone.utc)
                rows = pending_rows(
                    [value],
                    captures=load_capture_records(),
                    meta=session_meta(gw),
                    registry=read_registry(),
                    observed_at=observed_at,
                )
                for row in rows:
                    row["replay"] = replay_open
                    _emit_pending(row, directory, replay_open, None)
        except (RuntimeError, OSError, ValueError) as exc:
            print(
                json.dumps(
                    {"ts": _iso_now(), "error": type(exc).__name__ + ": " + str(exc)},
                    ensure_ascii=False,
                ),
                flush=True,
            )
        finally:
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
        if max_rounds is not None and rounds >= max_rounds:
            return
        time.sleep(reconnect_seconds)


def cmd_pending_watch(args):
    """`gw.py pending-watch`: the push side of pending surfacing."""
    directory = Path(args.notifications_dir) if args.notifications_dir else NOTIFICATIONS_DIR
    print(
        json.dumps(
            {"ts": _iso_now(), "watching": str(directory), "events": sorted(PENDING_EVENTS)},
            ensure_ascii=False,
        ),
        flush=True,
    )
    watch_pending(directory, reconnect_seconds=args.reconnect_seconds, max_rounds=args.max_rounds)


# ---------------------------------------------------------------------------
# `gw.py wait` (Agentlink Step 5, spec item 9) — ONE turn, ONE answer.
#
# WHY: the launch path waits for its own turn, but a caller that did NOT launch
# the turn (an operator, a Muse-side process, a second session) had no way to
# say "block until THIS session stops" except `while true: state; sleep`. Every
# such loop is a poll: it spends a round trip per interval, it wakes on
# fine-grained transitions the caller cannot act on, and it has no shared
# vocabulary for why it returned.
#
# WHY IT IS NOT A POLL (the gate in the task file, decided by Jin). Everything
# here is already push-driven, so nothing new spins:
#
#   * `session/wait` (terminal mode) is a SERVER-SIDE blocking wait. While the
#     turn runs it parks on `agent.whenIdle()` and on the Host's own coalesced
#     state observation; it resolves only on `idle` / `input-required` /
#     `timeout`. Re-arming it after a `timeout` is one round trip per bounded
#     window — a caller-visible deadline, not an interval poll. The window is
#     capped at 30 s, which is the Host's own default.
#   * `session/observeState` (change mode) is a Host-push stream: when called
#     without a refresh argument its observation is event-only (no timer), so a
#     replacement state arrives when the Host emits one.
#   * `$events` is the forwarded-event mux the bridge already holds for
#     `pending-watch`; an approval or question is delivered the moment the
#     forwarder parks it. It is read ONCE, and only after the Host has already
#     reported a pending, so the ordinary running case never pays for it.
#
# There is no sleep loop, no timer thread, no resident process and no per-event
# file write here: the only waits are the blocked RPCs themselves.
#
# WHAT DOES *NOT* WAKE IT: a tool call starting or ending, a token streaming in,
# a queued steering message moving, a subagent appearing. The Host's own
# `computeWaitAction` treats all of those as "continue", and this command adds
# no observation of its own to them.
# ---------------------------------------------------------------------------

WAIT_VERSION = 1
WAIT_UNTIL_TERMINAL = "terminal"
WAIT_UNTIL_CHANGE = "change"
WAIT_MODES = (WAIT_UNTIL_TERMINAL, WAIT_UNTIL_CHANGE)

# Why a `wait` returned. These are the ONLY wake reasons, so a caller can
# switch on one field without reading prose. `awaiting_*` are NOT terminals:
# the turn is still parked, waiting for a human.
WAKE_TERMINAL = "terminal"                  # the turn ended (see `terminal`)
WAKE_AWAITING_APPROVAL = "awaiting_approval"
WAKE_AWAITING_QUESTION = "awaiting_question"
WAKE_AWAITING_INPUT = "awaiting_input"
WAKE_CHANGED = "changed"                    # change mode: one coarse transition
WAKE_SETTLED = "settled"                    # change mode: already quiet, nothing to wait for
WAKE_TIMEOUT = "timeout"                    # the CALLER's own bound expired
WAKE_HOST_UNREACHABLE = "host_unreachable"  # transport: nothing is known
WAKE_SESSION_NOT_FOUND = "session_not_found"

WAKE_NEEDS_ATTENTION = (WAKE_AWAITING_APPROVAL, WAKE_AWAITING_QUESTION,
                        WAKE_AWAITING_INPUT)
WAKE_ACTIONS = (WAKE_TERMINAL, WAKE_CHANGED, WAKE_SETTLED) + \
    WAKE_NEEDS_ATTENTION + (WAKE_TIMEOUT, WAKE_HOST_UNREACHABLE,
                            WAKE_SESSION_NOT_FOUND)

WAIT_WINDOW_MS = 30000        # one blocking host window (the Host's own default)
WAIT_MAX_WINDOWS = 200        # hard bound: no loop can run away
WAIT_CONFIRM_MS = 2000        # after idle, one short window to catch a queued turn
WAIT_FAST_RETURN_CAP = 3      # early host returns in a row before we stop
WAIT_POINTER_TEXT_MAX = 200   # a pointer, never a body
WAIT_COMPACT_MESSAGES = 3     # newest assistant messages carried back


def _wait_pending_kind(pending):
    """The one wake reason a pending set implies (approval outranks question)."""
    pending = list(pending or [])
    if "approval" in pending:
        return WAKE_AWAITING_APPROVAL
    if "question" in pending:
        return WAKE_AWAITING_QUESTION
    if "other" in pending:
        return WAKE_AWAITING_INPUT
    return None


def _wait_pointer(value):
    """One pointer for compact output: single line, bounded, never a body."""
    if value is None:
        return None
    text = " ".join(str(value).split())
    if not text:
        return None
    return text if len(text) <= WAIT_POINTER_TEXT_MAX else text[:WAIT_POINTER_TEXT_MAX] + "…"


def _queue_depths(queue_items):
    """Queue depth per placement, plus the total — never one lumped number.

    Accepts either the wire queue (a list of `{placement: ...}` items) or an
    already counted view, so re-rendering a result never has to know which it
    holds.
    """
    counts = {placement: 0 for placement in QUEUE_PLACEMENTS}
    if isinstance(queue_items, dict):
        for placement in QUEUE_PLACEMENTS:
            try:
                counts[placement] = int(queue_items.get(placement) or 0)
            except (TypeError, ValueError):
                counts[placement] = 0
    else:
        for item in queue_items or []:
            placement = (item or {}).get("placement") if isinstance(item, dict) else None
            placement = placement or "queued"
            counts[placement] = counts.get(placement, 0) + 1
    counts["total"] = sum(counts[placement] for placement in QUEUE_PLACEMENTS)
    return counts


def _wait_state_view(state):
    """The state fields a caller acts on: no queue contents, no message bodies."""
    state = state or {}
    depths = _queue_depths(state.get("queue") or [])
    return {
        "cursor": state.get("cursor"),
        "active": state.get("active"),
        "running": state.get("running"),
        "queue": depths,
        "pendingInput": list(state.get("pendingInput") or []),
    }


def _wait_manifest(state):
    """The COARSE transition signature compared by `--until change`.

    Deliberately limited to what a caller can act on: is a turn running, is a
    human being asked (and how), how deep is each queue placement. A tool call,
    a streamed token or a subagent appearing cannot appear here, so change mode
    reports transitions and never noise.
    """
    state = state or {}
    depths = _queue_depths(state.get("queue") or [])
    pending = {str(item) for item in (state.get("pendingInput") or [])}
    return (
        bool(state.get("running")),
        tuple(sorted(pending)),
        tuple((placement, depths.get(placement, 0)) for placement in QUEUE_PLACEMENTS),
    )


def _manifest_wire(manifest):
    """JSON-friendly view of one coarse signature."""
    running, pending, queue = manifest
    return {"running": running,
            "pendingInput": list(pending),
            "queue": {placement: depth for placement, depth in queue}}


def _wait_settled(manifest):
    """True when nothing is running and nobody is being asked: no next change."""
    running, pending, queue = manifest
    return (not running) and (not pending) and all(depth == 0 for _p, depth in queue)


def _wait_turn_end(gw, session_id):
    """The LAST `turn/end` for a session, from ONE bounded tail read.

    Only called at a terminal wake, so it is not on any hot path: this is the
    same single read `status` performs for the same question.
    """
    try:
        tail = gw.call("session/events",
                       {"request": {"address": {"kind": "session",
                                                "sessionId": session_id},
                                    "maxMessages": 1}})
    except Exception:
        return None, False
    records = (tail or {}).get("records") or []
    return _turn_end_of(records), bool(records)


def _wait_pointers(session_id, turn_end, output_text=None):
    """reportPath / closingLine / terminal for a finished turn, local reads only.

    The same joins `completions` performs, narrowed to ONE session and run once
    per wait: the newest non-pending notification for it, else the run file the
    registry names. No host call and no directory-wide scan beyond that match.

    `output_text` is the assistant's last line as the WAIT itself received it.
    A launcher writes its run file moments after the turn ends, so a wait that
    wakes first would otherwise call a finished turn `terminal_missing_final`;
    the wait's own records are the same evidence `completions` would read once
    the file lands, so they are used as the final fallback.
    """
    pointers = {"reportPath": None, "closingLine": None, "terminal": None,
                "runId": None}
    note = None
    try:
        for path in sorted(NOTIFICATIONS_DIR.glob(session_id + "-*.json")):
            record = read_run_records(path)
            if isinstance(record, dict) and record.get("kind") != "pending":
                note = record
    except OSError:
        note = None
    if isinstance(note, dict):
        pointers["reportPath"] = _wait_pointer(note.get("reportPath"))
        pointers["closingLine"] = _wait_pointer(note.get("closingLine"))
        pointers["runId"] = note.get("runId")
    registry = read_registry()
    entry = (registry.get("sessions") or {}).get(session_id) or {}
    run_id = pointers["runId"] or entry.get("runId")
    run = read_run_records(RUNS_DIR / (run_id + ".json")) if isinstance(run_id, str) and run_id else None
    if isinstance(run, dict):
        final = run.get("final") if isinstance(run.get("final"), dict) else {}
        pointers["reportPath"] = pointers["reportPath"] or _wait_pointer(final.get("reportPath"))
        pointers["closingLine"] = pointers["closingLine"] or _wait_pointer(final.get("closingLine"))
        pointers["terminal"] = run.get("final_terminal") or None
    if pointers["closingLine"] is None and isinstance(output_text, str) and output_text.strip():
        pointers["closingLine"] = _wait_pointer(output_text)
    if pointers["terminal"] is None:
        pointers["terminal"] = terminal_of(end_kind=(turn_end or {}).get("kind"),
                                           run_status=run.get("status") if isinstance(run, dict) else None,
                                           final_text=pointers["closingLine"])
    return pointers


def _wait_attention(gw, session_id):
    """The items blocking on a human right now, pointer-shaped.

    ONE event-mux read, taken only after the Host already reported a pending.
    Each row carries the ids an `approve`/`answer` needs and the `expect` token
    that makes a write against this exact view accepted — never the prompt body.
    """
    try:
        stream, stream_id, _client_id, frames = open_event_stream(gw)
    except Exception:
        return []
    try:
        pending = list(frames)
    finally:
        stream.close(stream_id)
    rows = []
    for frame in pending:
        if str(frame.get("agentId")) != str(session_id):
            continue
        kind = frame_kind(frame)
        if kind == "approval/request":
            described = describe_approval(frame, load_capture_records())
            rows.append({
                "pendingKind": PENDING_KIND_APPROVAL,
                "id": described.get("approvalId"),
                "toolName": described.get("toolName"),
                "summary": _wait_pointer(described.get("summary")),
                "expect": item_signature(PENDING_KIND_APPROVAL, session_id,
                                         described.get("approvalId")),
                "answerWith": "gw.py approve " + str(session_id) + " <id> allowed-once|denied",
            })
        elif kind == "user-questions/request":
            request = frame.get("request") or {}
            items = _question_items(request)
            primary = items[0] if items else {}
            rows.append({
                "pendingKind": PENDING_KIND_QUESTION,
                "id": _question_key(frame),
                "title": _wait_pointer(primary.get("header") or primary.get("question")),
                "options": [str(option.get("label")) for option in (primary.get("options") or [])][:10],
                "expect": item_signature(PENDING_KIND_QUESTION, session_id,
                                         _question_key(frame)),
                "answerWith": "gw.py answer " + str(session_id) + " <id> <option>",
            })
    return rows


def _state_of_frame(value):
    """Pull a SessionState out of one observeState item.

    The Host pushes the state itself (`{cursor, active, running, queue,
    pendingInput}`); a wrapped `{state: {...}}` shape is accepted too so the
    reader does not depend on which of the two the transport happens to use.
    """
    if not isinstance(value, dict):
        return None
    inner = value.get("state")
    if isinstance(inner, dict):
        return inner
    if "running" in value or "cursor" in value:
        return value
    return None


def open_state_stream(gw, session_id, drain_seconds=5.0):
    """Open the Host-push `session/observeState` stream for one session.

    Returns (stream, stream_id, first_state). The caller MUST close the stream.
    The payload is wrapped exactly as the mux requires (`{"args": {...}}`), and
    no refresh argument is sent, so the observation is event-only: the Host
    pushes a complete state replacement whenever it changes, and nothing here
    re-reads on a timer.
    """
    stream = EventStream(_cookie_header(gw))
    stream_id = str(uuid.uuid4())
    stream.send_text(json.dumps({
        "type": "open",
        "streamId": stream_id,
        "endpoint": "session/observeState",
        # The descriptor for session/observeState takes `{request: {sessionId}}`,
        # exactly like the other session methods; a bare sessionId is refused
        # with gateway/arguments-invalid.
        "payload": {"args": {"request": {"sessionId": session_id}}},
    }))
    deadline = time.time() + drain_seconds
    while time.time() < deadline:
        try:
            text = stream.pump(0.25)
        except RuntimeError:
            break
        if text is None:
            continue
        try:
            message = json.loads(text)
        except ValueError:
            continue
        if message.get("type") == "error":
            stream.close(stream_id)
            raise RuntimeError("state stream refused: "
                               + json.dumps(message.get("error"))[:300])
        if message.get("type") != "item":
            continue
        state = _state_of_frame(message.get("value"))
        if state is not None:
            return stream, stream_id, state
    stream.close(stream_id)
    raise RuntimeError("state stream produced no initial state")


def drain_states(stream, deadline, clock=None):
    """Yield pushed state snapshots until `deadline` (monotonic) or stream end."""
    now = clock or time.monotonic
    while now() < deadline:
        try:
            text = stream.pump(0.25)
        except RuntimeError:
            return
        if text is None:
            continue
        try:
            message = json.loads(text)
        except ValueError:
            continue
        if message.get("type") == "error":
            raise RuntimeError("state stream error: "
                               + json.dumps(message.get("error"))[:300])
        if message.get("type") != "item":
            continue
        state = _state_of_frame(message.get("value"))
        if state is not None:
            yield state


def wait_for_session(gw, session_id, until=WAIT_UNTIL_TERMINAL, timeout_seconds=600,
                     window_ms=WAIT_WINDOW_MS, state_stream_factory=None, clock=None):
    """Block until `session_id` stops (terminal) or takes a coarse step (change).

    Terminal mode arms ONE blocking `session/wait` at a time; it re-arms only
    after the Host's own window closes while the turn is still running, so the
    loop is bounded by the caller's deadline and by `WAIT_MAX_WINDOWS`. Change
    mode reads the Host-push state stream and never arms a wait at all.

    `state_stream_factory` is the test seam for change mode; it returns an
    iterable of state snapshots. The real default opens `session/observeState`.
    `clock` is the test seam for elapsed time (default `time.monotonic`), so a
    test can model a host that really blocks instead of sleeping for real.
    """
    now = clock or time.monotonic
    if until not in WAIT_MODES:
        raise Refused(CODE_BAD_RESPONSE,
                      "unknown --until " + str(until) + "; use one of "
                      + ", ".join(WAIT_MODES) + ". Nothing was waited on.")
    started = now()
    deadline = started + max(0.0, float(timeout_seconds))
    result = {
        "version": WAIT_VERSION,
        "sessionId": session_id,
        "until": until,
        "wakeReason": None,
        "waitedMs": 0,
        "windows": 0,
        "state": None,
        "terminal": None,
        "turnEnd": None,
        "taskId": None,
        "reportPath": None,
        "closingLine": None,
        "pending": [],
        "changed": None,
        "messages": {"count": 0},
        "error": None,
    }

    def finish(reason, state=None, error=None):
        result["wakeReason"] = reason
        result["waitedMs"] = int((now() - started) * 1000)
        if state is not None:
            result["state"] = _wait_state_view(state)
        if error is not None:
            result["error"] = error
        return result

    def note_pending(state):
        """Common needs-attention wake: resolve lineage and pointer rows."""
        result["taskId"] = lineage_of(read_registry(), session_id)["taskId"]
        result["pending"] = _wait_attention(gw, session_id)
        return _wait_pending_kind((state or {}).get("pendingInput")) or WAKE_AWAITING_INPUT

    def terminal_wake(state, waited=None):
        """Fill the terminal pointers from ONE tail read and the local stores."""
        turn_end, has_records = _wait_turn_end(gw, session_id)
        result["turnEnd"] = turn_end
        output = (waited or {}).get("output") or {}
        records = output.get("records") or []
        texts = extract_texts(records)
        pointers = _wait_pointers(session_id, turn_end,
                                  texts[-1] if texts else None)
        result["terminal"] = pointers["terminal"]
        if result["terminal"] == TERMINAL_MISSING_FINAL and not has_records and not turn_end:
            result["terminal"] = None
        result["reportPath"] = pointers["reportPath"]
        result["closingLine"] = pointers["closingLine"]
        result["taskId"] = lineage_of(read_registry(), session_id)["taskId"]
        if texts:
            result["messages"] = {
                "count": len(texts),
                "lines": [_wait_pointer(text) for text in reversed(texts)],
                "truncated": bool(output.get("truncated")),
            }
        return finish(WAKE_TERMINAL, state)

    if until == WAIT_UNTIL_CHANGE:
        factory = state_stream_factory or (lambda: open_state_stream(gw, session_id))
        stream = None
        stream_id = None
        try:
            opened = factory()
            first = None
            if isinstance(opened, tuple) and len(opened) == 3:
                stream, stream_id, first = opened
                snapshots = drain_states(stream, deadline, now)
            elif opened is not None and hasattr(opened, "pump"):
                stream = opened
                snapshots = drain_states(stream, deadline, now)
            else:
                # Test seam: a plain iterable of state snapshots, no socket.
                snapshots = iter(opened or [])
            if first is not None:
                manifest = _wait_manifest(first)
                result["state"] = _wait_state_view(first)
                if _wait_settled(manifest):
                    return finish(WAKE_SETTLED, first)
            baseline = None
            for state in snapshots:
                manifest = _wait_manifest(state)
                if baseline is None:
                    baseline = manifest
                    result["state"] = _wait_state_view(state)
                    if _wait_settled(manifest):
                        return finish(WAKE_SETTLED, state)
                    continue
                if manifest == baseline:
                    continue
                pending = _wait_pending_kind(state.get("pendingInput"))
                if pending is not None:
                    result["changed"] = {"from": _manifest_wire(baseline),
                                         "to": _manifest_wire(manifest)}
                    return finish(note_pending(state), state)
                result["changed"] = {"from": _manifest_wire(baseline),
                                     "to": _manifest_wire(manifest)}
                # Change mode reports the STEP, never a verdict: it returns the
                # moment the coarse signature moves, which is usually before the
                # launching run has written its `final` pointers. Resolving a
                # terminal here would report `terminal_missing_final` for a turn
                # that simply finished one instant ago. Ask `--until terminal`
                # (or `completions`) for the outcome instead.
                return finish(WAKE_CHANGED, state)
            return finish(WAKE_TIMEOUT, result.get("state"))
        except (RuntimeError, OSError, ValueError) as exc:
            return finish(WAKE_HOST_UNREACHABLE, result.get("state"),
                          type(exc).__name__ + ": " + str(exc)[:300])
        finally:
            if stream is not None:
                try:
                    stream.close(stream_id)
                except Exception:
                    pass

    # --until terminal: ONE blocking host wait at a time, re-armed only while
    # the turn is still running and the caller's deadline has room left.
    #
    # ANTI-SPIN: a `session/wait` that closes BEFORE its own window elapsed did
    # not wait, so re-arming it would turn this command into exactly the poll it
    # exists to avoid. Three such returns in a row stop the wait and say so,
    # instead of hammering the host.
    fast_returns = 0
    while result["windows"] < WAIT_MAX_WINDOWS:
        remaining = deadline - now()
        if remaining <= 0:
            return finish(WAKE_TIMEOUT, result.get("state"))
        window = int(min(window_ms, max(1, remaining * 1000)))
        result["windows"] += 1
        armed_at = now()
        try:
            waited = gw.call("session/wait",
                             {"request": {"sessionId": session_id,
                                          "timeoutMs": window,
                                          "maxMessages": WAIT_COMPACT_MESSAGES}})
        except HostUnreachable as exc:
            return finish(WAKE_HOST_UNREACHABLE, result.get("state"),
                          type(exc).__name__ + ": " + str(exc))
        except RemoteError as exc:
            code = getattr(exc, "code", None)
            if code == "session/not-found":
                return finish(WAKE_SESSION_NOT_FOUND, result.get("state"),
                              str(exc)[:300])
            if code in ("session/wait-timeout", "gateway/cancelled",
                        "session/observation-ended"):
                # The Host's own window closed with no stopping state: re-arm
                # unless the caller's deadline is spent (checked above).
                continue
            return finish(WAKE_HOST_UNREACHABLE, result.get("state"),
                          type(exc).__name__ + ": " + str(exc)[:300])
        except (urllib.error.URLError, ConnectionError, socket.timeout,
                TimeoutError, OSError) as exc:
            return finish(WAKE_HOST_UNREACHABLE, result.get("state"),
                          type(exc).__name__ + ": " + str(exc)[:300])

        state = (waited or {}).get("state") or {}
        reason = (waited or {}).get("reason") or "timeout"
        result["state"] = _wait_state_view(state)
        pending = _wait_pending_kind(state.get("pendingInput"))
        if pending is not None:
            return finish(note_pending(state), state)
        if reason == "timeout":
            # Still running (or the Host had nothing new): re-arm — unless the
            # host closed the window early, which would make this a spin.
            if (now() - armed_at) * 1000.0 < window * 0.5:
                fast_returns += 1
                if fast_returns >= WAIT_FAST_RETURN_CAP:
                    result["error"] = ("host returned before its wait window "
                                       "elapsed " + str(fast_returns)
                                       + " times; stopped instead of re-arming")
                    return finish(WAKE_TIMEOUT, state)
            else:
                fast_returns = 0
            continue
        # idle (or a stopping state with nothing pending): the turn ended. One
        # short window distinguishes "really finished" from "a queued prompt is
        # about to start", so a queued turn is never reported as the end.
        try:
            confirm = gw.call("session/wait",
                              {"request": {"sessionId": session_id,
                                           "timeoutMs": WAIT_CONFIRM_MS}})
        except (HostUnreachable, RemoteError, urllib.error.URLError,
                ConnectionError, OSError) as exc:
            confirm = None
            result["error"] = type(exc).__name__ + ": " + str(exc)[:200]
        confirm_state = (confirm or {}).get("state") or {"running": False}
        confirm_pending = _wait_pending_kind(confirm_state.get("pendingInput"))
        if confirm_pending is not None:
            return finish(note_pending(confirm_state), confirm_state)
        if confirm_state.get("running"):
            result["state"] = _wait_state_view(confirm_state)
            continue
        return terminal_wake(confirm_state, waited)
    return finish(WAKE_TIMEOUT, result.get("state"))


def _wait_compact(result):
    """The compact wire document: ids, pointers, counts — never a body.

    Every pointer is re-clipped here, not trusted from upstream: a compact
    document is the shape that cannot flood, and that must hold even if some
    field was long before it reached this printer.
    """
    compact = {key: result.get(key) for key in
               ("version", "sessionId", "until", "wakeReason", "waitedMs",
                "windows", "terminal", "taskId", "error")}
    for key in ("reportPath", "closingLine"):
        compact[key] = _wait_pointer(result.get(key))
    for key in ("turnEnd", "changed"):
        if result.get(key):
            compact[key] = result[key]
    state = result.get("state") or {}
    compact["state"] = {"running": state.get("running"),
                        "active": state.get("active"),
                        "pendingInput": state.get("pendingInput") or [],
                        "queue": state.get("queue") or {}}
    compact["pending"] = [
        {key: row.get(key) for key in
         ("pendingKind", "id", "toolName", "title", "options", "expect", "answerWith")
         if row.get(key) not in (None, [], "")}
        for row in result.get("pending") or []
    ]
    messages = result.get("messages") or {}
    compact["messages"] = {"count": messages.get("count", 0)}
    return compact


def _wait_text(result, with_lines=True):
    """Human output: the wake reason, then only what the caller can act on.

    `with_lines=False` is the default command output: the message COUNT is
    reported and the bodies are not, which is the whole point of the compact
    shape. `--full` turns the lines on.
    """
    lines = []
    lines.append("wake         " + str(result.get("wakeReason"))
                 + "  (" + str(result.get("waitedMs")) + " ms, "
                 + str(result.get("windows")) + " host window(s))")
    lines.append("session      " + str(result.get("sessionId")))
    state = result.get("state") or {}
    if state:
        queue = state.get("queue") or {}
        lines.append("state        running=" + str(state.get("running"))
                     + "  active=" + str(state.get("active"))
                     + "  pending=" + (",".join(state.get("pendingInput") or []) or "-")
                     + "  queue=" + str(queue.get("total", 0)))
    if result.get("taskId"):
        lines.append("task         " + str(result.get("taskId")))
    if result.get("terminal"):
        lines.append("terminal     " + str(result.get("terminal")))
    turn_end = result.get("turnEnd") or {}
    if turn_end.get("kind"):
        lines.append("turn         " + str(turn_end.get("kind"))
                     + "  turn=" + str(turn_end.get("turn")))
    if result.get("reportPath"):
        lines.append("report       " + str(result.get("reportPath")))
    if result.get("closingLine"):
        lines.append("closing      " + str(result.get("closingLine")))
    for row in result.get("pending") or []:
        lines.append("pending      " + str(row.get("pendingKind"))
                     + "  id " + str(row.get("id")))
        if row.get("toolName"):
            lines.append("  tool       " + str(row.get("toolName")))
        if row.get("title"):
            lines.append("  title      " + str(row.get("title")))
        if row.get("summary"):
            lines.append("  summary    " + str(row.get("summary")))
        if row.get("options"):
            lines.append("  options    " + "  ".join(str(item) for item in row["options"]))
        if row.get("expect"):
            lines.append("  expect     " + str(row.get("expect")))
        if row.get("answerWith"):
            lines.append("  answer     " + str(row.get("answerWith")))
    changed = result.get("changed")
    if changed:
        lines.append("changed      " + json.dumps(changed, ensure_ascii=False))
    messages = result.get("messages") or {}
    if messages.get("count"):
        if with_lines:
            lines.append("messages     " + str(messages.get("count"))
                         + " new assistant message(s), newest first, one line each")
            for line in messages.get("lines") or []:
                lines.append("  " + str(line))
        else:
            lines.append("messages     " + str(messages.get("count"))
                         + " new assistant message(s); use --full for one line each")
    if result.get("error"):
        lines.append("error        " + str(result.get("error")))
    return "\n".join(lines)


def cmd_wait(args):
    """`gw.py wait`: block until one session stops or needs a human."""
    result = wait_for_session(Gateway(), args.session, until=args.until,
                              timeout_seconds=args.timeout,
                              window_ms=args.window_ms)
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if getattr(args, "compact", False):
        print(json.dumps(_wait_compact(result), ensure_ascii=False))
        return 0
    if getattr(args, "full", False):
        print(_wait_text(result))
        return 0
    print(_wait_compact_text(result))
    return 0


def _wait_compact_text(result):
    """Default output: one line per fact, pointers only, no message bodies.

    This is the default precisely because it is the shape that cannot flood: a
    caller that wants the newest assistant lines asks for `--full` explicitly.
    """
    return _wait_text(result, with_lines=False)


# ---------------------------------------------------------------------------
# Workspace claims (Agentlink Step 1, 2026-12-07).

#
# WHY: `gw.py run` used to launch into any cwd at any time. Two launches into
# the same workspace (or into one that CONTAINS it) then edited the same tree
# concurrently with no record that it was busy — the failure was silent and
# only visible in the conflicting diffs. A claim makes the second launch fail
# LOUDLY, before any session is created, and names the run that owns the cwd.
#
# SHAPE: a directory of one small JSON file per claim (default
# $DSH_BRIDGE_HOME/claims, DSH_CLAIMS_DIR). The filename is a digest of the
# normalized cwd, so the same cwd always maps to the same file and the two
# cases that must never both win are handled by one atomic os.link():
#
#   * same cwd        -> the target name already exists, os.link fails EEXIST
#   * ancestor/desc.  -> an flock on claims/.lock serializes scan+link, so two
#                        launches into /a and /a/b cannot both find it empty
#
# The claim is COORDINATION METADATA ONLY: normalized cwd, run/session ids,
# timestamps, pid, a one-line task summary. No prompt bodies, no tool
# arguments, no environment, no secrets. One bounded record per claim.
#
# LIFETIME: a claim survives turn end and is released ONLY by the explicit
# `gw.py claim-release --cwd <path>`. Nothing expires or auto-cleans it — a
# stale claim is a fact for `gw.py doctor` to report, not for gw.py to guess
# away. `gw.py doctor` reads; it never writes, creates or releases.
# ---------------------------------------------------------------------------

CLAIMS_DIR = Path(CONFIG.claims_dir)
CLAIM_VERSION = 1
CLAIM_MAX_FILES = 2000      # acquisition refuses to scan past this
CLAIM_SCAN_CAP = 5000       # doctor's bounded directory walk
CLAIM_STALE_HOURS = 24.0    # doctor's "stale-looking" age threshold


def normalize_cwd(value):
    """Absolute, symlink-resolved cwd — the identity a claim is keyed by.

    Two spellings of one directory (`./x`, `x/`, a symlink to it) must collide,
    so every claim comparison happens on this value, never on the raw text.
    """
    return str(Path(os.path.abspath(str(value))).resolve())


def _claim_file(cwd):
    digest = hashlib.sha1(cwd.encode("utf-8")).hexdigest()[:16]
    return CLAIMS_DIR / (digest + ".json")


def _paths_overlap(left, right):
    """True when one path is the other or contains it (component-wise)."""
    try:
        common = os.path.commonpath([left, right])
    except ValueError:  # different drives on a platform that has them
        return False
    return common == left or common == right


@contextlib.contextmanager
def _claims_lock(directory):
    """Exclusive flock around scan+claim so ancestor/descendant races lose.

    Same-cwd races are already decided by os.link/EEXIST; this closes the
    remaining window where /a and /a/b both scan an empty registry.
    """
    fd = os.open(str(directory / ".lock"), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def read_claim(path):
    """`(record, error)` for one claim file. Never raises."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, type(exc).__name__ + ": " + str(exc)
    if not isinstance(data, dict) or not isinstance(data.get("cwd"), str):
        return None, "malformed claim record (no cwd)"
    return data, None


def describe_claim(record):
    """One human-readable block for a claim (cwd, ids, age, task)."""
    lines = ["  cwd        " + str(record.get("cwd"))]
    if record.get("runId"):
        lines.append("  run        " + str(record.get("runId")))
    if record.get("sessionId"):
        lines.append("  session    " + str(record.get("sessionId")))
    acquired = record.get("acquiredAt")
    if acquired:
        lines.append("  acquired   " + str(acquired) + "  (" + _age_text(acquired) + " ago)")
    if record.get("pid"):
        lines.append("  pid        " + str(record.get("pid")))
    if record.get("taskSummary"):
        lines.append("  task       " + str(record.get("taskSummary")))
    if record.get("state"):
        lines.append("  state      " + str(record.get("state")))
    return "\n".join(lines)


def _age_text(stamp):
    """`3h12m` / `41s` for an ISO-8601 claim timestamp; `?` when unparsable."""
    millis = _iso_to_ms(stamp)
    if millis is None:
        return "?"
    return _duration_text(max(0, int(time.time() * 1000) - millis))


def _duration_text(millis):
    seconds = int(millis // 1000)
    if seconds < 60:
        return str(seconds) + "s"
    minutes = seconds // 60
    if minutes < 60:
        return str(minutes) + "m"
    hours = minutes // 60
    if hours < 24:
        return str(hours) + "h" + str(minutes % 60).zfill(2) + "m"
    return str(hours // 24) + "d" + str(hours % 24).zfill(2) + "h"


def claim_conflicts(cwd, entries=None):
    """`(conflicts, corrupt)` — claims that block `cwd`, and unreadable files.

    Conflict means same directory or an ancestor/descendant relationship. A
    corrupt claim file is returned separately: acquisition fails closed on it
    rather than guessing that its cwd is unrelated. `entries` lets the caller
    pass the directory listing it already took, so one acquisition scans once.
    """
    conflicts, corrupt = [], []
    if entries is None:
        entries = sorted(CLAIMS_DIR.glob("*.json"))
    for path in entries:
        record, error = read_claim(path)
        if record is None:
            corrupt.append((path, error))
            continue
        other = normalize_cwd(record["cwd"]) if record.get("cwd") else None
        if other and _paths_overlap(cwd, other):
            conflicts.append(record)
    return conflicts, corrupt


def acquire_claim(cwd, run_id=None, task_summary="", pid=None):
    """Atomically claim `cwd`. Returns `(path, None)` or `(None, conflict)`.

    `conflict` carries `kind` (`claimed`, `corrupt`, `over-cap`, `invalid-cwd`)
    plus the blocking records, so the caller can print the winner and exit
    non-zero without creating a session.
    """
    normalized = normalize_cwd(cwd)
    if not os.path.isdir(normalized):
        return None, {"kind": "invalid-cwd", "cwd": normalized, "claims": []}
    target = _claim_file(normalized)
    try:
        CLAIMS_DIR.mkdir(parents=True, exist_ok=True)
        with _claims_lock(CLAIMS_DIR):
            existing = sorted(CLAIMS_DIR.glob("*.json"))
            if len(existing) > CLAIM_MAX_FILES:
                return None, {
                    "kind": "over-cap",
                    "cwd": normalized,
                    "claims": [],
                    "count": len(existing),
                }
            conflicts, corrupt = claim_conflicts(normalized, entries=existing)
            if conflicts:
                return None, {"kind": "claimed", "cwd": normalized, "claims": conflicts}
            if corrupt:
                return None, {
                    "kind": "corrupt",
                    "cwd": normalized,
                    "claims": [],
                    "corrupt": [(str(path), error) for path, error in corrupt],
                }
            record = {
                "version": CLAIM_VERSION,
                "cwd": normalized,
                "runId": run_id,
                "sessionId": None,
                "taskSummary": (task_summary.strip().splitlines()[0][:200]
                                if task_summary and task_summary.strip() else ""),
                "acquiredAt": _iso_now(),
                "pid": pid if pid is not None else os.getpid(),
                "state": "pending-session",
            }
            _write_claim_file(normalized, record)
    except FileExistsError:
        record, _error = read_claim(target)
        if record is None:
            return None, {"kind": "corrupt", "cwd": normalized, "claims": [],
                          "corrupt": [(str(target), "unreadable after EEXIST")]}
        return None, {"kind": "claimed", "cwd": normalized, "claims": [record]}
    except OSError as exc:
        return None, {"kind": "io-error", "cwd": normalized, "claims": [],
                      "error": type(exc).__name__ + ": " + str(exc)}
    return target, None


def _write_claim_file(cwd, record):
    """Publish a complete claim record under its final name, atomically.

    Temp file + os.link: the claim appears with its full content or not at
    all, and an existing claim at that name makes the link fail EEXIST. On a
    filesystem without hard links, fall back to O_EXCL — still exclusive, with
    the record written in one syscall.
    """
    target = _claim_file(cwd)
    payload = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
    temp = target.with_name(target.name + ".tmp-" + str(os.getpid()) + "-" + str(time.time_ns()))
    try:
        temp.write_text(payload, encoding="utf-8")
        try:
            os.link(str(temp), str(target))
        except FileExistsError:
            raise
        except OSError:
            fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            try:
                os.write(fd, payload.encode("utf-8"))
            finally:
                os.close(fd)
    finally:
        try:
            temp.unlink()
        except OSError:
            pass


def update_claim(cwd, **fields):
    """Merge ids/state into an existing claim (temp file + os.replace)."""
    normalized = normalize_cwd(cwd)
    target = _claim_file(normalized)
    record, error = read_claim(target)
    if record is None:
        return False, error
    record.update(fields)
    record["cwd"] = normalized
    temp = target.with_name(target.name + ".tmp-" + str(os.getpid()) + "-" + str(time.time_ns()))
    temp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(str(temp), str(target))
    return True, None


def release_claim(cwd):
    """Delete the claim for `cwd`. Returns `(released_path, None)` or error."""
    normalized = normalize_cwd(cwd)
    target = _claim_file(normalized)
    if not target.exists():
        return None, "no claim for " + normalized
    try:
        target.unlink()
    except OSError as exc:
        return None, type(exc).__name__ + ": " + str(exc)
    return target, None


def blocked_claim_text(conflict):
    """The operator-facing message for a refused launch (no session created)."""
    kind = conflict.get("kind")
    lines = []
    if kind == "invalid-cwd":
        lines.append("REFUSED: cwd is not a directory: " + str(conflict.get("cwd")))
    elif kind == "claimed":
        lines.append("REFUSED: workspace already claimed: " + str(conflict.get("cwd")))
        lines.append("No session was created.")
        for record in conflict.get("claims") or []:
            lines.append("")
            lines.append("existing claim")
            lines.append(describe_claim(record))
        lines.append("")
        lines.append("Release it after the work is verified done:")
        for record in conflict.get("claims") or []:
            lines.append("  gw.py claim-release --cwd " + str(record.get("cwd")))
    elif kind == "corrupt":
        lines.append("REFUSED: unreadable claim file(s) in " + str(CLAIMS_DIR))
        lines.append("No session was created. Inspect them with `gw.py doctor`, then")
        lines.append("remove or repair the file(s) before launching.")
        for path, error in conflict.get("corrupt") or []:
            lines.append("  " + str(path) + "  " + str(error))
    elif kind == "over-cap":
        lines.append(
            "REFUSED: claims registry has "
            + str(conflict.get("count"))
            + " entries (cap "
            + str(CLAIM_MAX_FILES)
            + "); run `gw.py doctor` and release finished claims."
        )
    else:
        lines.append("REFUSED: cannot claim workspace: " + str(conflict.get("error")))
    return "\n".join(lines)


def cmd_claim(args):
    """`gw.py claim`: inspect one workspace's claim without changing anything."""
    normalized = normalize_cwd(args.cwd)
    target = _claim_file(normalized)
    if target.exists():
        record, error = read_claim(target)
    else:
        record, error = None, None
    if getattr(args, "json", False):
        print(json.dumps(
            {"cwd": normalized, "claimed": record is not None,
             "claim": record, "error": error},
            ensure_ascii=False, indent=2))
        return 0
    if record is None:
        if error:
            print("CORRUPT claim file for " + normalized + ": " + str(error))
            return 1
        print("not claimed: " + normalized)
        return 0
    print("claimed: " + normalized)
    print(describe_claim(record))
    return 0


def cmd_claim_release(args):
    """`gw.py claim-release`: the ONLY way a claim ends."""
    normalized = normalize_cwd(args.cwd)
    released, error = release_claim(normalized)
    if getattr(args, "json", False):
        print(json.dumps({"cwd": normalized, "released": bool(released),
                          "error": error}, ensure_ascii=False, indent=2))
    elif released is not None:
        print("released: " + normalized)
    else:
        print("ERROR: " + str(error))
    return 0 if released is not None else 1


def _bounded_dir_size(directory, cap=CLAIM_SCAN_CAP, suffix=None):
    """`(bytes, files, truncated)` for a directory, without recursion bombs.

    Flat scan only: these ledgers are flat by design, and a recursive walk is
    exactly the unbounded work doctor must never do. `suffix` restricts the
    count to the files that matter (claim JSON), not the lock or temp files.
    """
    total, count = 0, 0
    try:
        with os.scandir(str(directory)) as entries:
            for entry in entries:
                if suffix and not entry.name.endswith(suffix):
                    continue
                if count >= cap:
                    return total, count, True
                try:
                    if entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                        count += 1
                except OSError:
                    continue
    except OSError:
        return 0, 0, False
    return total, count, False


def _file_size(path):
    try:
        return Path(path).stat().st_size
    except OSError:
        return None


def cmd_doctor(args):
    """`gw.py doctor`: read-only snapshot of claims + ledger sizes.

    Creates nothing, deletes nothing, releases nothing, and never contacts the
    runtime. Every scan is bounded and says so when it was truncated.
    """
    stale_ms = int(float(getattr(args, "stale_hours", CLAIM_STALE_HOURS)) * 3600 * 1000)
    rows, corrupt, truncated = [], [], False
    total, entries = 0, 0
    try:
        paths = sorted(CLAIMS_DIR.glob("*.json"))
    except OSError:
        paths = []
    for path in paths:
        if entries >= CLAIM_SCAN_CAP:
            truncated = True
            break
        entries += 1
        record, error = read_claim(path)
        if record is None:
            corrupt.append({"path": str(path), "error": error})
            continue
        millis = _iso_to_ms(record.get("acquiredAt"))
        age = None if millis is None else max(0, int(time.time() * 1000) - millis)
        pid = record.get("pid")
        pid_gone = False
        if isinstance(pid, int) and pid > 0:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pid_gone = True
            except (PermissionError, OSError):
                pid_gone = False
        stale_reasons = []
        if age is None:
            stale_reasons.append("unparsable acquiredAt")
        elif age > stale_ms:
            stale_reasons.append("older than " + str(args.stale_hours) + "h")
        if pid_gone:
            stale_reasons.append("launcher pid not running (claim is never auto-released)")
        rows.append({
            "cwd": record.get("cwd"),
            "runId": record.get("runId"),
            "sessionId": record.get("sessionId"),
            "acquiredAt": record.get("acquiredAt"),
            "ageMs": age,
            "age": _duration_text(age) if age is not None else "?",
            "pid": pid,
            "taskSummary": record.get("taskSummary"),
            "state": record.get("state"),
            "stale": bool(stale_reasons),
            "staleReasons": stale_reasons,
            "file": str(path),
        })
    claims_bytes, claims_files, claims_truncated = _bounded_dir_size(
        CLAIMS_DIR, suffix=".json"
    )
    runs_bytes, runs_files, runs_truncated = _bounded_dir_size(RUNS_DIR)
    notify_bytes, notify_files, notify_truncated = _bounded_dir_size(NOTIFICATIONS_DIR)
    # The registry's own caps, read once: a bounded file whose growth is
    # reported makes "did compaction keep up" answerable without guessing.
    registry_doc = read_registry()
    coordination_doc = read_coordination()
    ledger = {
        "claims": {"path": str(CLAIMS_DIR), "bytes": claims_bytes,
                   "files": claims_files, "truncated": claims_truncated},
        "registry": {"path": str(REGISTRY_PATH), "bytes": _file_size(REGISTRY_PATH),
                     "tasks": len(registry_doc.get("tasks") or {}),
                     "sessions": len(registry_doc.get("sessions") or {}),
                     "maxTasks": REGISTRY_MAX_TASKS, "maxSessions": REGISTRY_MAX_SESSIONS,
                     "maxBytes": REGISTRY_MAX_BYTES},
        # The coordination ledger is the Step 4 file that deliberately GROWS:
        # report it next to the others so "did the caps keep up" is answerable
        # without guessing, and show where a reader's cursor would stand.
        "coordination": {"path": str(COORDINATION_PATH),
                         "bytes": _file_size(COORDINATION_PATH),
                         "entries": len(coordination_doc.get("entries") or []),
                         "cursor": coordination_doc.get("cursor"),
                         "count": coordination_doc.get("count"),
                         "foldedThroughCursor": coordination_doc.get("foldedThroughCursor"),
                         "expiredThroughCursor": coordination_doc.get("expiredThroughCursor"),
                         "folded": (coordination_doc.get("folded") or {}).get("records"),
                         "maxEntries": COORDINATION_MAX_ENTRIES,
                         "maxBytes": COORDINATION_MAX_BYTES,
                         "retentionMs": COORDINATION_RETENTION_MS,
                         "streamCursor": coordination_doc.get("streamCursor")},
        "runs": {"path": str(RUNS_DIR), "bytes": runs_bytes,
                 "files": runs_files, "truncated": runs_truncated},
        "notifications": {"path": str(NOTIFICATIONS_DIR), "bytes": notify_bytes,
                          "files": notify_files, "truncated": notify_truncated},
    }
    stale = [row for row in rows if row["stale"]]
    if getattr(args, "json", False):
        print(json.dumps({
            "readOnly": True,
            "claimsDir": str(CLAIMS_DIR),
            "claimCount": len(rows),
            "claims": rows,
            "staleCount": len(stale),
            "corrupt": corrupt,
            "truncated": truncated or claims_truncated,
            "ledger": ledger,
        }, ensure_ascii=False, indent=2))
        return 0
    print("claims dir   " + str(CLAIMS_DIR))
    print("claims       " + str(len(rows)) + " (" + _size_text(claims_bytes) + ", "
          + str(claims_files) + " file(s))")
    if truncated or claims_truncated:
        print("WARNING: claim scan truncated at " + str(CLAIM_SCAN_CAP) + " entries")
    if len(rows) >= CLAIM_MAX_FILES:
        print(
            "WARNING: " + str(len(rows)) + " claims held (launch cap "
            + str(CLAIM_MAX_FILES) + "); release finished claims or launches will be refused"
        )
    elif len(rows) * 4 >= CLAIM_MAX_FILES * 3:
        print(
            "NOTE: " + str(len(rows)) + " of " + str(CLAIM_MAX_FILES)
            + " claims held; release finished ones soon"
        )
    if not rows and not corrupt:
        print("no claims held")
    for row in rows:
        print("")
        print(("STALE  " if row["stale"] else "claim  ") + str(row["cwd"]))
        print("  run        " + str(row.get("runId") or "-"))
        print("  session    " + str(row.get("sessionId") or "-"))
        print("  acquired   " + str(row.get("acquiredAt") or "?")
              + "  (" + row["age"] + " ago)")
        print("  pid        " + str(row.get("pid") or "-"))
        if row.get("taskSummary"):
            print("  task       " + str(row["taskSummary"]))
        if row.get("staleReasons"):
            print("  stale      " + "; ".join(row["staleReasons"]))
    if corrupt:
        print("")
        print("CORRUPT claim file(s):")
        for item in corrupt:
            print("  " + item["path"] + "  " + str(item["error"]))
    print("")
    print("ledger sizes")
    for key in ("registry", "coordination", "runs", "notifications"):
        item = ledger[key]
        suffix = ""
        if item.get("files") is not None:
            suffix = "  " + _size_text(item["bytes"]) + " / " + str(item["files"]) + " file(s)"
            if item.get("truncated"):
                suffix += "  (truncated at " + str(CLAIM_SCAN_CAP) + ")"
        else:
            suffix = ("  " + _size_text(item["bytes"])) if item.get("bytes") is not None else "  (absent)"
        print("  " + key.ljust(14) + suffix)
        if key == "registry" and item.get("tasks") is not None:
            print("  " + "".ljust(14) + str(item["tasks"]) + " task(s), "
                  + str(item["sessions"]) + " session(s); caps "
                  + str(item["maxTasks"]) + "/" + str(item["maxSessions"])
                  + " and " + _size_text(item["maxBytes"]))
        if key == "coordination":
            print("  " + "".ljust(14) + str(item["entries"]) + " record(s), cursor "
                  + str(item["cursor"]) + " (count " + str(item["count"])
                  + "); caps " + str(item["maxEntries"]) + " records / "
                  + _size_text(item["maxBytes"]))
            if item.get("folded") or item.get("expiredThroughCursor"):
                print("  " + "".ljust(14) + "folded " + str(item.get("folded") or 0)
                      + " through cursor " + str(item.get("foldedThroughCursor"))
                      + "; expired through " + str(item.get("expiredThroughCursor"))
                      + " (retention " + str(item["retentionMs"]) + " ms)")
            print("  " + "".ljust(14) + "streams "
                  + "  ".join(str(k) + "=" + str(v)
                              for k, v in (item.get("streamCursor") or {}).items()))
    print("")
    print("doctor is read-only: nothing was created, released or modified")
    return 0


def _size_text(size):
    if size is None:
        return "absent"
    value = float(size)
    for unit in ("B", "KiB", "MiB"):
        if value < 1024 or unit == "MiB":
            return ("%d %s" % (value, unit)) if unit == "B" else ("%.1f %s" % (value, unit))
        value /= 1024
    return "%.1f MiB" % value


def _finalize_claim(cwd, state):
    """Record the run's final state on the claim. Never releases it.

    One small write per run (not per event). The claim stays owned until the
    explicit `claim-release`, so a finished-but-unreleased workspace is
    visible in `gw.py doctor` instead of silently available again.
    """
    try:
        update_claim(cwd, state="finished:" + str(state))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Connection state vs execution state (Agentlink Step 2, 2026-12-07).
#
# WHY: a run used to be reported on one axis ("completed"/"failed"/"timeout")
# that mixed "did the host answer?" with "what is the task doing?". A host that
# had gone away therefore read as a FAILED TASK, and an approval parked on a
# human was indistinguishable from a turn that had ended. Two axes, never one:
#
#   connection: connected | host_unreachable | session_not_found
#               (+ auth_unavailable when the host answered but the bridge could
#                not authenticate: no token candidate, or all of them rejected)
#   execution:  running | awaiting_approval | awaiting_question | turn_completed
#               | interrupted
#               (+ awaiting_input, blocked, turn_failed, no_turn_yet — only
#                values the gateway genuinely reports)
#
# CHEAP BY CONSTRUCTION: one `session/list` shared by every row, one
# `session/state` per inspected session (~2 ms; it carries `pendingInput`, the
# authoritative approval-vs-question discriminator), and one `session/events`
# tail (~3 ms) only when the state alone cannot name the turn outcome. Nothing
# streams, nothing polls, nothing runs resident.
#
# STALE, NOT FAILED: when the host cannot be reached, the last observed
# execution state is read from ONE bounded cache file (DSH_STATE_FILE) and
# reported with stale=true plus the time it was observed. The cache is written
# only when an observed connection/execution value actually changed, and it is
# folded to STATE_MAX_ENTRIES newest sessions on every write.
# ---------------------------------------------------------------------------

STATE_PATH = Path(CONFIG.state_file)
STATE_VERSION = 1
STATE_MAX_ENTRIES = 200        # cache folds to this many newest sessions
STATE_MAX_BYTES = 96 * 1024    # hard ceiling for the folded file

CONNECTION_CONNECTED = "connected"
CONNECTION_HOST_UNREACHABLE = "host_unreachable"
CONNECTION_SESSION_NOT_FOUND = "session_not_found"
CONNECTION_AUTH_UNAVAILABLE = "auth_unavailable"

EXEC_RUNNING = "running"
EXEC_AWAITING_APPROVAL = "awaiting_approval"
EXEC_AWAITING_QUESTION = "awaiting_question"
EXEC_AWAITING_INPUT = "awaiting_input"
EXEC_TURN_COMPLETED = "turn_completed"
EXEC_INTERRUPTED = "interrupted"
EXEC_BLOCKED = "blocked"
EXEC_TURN_FAILED = "turn_failed"
EXEC_NO_TURN_YET = "no_turn_yet"
EXEC_UNKNOWN = "unknown"

QUEUE_PLACEMENTS = ("queued", "steering", "context")

BACKGROUND_JOBS_NOTE = (
    "Turn cancellation stops this turn only. Background jobs started by the "
    "session (shell commands detached with the job tool, long builds, servers) "
    "are NOT stopped by this command; stop them explicitly if they must end."
)
CLAIM_NOTE = (
    "Cancelling never releases a workspace claim: release stays the explicit "
    "`gw.py claim-release --cwd <path>` operation after verification."
)


class HostUnreachable(RuntimeError):
    """The gateway host could not be reached at all — a transport failure.

    This is deliberately NOT a task failure: the task's own state is unknown,
    and callers must report it on the connection axis only.

    `cause` refines the connection axis without changing the message (which is
    kept verbatim for existing consumers):
      "transport" — a candidate existed but the network refused (host down);
      "auth"      — the host ANSWERED and rejected every token (401/403), so it
                    is up but this bridge cannot act on it;
      "no-token"  — nothing was even dialed: no URL or log yielded a token.
    """

    def __init__(self, message, cause="transport"):
        RuntimeError.__init__(self, message)
        self.cause = cause


class RemoteError(RuntimeError):
    """A Typert Remote refused the call. `.code` is the RemoteError code.

    The message text keeps the historical `remote error: {...}` prefix so that
    every existing consumer and test keeps working unchanged.
    """

    def __init__(self, message, code=None, details=None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


def open_gateway():
    """The single seam Step-2 code uses to reach the runtime.

    Tests replace this with a fake; nothing in the status/cancel path touches
    the network except through the object it returns.
    """
    return Gateway()


def classify_connection_error(exc):
    """Map a raised exception onto the connection axis.

    Anything that reached the host and failed there is `connected` (the host
    answered; the RPC itself was refused), which is what keeps "PC is down"
    from being confused with "this session is gone".
    """
    if isinstance(exc, HostUnreachable):
        # Only a credential the host actually REJECTED is an auth problem; no
        # token at all or a refused connection both mean the host is not
        # reachable for us, which is the transport axis.
        if getattr(exc, "cause", None) == "auth":
            return CONNECTION_AUTH_UNAVAILABLE
        return CONNECTION_HOST_UNREACHABLE
    if isinstance(exc, RemoteError):
        if exc.code == "session/not-found":
            return CONNECTION_SESSION_NOT_FOUND
        return CONNECTION_CONNECTED
    if isinstance(exc, (urllib.error.URLError, ConnectionError, socket.timeout, TimeoutError)):
        return CONNECTION_HOST_UNREACHABLE
    return CONNECTION_CONNECTED


def read_state_cache(path=None):
    """`{version, states}` from DSH_STATE_FILE; an empty cache when unreadable.

    Never raises: a missing or corrupt cache only means there is no last
    observed state to show while the host is down.
    """
    target = Path(path) if path is not None else STATE_PATH
    empty = {"version": STATE_VERSION, "states": {}}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(data, dict) or not isinstance(data.get("states"), dict):
        return empty
    return {"version": STATE_VERSION, "states": data["states"]}


def _folded_states(states):
    """Newest-first fold to STATE_MAX_ENTRIES, then by size if still too big."""
    def stamp(entry):
        value = (entry or {}).get("observedAt")
        millis = _iso_to_ms(value) if isinstance(value, str) else None
        return millis if millis is not None else 0

    ordered = sorted(states.items(), key=lambda pair: stamp(pair[1]), reverse=True)
    kept = dict(ordered[:STATE_MAX_ENTRIES])
    while len(kept) > 1:
        size = len(json.dumps({"version": STATE_VERSION, "states": kept},
                              ensure_ascii=False))
        if size <= STATE_MAX_BYTES:
            break
        oldest = min(kept, key=lambda key: stamp(kept[key]))
        del kept[oldest]
    return kept


def update_state_cache(rows, path=None):
    """Record observed execution states; write only on a real transition.

    Returns `(written, entries)`. A status/cancel invocation therefore costs at
    most one small read, and a write only when something changed — never a
    write per event, never a write per poll.
    """
    target = Path(path) if path is not None else STATE_PATH
    current = read_state_cache(target)
    states = dict(current.get("states") or {})
    changed = False
    for row in rows or []:
        if row.get("connection") != CONNECTION_CONNECTED:
            continue           # an unreachable host observes nothing
        session_id = row.get("sessionId")
        if not session_id:
            continue
        previous = states.get(session_id) or {}
        entry = {
            "execution": row.get("execution") or EXEC_UNKNOWN,
            "connection": row.get("connection"),
            "observedAt": row.get("observedAt"),
            "cursor": row.get("cursor"),
            "title": row.get("title") or previous.get("title") or "",
            "cwd": row.get("cwd") or previous.get("cwd") or "",
            # A running turn has no tail read, so keep the last known outcome
            # (stale-tolerant) rather than flapping the cache on every call.
            "turnEnd": (row.get("turnEnd") or {}).get("kind")
                       or previous.get("turnEnd"),
            "queueTotal": (row.get("queue") or {}).get("total"),
        }
        if all(previous.get(key) == entry[key] for key in
               ("execution", "connection", "turnEnd", "queueTotal")):
            continue           # same observation: no write, no churn
        states[session_id] = entry
        changed = True
    if not changed:
        return False, len(states)
    folded = _folded_states(states)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(target.name + ".tmp-" + str(os.getpid()))
        temp.write_text(
            json.dumps({"version": STATE_VERSION, "states": folded},
                       ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8",
        )
        os.replace(temp, target)
    except OSError:
        return False, len(folded)
    return True, len(folded)


def cached_row(session_id, connection, reason=None):
    """A row built from the last observed state — used when the host is away."""
    entry = (read_state_cache().get("states") or {}).get(session_id) or {}
    return {
        "sessionId": session_id,
        "title": entry.get("title") or "",
        "cwd": entry.get("cwd") or "",
        "connection": connection,
        "execution": entry.get("execution") or EXEC_UNKNOWN,
        "stale": True,
        "staleReason": ("host-unreachable"
                        if connection != CONNECTION_CONNECTED else "no-live-agent"),
        "observedAt": entry.get("observedAt"),
        "executionSource": "cache" if entry else "none",
        "cursor": entry.get("cursor"),
        "queue": {"queued": 0, "steering": 0, "context": 0,
                  "total": entry.get("queueTotal") or 0, "stale": True},
        "pendingInput": [],
        "turnEnd": ({"kind": entry.get("turnEnd")} if entry.get("turnEnd") else None),
        "updatedAt": None,
        "claim": None,
        "error": reason,
    }


def _queue_counts(queue_items):
    """Depth per placement kind — never one lumped number."""
    counts = {placement: 0 for placement in QUEUE_PLACEMENTS}
    for item in queue_items or []:
        placement = (item or {}).get("placement") or "queued"
        counts[placement] = counts.get(placement, 0) + 1
    counts["total"] = sum(counts[placement] for placement in QUEUE_PLACEMENTS)
    counts["stale"] = False
    return counts


def _turn_end_of(records):
    """The LAST `turn/end` in a history tail, as a small row, or None."""
    for record in reversed(records or []):
        event = (record or {}).get("event") or {}
        if event.get("type") != "turn/end":
            continue
        data = event.get("data") or {}
        reason = data.get("reason") or {}
        kind = reason.get("kind")
        detail = reason.get("reason") or reason.get("error")
        if isinstance(detail, dict):
            detail = detail.get("kind") or detail.get("message")
        return {
            "kind": kind,
            "detail": detail,
            "turn": data.get("turn"),
            "seq": event.get("seq"),
        }
    return None


def execution_of(state, turn_end, has_records):
    """Name the execution state. Pending input outranks `running`.

    A turn parked on a human is still `running` on the wire, but the only thing
    an operator can act on is the block — and an approval and a question are
    different actions, so they are different states.
    """
    pending = (state or {}).get("pendingInput") or []
    if "approval" in pending:
        return EXEC_AWAITING_APPROVAL
    if "question" in pending:
        return EXEC_AWAITING_QUESTION
    if "other" in pending:
        return EXEC_AWAITING_INPUT
    if (state or {}).get("running"):
        return EXEC_RUNNING
    if turn_end is None:
        return EXEC_INTERRUPTED if has_records else EXEC_NO_TURN_YET
    kind = turn_end.get("kind")
    if kind in ("completed", "max-tokens"):
        return EXEC_TURN_COMPLETED
    if kind in ("aborted", "interrupted", "forked"):
        return EXEC_INTERRUPTED
    if kind == "blocked":
        return EXEC_BLOCKED
    if kind == "error":
        return EXEC_TURN_FAILED
    return EXEC_INTERRUPTED


def _claim_row(record):
    millis = _iso_to_ms(record.get("acquiredAt"))
    return {
        "cwd": record.get("cwd"),
        "runId": record.get("runId"),
        "sessionId": record.get("sessionId"),
        "state": record.get("state"),
        "acquiredAt": record.get("acquiredAt"),
        "heldMs": None if millis is None else max(0, int(time.time() * 1000) - millis),
        "released": False,
    }


def claim_for_session(session_id, cwd=None, entries=None):
    """The claim this session holds, if any. Reads only; never releases.

    `cwd` short-circuits the scan when the operator already knows the
    workspace; otherwise at most CLAIM_SCAN_CAP claim files are read.
    """
    if cwd:
        try:
            target = _claim_file(normalize_cwd(cwd))
        except (OSError, ValueError):
            return None
        if target.exists():
            record, _error = read_claim(target)
            if record is not None:
                return _claim_row(record)
        return None
    scanned = 0
    for path in (entries if entries is not None else sorted(CLAIMS_DIR.glob("*.json"))):
        if scanned >= CLAIM_SCAN_CAP:
            break
        scanned += 1
        record, _error = read_claim(path)
        if record is not None and record.get("sessionId") == session_id:
            return _claim_row(record)
    return None


def _listing_index(listing):
    """sessionId -> the few list fields status needs. One listing, many rows."""
    index = {}
    for item in (listing or {}).get("items") or []:
        session_id = item.get("sessionId")
        if not session_id:
            continue
        values = (item.get("projections") or {}).get("values") or {}
        index[session_id] = {
            "title": values.get("title") or "",
            "cwd": item.get("cwd") or values.get("workingDirectory") or "",
            "running": item.get("running"),
            "agentAvailable": bool(item.get("agentAvailable")),
            "updatedAt": item.get("updatedAt"),
        }
    return index


def _detached_row(session_id, info, claim, reason):
    """A row for a session the host reports as having no live agent.

    Reading `session/state` for such a session is not free: the host has to
    re-attach it, which on an old session costs 70 ms to 1.5 s and is exactly
    the kind of work an inventory must not do for hundreds of rows. The last
    observation is what the cache is for, so this reuses it and says so.
    """
    row = cached_row(session_id, CONNECTION_CONNECTED, reason)
    row["title"] = (info or {}).get("title") or row.get("title") or ""
    row["cwd"] = (info or {}).get("cwd") or row.get("cwd") or ""
    row["updatedAt"] = (info or {}).get("updatedAt")
    row["claim"] = claim
    row["note"] = "no live agent attached to this session on the host"
    return row


def _status_row(gw, session_id, info, claim=None, registry=None):
    """One row: one state read, plus one cheap tail read only when needed.

    `registry` is the document `collect_status` already read; passing it keeps
    the task lineage free (no extra file read per row).
    """
    observed = _iso_now()
    lineage = lineage_of(registry or {}, session_id)
    row = {
        "sessionId": session_id,
        "title": (info or {}).get("title") or "",
        "cwd": (info or {}).get("cwd") or "",
        "updatedAt": (info or {}).get("updatedAt"),
        "taskId": lineage["taskId"],
        "continuationCount": lineage["continuationCount"],
        "connection": CONNECTION_CONNECTED,
        "execution": None,
        "stale": False,
        "staleReason": None,
        "observedAt": observed,
        "executionSource": "session/state",
        "cursor": None,
        "queue": {"queued": 0, "steering": 0, "context": 0, "total": 0,
                  "stale": False},
        "pendingInput": [],
        "turnEnd": None,
        "claim": claim,
        "error": None,
    }
    state = None
    try:
        state = gw.call("session/state", {"request": {"sessionId": session_id}})
    except Exception as exc:
        row["connection"] = classify_connection_error(exc)
        row["error"] = type(exc).__name__ + ": " + str(exc)
        row["execution"] = EXEC_UNKNOWN
        return row
    row["cursor"] = (state or {}).get("cursor")
    row["pendingInput"] = list((state or {}).get("pendingInput") or [])
    row["queue"] = _queue_counts((state or {}).get("queue"))
    # The tail is only needed when neither a pending input nor `running` names
    # the state; skipping it in those cases keeps the common case at one RPC.
    tail_records, has_records, tail_failed = [], False, False
    if not (state or {}).get("running") and not row["pendingInput"]:
        try:
            tail = gw.call(
                "session/events",
                {"request": {"address": {"kind": "session", "sessionId": session_id},
                             "maxMessages": 1}},
            )
            tail_records = (tail or {}).get("records") or []
            has_records = bool(tail_records)
        except Exception as exc:
            tail_failed = True
            row["error"] = type(exc).__name__ + ": " + str(exc)
    row["turnEnd"] = _turn_end_of(tail_records)
    if tail_failed:
        # A tail that could not be read is missing evidence, not a session
        # without turns: naming it "no_turn_yet" would invent a fact.
        row["execution"] = EXEC_UNKNOWN
        row["executionSource"] = "unavailable (session/events refused)"
        return row
    row["execution"] = execution_of(state, row["turnEnd"], has_records)
    if row["pendingInput"]:
        row["executionSource"] = "session/state.pendingInput"
    elif not (state or {}).get("running"):
        row["executionSource"] = "session/state + session/events tail"
    return row


def _select_sessions(index, requested, include_all, claims_sessions):
    if requested:
        return list(requested)
    if include_all:
        return sorted(index)
    preferred = [session_id for session_id, info in index.items()
                 if info.get("agentAvailable")]
    for session_id in claims_sessions:
        if session_id in index and session_id not in preferred:
            preferred.append(session_id)
    return sorted(preferred)


def collect_status(gw=None, sessions=None, include_all=False):
    """The whole two-axis snapshot. `gw` is injectable for tests."""
    requested = [item for item in (sessions or []) if item]
    rows = []
    connection = CONNECTION_CONNECTED
    failure = None
    listing, index = None, {}
    claims_sessions = []
    for path in sorted(CLAIMS_DIR.glob("*.json"))[:CLAIM_SCAN_CAP]:
        record, _error = read_claim(path)
        if record is not None and record.get("sessionId"):
            claims_sessions.append(record["sessionId"])
    try:
        client = gw or open_gateway()
    except Exception as exc:
        return _offline_rows(requested, exc)
    try:
        listing = client.call("session/list", {"_request": {}})
        index = _listing_index(listing)
    except Exception as exc:
        return _offline_rows(requested, exc)
    explicit = set(requested)
    registry = read_registry()  # one read for the whole inventory
    for session_id in _select_sessions(index, requested, include_all, claims_sessions):
        info = index.get(session_id) or {}
        claim = claim_for_session(session_id, cwd=info.get("cwd") or None)
        if session_id not in explicit and info.get("agentAvailable") is False:
            # Bulk row for a session nobody has attached: reuse the cache
            # instead of making the host re-attach it. An explicitly named
            # session always gets a real read.
            rows.append(_detached_row(session_id, info, claim, None))
            continue
        rows.append(_status_row(client, session_id, info, claim, registry=registry))
    return {
        "checkedAt": _iso_now(),
        "gateway": BASE,
        "connection": connection,
        "sessions": rows,
        "cache": {"path": str(STATE_PATH), "written": False, "entries": 0},
        "failure": failure,
    }


def _offline_rows(requested, exc):
    """Everything we can say when the host is down: last observed, marked stale."""
    connection = classify_connection_error(exc)
    cached = read_state_cache().get("states") or {}
    ids = requested or sorted(
        cached, key=lambda key: _iso_to_ms((cached.get(key) or {}).get("observedAt")) or 0,
        reverse=True,
    )
    rows = []
    for session_id in ids:
        row = cached_row(session_id, connection,
                         type(exc).__name__ + ": " + str(exc))
        # The claim ledger is local, so it is still readable while the host is
        # away: "PC is down" must not hide the fact that a workspace is held.
        if row.get("cwd"):
            row["claim"] = claim_for_session(session_id, cwd=row["cwd"])
        rows.append(row)
    return {
        "checkedAt": _iso_now(),
        "gateway": BASE,
        "connection": connection,
        "sessions": rows,
        "cache": {"path": str(STATE_PATH), "written": False, "entries": len(cached)},
        "failure": type(exc).__name__ + ": " + str(exc),
    }


def print_status(result):
    connection = result.get("connection")
    print("gateway      " + str(result.get("gateway")))
    print("checked      " + str(result.get("checkedAt")))
    print("connection   " + str(connection))
    if connection == CONNECTION_HOST_UNREACHABLE:
        print("")
        print("NOTE: the host being unreachable says nothing about the task.")
        print("      Execution states below are the LAST OBSERVED values (STALE);")
        print("      this is not a task failure.")
    elif connection == CONNECTION_AUTH_UNAVAILABLE:
        print("")
        print("NOTE: the host answered but the bridge could not authenticate, so")
        print("      execution states are the LAST OBSERVED values (STALE).")
    sessions = result.get("sessions") or []
    if not sessions:
        print("")
        print("no sessions to report")
    for row in sessions:
        print("")
        head = "session  " + str(row.get("sessionId"))
        if row.get("title"):
            head += '  "' + str(row.get("title")) + '"'
        print(head)
        print("  connection  " + str(row.get("connection")))
        execution = str(row.get("execution"))
        if row.get("stale"):
            observed_ms = _iso_to_ms(row.get("observedAt"))
            if row.get("staleReason") == "no-live-agent":
                # Connected host, but this session has no attached agent: the
                # value is a reused last observation, not a "PC is down" claim.
                execution += "  [CACHED: no live agent on the host, last observed " \
                    + (str(row.get("observedAt")) if observed_ms is not None
                       else "never") + "]"
            elif observed_ms is None:
                execution += "  [STALE: never observed on this host]"
            else:
                age = _duration_text(max(0, int(time.time() * 1000) - observed_ms))
                execution += "  [STALE: last observed " \
                    + str(row.get("observedAt")) + ", " + age + " ago]"
        print("  execution   " + execution)
        if row.get("turnEnd"):
            detail = row["turnEnd"].get("detail")
            print("  turn end    " + str(row["turnEnd"].get("kind"))
                  + (" (" + str(detail) + ")" if detail else "")
                  + "  turn " + str(row["turnEnd"].get("turn")))
        queue = row.get("queue") or {}
        print("  queue       " + str(queue.get("total")) + " total"
              + "  (queued " + str(queue.get("queued"))
              + ", steering " + str(queue.get("steering"))
              + ", context " + str(queue.get("context")) + ")"
              + ("  [STALE]" if queue.get("stale")
                 and row.get("staleReason") != "no-live-agent" else "")
              + ("  [CACHED]" if queue.get("stale")
                 and row.get("staleReason") == "no-live-agent" else ""))
        if row.get("pendingInput"):
            print("  pending     " + ", ".join(str(item) for item in row["pendingInput"]))
        if row.get("cwd"):
            print("  cwd         " + str(row.get("cwd")))
        if row.get("taskId"):
            extra = ""
            if row.get("continuationCount") is not None:
                extra = "  (follow-ups " + str(row.get("continuationCount")) + ")"
            print("  task        " + str(row.get("taskId")) + extra)
        claim = row.get("claim")
        if claim:
            print("  claim       " + str(claim.get("runId") or "-")
                  + "  state=" + str(claim.get("state") or "?")
                  + "  held=" + _duration_text(claim.get("heldMs") or 0))
        elif row.get("cwd"):
            print("  claim       none")
        if row.get("error"):
            print("  error       " + str(row.get("error")))
    cache = result.get("cache") or {}
    print("")
    print("state cache  " + str(cache.get("entries")) + " session(s) in "
          + str(cache.get("path")) + ("  [written]" if cache.get("written") else ""))


def cmd_status(args):
    """`gw.py status`: connection and execution, never conflated."""
    result = collect_status(sessions=getattr(args, "session", None) or [],
                            include_all=bool(getattr(args, "all", False)))
    if result.get("connection") == CONNECTION_CONNECTED:
        written, entries = update_state_cache(result.get("sessions") or [])
        result["cache"] = {"path": str(STATE_PATH), "written": bool(written),
                           "entries": entries}
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print_status(result)
    return 0


# ---------------------------------------------------------------------------
# Cancel (Agentlink Step 2, 2026-12-07).
#
# TWO OPERATIONS, never one flag: `cancel turn` stops the turn that is running
# (the queue survives — the gateway cancels with `keepInbox: true`), and
# `cancel queue` drops queued prompts one item at a time. They are separate
# subcommands because they have different outcomes, different exit codes and
# different operator intent.
#
# NON-ATOMIC, AND HONEST ABOUT IT: queue cancellation is a per-item RPC. The
# result carries the requested/removed/alreadyClaimed/failed breakdown, the
# number of items still queued afterwards, and `complete: false` whenever any
# part of it did not happen. Exit code 1 in that case, 0 only on full success.
#
# WHAT CANCELLING DOES NOT DO: it does not stop background jobs, and it does
# NOT release the workspace claim. Release stays the explicit
# `gw.py claim-release` step after verification.
# ---------------------------------------------------------------------------


def _cancel_prelude(action, session_id):
    return {
        "sessionId": session_id,
        "action": action,
        # Safety-side cancel and approval denial work regardless of claim
        # state: nothing here consults or blocks on a claim.
        "claimGate": "none",
        "connection": CONNECTION_CONNECTED,
        "ok": False,
        "cancelAccepted": False,
        "backgroundJobsStopped": False,
        "backgroundJobsNote": BACKGROUND_JOBS_NOTE,
        "claimReleased": False,
        "claimNote": CLAIM_NOTE,
        "claim": None,
        "error": None,
    }


def _turn_cancel(args):
    session_id = args.session
    out = _cancel_prelude("turn-cancel", session_id)
    try:
        gw = open_gateway()
    except Exception as exc:
        out["connection"] = classify_connection_error(exc)
        out["error"] = type(exc).__name__ + ": " + str(exc)
        return out, 1
    try:
        before = gw.call("session/state", {"request": {"sessionId": session_id}})
    except Exception as exc:
        out["connection"] = classify_connection_error(exc)
        out["error"] = type(exc).__name__ + ": " + str(exc)
        return out, 1
    out["before"] = {
        "running": bool((before or {}).get("running")),
        "cursor": (before or {}).get("cursor"),
        "queue": _queue_counts((before or {}).get("queue")),
        "pendingInput": list((before or {}).get("pendingInput") or []),
    }
    # Cancel is low-frequency, so one extra tail read buys an honest
    # `executionBefore`: without it a quiet session would be named
    # `no_turn_yet` even when its last turn had just been aborted.
    before_tail, before_has_records = None, False
    if not out["before"]["running"] and not out["before"]["pendingInput"]:
        try:
            tail = gw.call(
                "session/events",
                {"request": {"address": {"kind": "session", "sessionId": session_id},
                             "maxMessages": 1}},
            )
            before_tail = _turn_end_of((tail or {}).get("records"))
            before_has_records = bool((tail or {}).get("records"))
        except Exception as exc:
            out["error"] = type(exc).__name__ + ": " + str(exc)
    try:
        gw.call("session/cancel", {"request": {"sessionId": session_id}})
        out["cancelAccepted"] = True
    except Exception as exc:
        out["connection"] = classify_connection_error(exc)
        out["error"] = type(exc).__name__ + ": " + str(exc)
        out["cancelAccepted"] = False
        return out, 1
    # Bounded settle (low-frequency operation, no background polling): the
    # cancel is accepted asynchronously, so give the turn a moment to close.
    deadline = time.monotonic() + max(0, int(getattr(args, "settle_ms", 3000))) / 1000.0
    after = before
    while True:
        try:
            after = gw.call("session/state", {"request": {"sessionId": session_id}})
        except Exception as exc:
            out["error"] = type(exc).__name__ + ": " + str(exc)
            break
        if not (after or {}).get("running") or time.monotonic() >= deadline:
            break
        time.sleep(0.25)
    out["after"] = {
        "running": bool((after or {}).get("running")),
        "cursor": (after or {}).get("cursor"),
        "queue": _queue_counts((after or {}).get("queue")),
        "pendingInput": list((after or {}).get("pendingInput") or []),
    }
    turn_end, has_records = None, False
    try:
        tail = gw.call(
            "session/events",
            {"request": {"address": {"kind": "session", "sessionId": session_id},
                         "maxMessages": 1}},
        )
        turn_end = _turn_end_of((tail or {}).get("records"))
        has_records = bool((tail or {}).get("records"))
    except Exception as exc:
        out["error"] = out["error"] or (type(exc).__name__ + ": " + str(exc))
    out["executionBefore"] = execution_of(before, before_tail, before_has_records)
    out["turnEnd"] = turn_end
    out["executionAfter"] = execution_of(after, turn_end, has_records)
    out["queueRetained"] = bool((out["after"]["queue"] or {}).get("total"))
    out["claim"] = claim_for_session(session_id, cwd=getattr(args, "cwd", None))
    out["ok"] = not (after or {}).get("running")
    if out["before"]["running"] is False:
        out["note"] = "no turn was running when cancel was sent"
    update_state_cache([{
        "sessionId": session_id,
        "connection": CONNECTION_CONNECTED,
        "execution": out["executionAfter"],
        "observedAt": _iso_now(),
        "cursor": out["after"].get("cursor"),
        "turnEnd": turn_end,
        "queue": out["after"]["queue"],
    }])
    return out, 0 if out["ok"] else 1


def _queue_cancel(args):
    session_id = args.session
    out = _cancel_prelude("queue-cancel", session_id)
    out["queueCancelSupported"] = False
    out.update({"complete": False, "partial": False, "breakdown": None,
                "remaining": None, "unknownIds": []})
    try:
        gw = open_gateway()
    except Exception as exc:
        out["connection"] = classify_connection_error(exc)
        out["error"] = type(exc).__name__ + ": " + str(exc)
        return out, 1
    try:
        before = gw.call("session/state", {"request": {"sessionId": session_id}})
    except Exception as exc:
        out["connection"] = classify_connection_error(exc)
        out["error"] = type(exc).__name__ + ": " + str(exc)
        return out, 1
    queue = (before or {}).get("queue")
    out["attached"] = queue is not None
    out["before"] = {
        "running": bool((before or {}).get("running")),
        "cursor": (before or {}).get("cursor"),
        "queue": _queue_counts(queue),
        "pendingInput": list((before or {}).get("pendingInput") or []),
    }
    if queue is None:
        # No live agent: there is no queue to cancel, and saying "removed 0"
        # would imply the queue had been inspected.
        out["breakdown"] = {"requested": 0, "removed": 0, "alreadyClaimed": 0,
                            "failed": 0, "contextSkipped": 0, "remaining": 0}
        out["complete"] = True
        out["remaining"] = 0
        out["note"] = ("session has no live queue (not attached): nothing was "
                       "queued, so nothing was removed")
        out["claim"] = claim_for_session(session_id, cwd=getattr(args, "cwd", None))
        return out, 0
    items = [item for item in queue
             if (item or {}).get("placement") in ("queued", "steering")]
    context = [item for item in queue
               if (item or {}).get("placement") == "context"]
    wanted = list(getattr(args, "item", None) or [])
    if wanted:
        by_id = {str((item or {}).get("id")): item for item in items}
        out["unknownIds"] = [item_id for item_id in wanted if item_id not in by_id]
        requested_items = [by_id[item_id] for item_id in wanted if item_id in by_id]
    else:
        requested_items = items
    removed, already_claimed, failed, errors = 0, 0, 0, []
    for item in requested_items:
        item_id = str((item or {}).get("id"))
        try:
            gw.call("session/updateQueue", {"request": {
                "sessionId": session_id, "itemId": item_id,
                "action": {"kind": "remove"}}})
            removed += 1
        except RemoteError as exc:
            if exc.code == "session/queue-item-not-found":
                # The agent claimed the item between our read and the removal:
                # it is no longer ours to cancel, and it may already have run.
                already_claimed += 1
            else:
                failed += 1
                errors.append({"itemId": item_id, "error": type(exc).__name__ + ": " + str(exc)})
        except Exception as exc:
            failed += 1
            errors.append({"itemId": item_id, "error": type(exc).__name__ + ": " + str(exc)})
    after = before
    try:
        after = gw.call("session/state", {"request": {"sessionId": session_id}})
    except Exception as exc:
        out["error"] = type(exc).__name__ + ": " + str(exc)
    remaining_counts = _queue_counts((after or {}).get("queue"))
    remaining = remaining_counts.get("queued", 0) + remaining_counts.get("steering", 0)
    requested = len(requested_items)
    breakdown = {
        "requested": requested,
        "removed": removed,
        "alreadyClaimed": already_claimed,
        "failed": failed,
        "contextSkipped": len(context) if not wanted else 0,
        "remaining": remaining,
    }
    out["breakdown"] = breakdown
    out["remaining"] = remaining
    out["queueCancelSupported"] = True
    out["after"] = {
        "running": bool((after or {}).get("running")),
        "cursor": (after or {}).get("cursor"),
        "queue": remaining_counts,
        "pendingInput": list((after or {}).get("pendingInput") or []),
    }
    if errors:
        out["itemErrors"] = errors
    settled = removed + already_claimed == requested
    out["complete"] = bool(settled and failed == 0 and not out["unknownIds"] and remaining == 0)
    out["partial"] = not out["complete"] and (removed + already_claimed) > 0
    out["claim"] = claim_for_session(session_id, cwd=getattr(args, "cwd", None))
    out["ok"] = out["complete"]
    if not out["complete"]:
        out["warning"] = (
            "NOT all requested queue items were cancelled; requesting 1 does not "
            "mean removing was 1: see breakdown"
        )
    update_state_cache([{
        "sessionId": session_id,
        "connection": CONNECTION_CONNECTED,
        "execution": execution_of(after, None, False),
        "observedAt": _iso_now(),
        "cursor": out["after"].get("cursor"),
        "turnEnd": None,
        "queue": remaining_counts,
    }])
    return out, 0 if out["complete"] else 1


def cmd_cancel(args):
    """`gw.py cancel turn|queue`: two separate operations, never merged."""
    if getattr(args, "cancel_cmd", None) == "turn":
        out, code = _turn_cancel(args)
    else:
        out, code = _queue_cancel(args)
    if getattr(args, "json", False):
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print_cancel(out)
    return code


def print_cancel(out):
    print(str(out.get("action")) + "  session " + str(out.get("sessionId")))
    print("connection   " + str(out.get("connection")))
    if out.get("error"):
        print("error        " + str(out.get("error")))
    before = out.get("before") or {}
    if before:
        queue = before.get("queue") or {}
        print("before       running=" + str(before.get("running"))
              + "  queue=" + str(queue.get("total"))
              + " (queued " + str(queue.get("queued"))
              + ", steering " + str(queue.get("steering"))
              + ", context " + str(queue.get("context")) + ")")
    if out.get("executionBefore"):
        print("execution    " + str(out.get("executionBefore")) + " -> "
              + str(out.get("executionAfter")))
    if out.get("turnEnd"):
        print("turn end     " + str((out.get("turnEnd") or {}).get("kind")))
    breakdown = out.get("breakdown")
    if breakdown:
        print("queue cancel requested=" + str(breakdown.get("requested"))
              + " removed=" + str(breakdown.get("removed"))
              + " alreadyClaimed=" + str(breakdown.get("alreadyClaimed"))
              + " failed=" + str(breakdown.get("failed"))
              + " contextSkipped=" + str(breakdown.get("contextSkipped")))
        print("remaining    " + str(breakdown.get("remaining")) + " queued item(s)")
        if out.get("unknownIds"):
            print("unknown ids  " + " ".join(out["unknownIds"]))
        if out.get("itemErrors"):
            for item in out["itemErrors"]:
                print("  failed     " + str(item.get("itemId")) + "  " + str(item.get("error")))
        print("complete     " + str(bool(out.get("complete")))
              + ("  (PARTIAL)" if out.get("partial") else ""))
    if out.get("queueRetained"):
        print("queue        retained (turn cancel does not drop queued prompts)")
    if out.get("note"):
        print("note         " + str(out.get("note")))
    claim = out.get("claim")
    if claim:
        print("claim        " + str(claim.get("runId") or "-")
              + "  cwd=" + str(claim.get("cwd"))
              + "  state=" + str(claim.get("state") or "?")
              + "  released=false")
    else:
        print("claim        none held for this session")
    print("")
    print("background   NOT stopped by this command (jobs keep running)")
    print("claim        NOT released by this command (explicit claim-release only)")


def _write_run_out(out, path):
    Path(path).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("WROTE", path)


def _refuse_run(error, out, args, reservation=None, registry_path=None,
                claim_action=None):
    """One refusal shape for `run`: JSON first, then the usual WROTE line.

    The JSON comes first so a caller can read the reason without parsing past
    the file notice, and the exit status is always 1 — a refused launch is never
    a silent no-op.
    """
    if reservation is not None:
        aborted = abort_task_launch(reservation, registry_path=registry_path,
                                    reason="refused:" + error.code)
        if aborted:
            out["reservation_aborted"] = aborted
    out["status"] = "refused"
    out["code"] = error.code
    out["error"] = error.message
    # The detail that made the caller's view stale belongs in the run file too:
    # whoever reads the file later needs the same facts the console showed.
    for key, value in (error.detail or {}).items():
        out.setdefault(key, value)
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    emit_refusal(error)
    print("WROTE", args.out)
    if claim_action == "release":
        try:
            release_claim(args.cwd)
        except Exception:
            pass
    elif claim_action == "finalize":
        _finalize_claim(args.cwd, "refused:" + error.code)
    raise SystemExit(1)


def cmd_run(args):
    """Launch (or continue) one task; refusals are typed and write nothing."""
    out = {"cwd": args.cwd}
    run_id = Path(args.out).stem
    task_id_arg = getattr(args, "task_id", None)
    follow_up = bool(getattr(args, "follow_up", False))
    registry_path = getattr(args, "registry", None)
    if follow_up and not task_id_arg:
        _refuse_run(
            Refused(
                CODE_BAD_RESPONSE,
                "--follow-up needs --task-id: a follow-up is counted against the "
                "task it continues, never against the session or the run id. "
                "Nothing was written.",
            ),
            out,
            args,
        )
    # ONE freshness read for the whole operation: `reserve_task_launch` reads
    # the registry under its lock and re-checks the task/budget there, so this
    # is both the preflight and the write — never a check followed by a
    # different write. A launch does no host read at all.
    #
    # The claim is acquired AFTER the reservation so a blocked workspace can
    # hand the reservation straight back (below) instead of burning a follow-up
    # slot; a refused launch therefore leaves the registry exactly as it was.
    if follow_up and getattr(args, "session", None):
        try:
            gw_preflight = Gateway()
            state = gw_preflight.call(
                "session/state", {"request": {"sessionId": args.session}})
        except Exception:
            state = None   # an unreadable state cannot prove a block; the
            # reservation's own checks still apply and the turn cannot answer.
        blocked_on = list((state or {}).get("pendingInput") or [])
        if blocked_on:
            # A follow-up never shares a path with an answer: while the session
            # is parked on a question or approval, the prompt is refused
            # outright instead of queued behind the thing it might be confused
            # with. Nothing is written and no claim is taken.
            _refuse_run(
                Refused(
                    CODE_BLOCKED,
                    "session " + str(args.session) + " is waiting on "
                    + ", ".join(str(item) for item in blocked_on)
                    + ": a follow-up cannot be queued until that is answered. "
                    "Nothing was written; use `gw.py answer` or `gw.py approve`.",
                    sessionId=args.session, pendingInput=blocked_on,
                ),
                out,
                args,
            )
    try:
        reservation = reserve_task_launch(
            run_id,
            args.cwd,
            args.task,
            args.out,
            registry_path=registry_path,
            task_id=task_id_arg,
            continuation=follow_up,
        )
    except Refused as error:
        out["taskId"] = task_id_arg
        _refuse_run(error, out, args)
    # Workspace claim BEFORE any session exists: no session is created, no
    # prompt is queued, and nothing touches the tree when another live claim
    # covers this cwd (or its ancestor/descendant).
    claim_path, conflict = acquire_claim(
        args.cwd, run_id=run_id, task_summary=args.task
    )
    if conflict is not None:
        aborted = abort_task_launch(reservation, registry_path=registry_path,
                                    reason="claim_blocked")
        if aborted:
            out["reservation_aborted"] = aborted
        out["status"] = "claim_blocked"
        out["claim"] = {key: conflict.get(key) for key in
                        ("kind", "cwd", "claims", "corrupt", "count", "error")}
        _write_run_out(out, args.out)
        print(blocked_claim_text(conflict))
        raise SystemExit(1)
    out["claim_file"] = str(claim_path)
    try:
        gw = Gateway()
        out["task_id"] = reservation["taskId"]
        out["taskId"] = reservation["taskId"]
        out["continuationCount"] = reservation["continuationCount"]
        out["continuationMax"] = reservation["continuationMax"]
        out["continuationRemaining"] = reservation["continuationRemaining"]
        out["followUp"] = follow_up
        create_args = {"cwd": args.cwd}
        if args.session:
            create_args["sessionId"] = args.session
        try:
            created = gw.call("session/create", {"request": create_args})
        except Exception:
            # The reservation is returned so a failed create never burns a
            # follow-up slot and never leaves a phantom session in the task.
            aborted = abort_task_launch(reservation, registry_path=registry_path)
            if aborted:
                out["reservation_aborted"] = aborted
            raise
        session_id = created["sessionId"]
        out["session_id"] = session_id
        # Record the session on the claim: a later doctor view then names the
        # session, not just the launcher pid. A claim from a launch that never
        # reaches this point is NOT cleaned up (claims never auto-expire); it
        # stays visible and is released explicitly after inspection.
        try:
            update_claim(args.cwd, sessionId=session_id, state="running")
        except Exception as exc:  # a claim annotation must never kill a run
            out["claim_update_error"] = type(exc).__name__ + ": " + str(exc)
        # Bind the created session to its task BEFORE the prompt is queued, so
        # every turn/end of this session can be joined to its run id and taskId.
        out["run_id"] = run_id
        try:
            committed = commit_task_launch(reservation, session_id,
                                           registry_path=registry_path)
            out["registry"] = committed["registryPath"]
            out["task_id"] = committed["taskId"]
            out["taskId"] = committed["taskId"]
            out["continuationCount"] = committed["continuationCount"]
            out["continuationRemaining"] = committed["continuationRemaining"]
        except Refused as error:
            out["session_id"] = session_id
            _refuse_run(error, out, args, claim_action="finalize")
        except Exception as exc:  # a registry failure must never kill a run
            out["registry_error"] = type(exc).__name__ + ": " + str(exc)

        def send_prompt(text):
            return gw.call(
                "session/prompt",
                {
                    "request": {
                        "requestId": str(uuid.uuid4()),
                        "sessionId": session_id,
                        "mode": "queue",
                        "content": [{"type": "text", "text": text}],
                        "clientTimeZone": "Asia/Tokyo",
                    }
                },
            )

        if args.preset:
            # Native command via the Commands Remote (immediate execution),
            # NOT via session/prompt (which queues it as ordinary text).
            out["preset_command"] = execute_command(
                gw, session_id, "/permission " + args.preset
            )
            gw.call(
                "session/wait",
                {"request": {"sessionId": session_id, "timeoutMs": 10000}},
            )
            out["preset_applied"] = current_preset(gw, session_id)
            out["preset_requested"] = args.preset
        if getattr(args, "agent_teams", False):
            # Agent-teams mode (Jin, 2026-12-04): run the goal with a
            # multi-agent team — the session agent becomes the captain.
            # Native commands must go through commands/execute; a
            # session/prompt would only queue the text as a message.
            out["agent_teams_command"] = execute_command(
                gw, session_id, "/agent-teams " + args.task
            )
        else:
            prompt = send_prompt(args.task + GUARDRAIL)
            out["prompt"] = prompt
        # Wait in bounded server-side waits (30s each) until idle.
        # session/state has NO "status" field: it reports {active, running,
        # queue, pendingInput}. A wait returns on ANY stopping state, which
        # can be the preset command's turn ending before the task turn
        # starts, so never trust a single wait or a missing status field.
        deadline = time.time() + args.max_wait
        final_records = []
        while time.time() < deadline:
            waited = gw.call(
                "session/wait",
                {"request": {"sessionId": session_id, "timeoutMs": 30000}},
            )
            if isinstance(waited, dict) and waited.get("records"):
                final_records = waited["records"]
            state = gw.call("session/state", {"request": {"sessionId": session_id}})
            out["last_state"] = state
            running = (state or {}).get("running")
            queue = (state or {}).get("queue") or []
            pending = (state or {}).get("pendingInput") or []
            if running is False and not queue and not pending:
                # One more short wait to collect trailing records.
                waited = gw.call(
                    "session/wait",
                    {"request": {"sessionId": session_id, "timeoutMs": 5000}},
                )
                if isinstance(waited, dict) and waited.get("records"):
                    final_records = waited["records"]
                state = gw.call(
                    "session/state", {"request": {"sessionId": session_id}}
                )
                out["last_state"] = state
                if (state or {}).get("running") is False:
                    break
        else:
            out["status"] = "timeout"
            _finalize_claim(args.cwd, "timeout")
            Path(args.out).write_text(
                json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print("WROTE", args.out)
            return
        # If the loop-guard plugin hard-stopped this session (cancel without
        # resume at its intervention cap), the turn ending is NOT a genuine
        # completion. Record it as killed instead of masking it as success
        # (this masking hid the plugin's false-positive kills on 2026-12-02:
        # sessions died at turn ~3 with only their opening lines as
        # "final_texts" while the run JSON claimed "completed").
        lg_outcomes = []
        try:
            lg_dir = CONFIG.bridge_home / "loop-guard"
            for p in sorted(lg_dir.glob(session_id + "-*.json")):
                try:
                    lg_outcomes.append(
                        json.loads(p.read_text(encoding="utf-8")).get("outcome")
                    )
                except Exception:
                    pass
        except Exception:
            pass
        if lg_outcomes:
            out["loop_guard_outcomes"] = lg_outcomes
        texts, all_records = fetch_texts(gw, session_id)
        out["status"] = (
            "killed_by_loop_guard" if "stopped-at-cap" in lg_outcomes else "completed"
        )
        # POINTERS, NOT THE BODY (Agentlink Step 4). The run file used to carry
        # `final_texts` — the whole final assistant message, up to 231 KB in one
        # real file, 1.79 MB across 89 runs — because two readers extracted a
        # report path and a closing line from it. Both only ever needed
        # `texts[-1]`, so the extraction happens HERE, once, and the run file
        # keeps the two pointers plus size/provenance. Conversation truth stays
        # in DSH history; nothing downstream needs the prose.
        final_text = texts[-1] if texts and isinstance(texts[-1], str) else ""
        out["final"] = {
            "reportPath": extract_report_path(final_text),
            "closingLine": extract_closing_line(final_text),
            "chars": sum(len(text) for text in texts if isinstance(text, str)),
            "messages": len(texts),
            "sha1": hashlib.sha1(final_text.encode("utf-8")).hexdigest()[:16],
        }
        out["final_terminal"] = ("completed" if final_text.strip() else TERMINAL_MISSING_FINAL)
        out["event_count"] = len(all_records)
    except Refused as error:
        # A preflight/typed refusal after the claim was taken: say exactly why,
        # give the follow-up slot back if one was reserved, and drop the claim
        # so a launch that never ran cannot block the workspace.
        _refuse_run(error, out, args, reservation=reservation,
                    registry_path=registry_path, claim_action="release")
    except Exception as e:
        out["status"] = "failed"
        out["error"] = type(e).__name__ + ": " + str(e)
        out["traceback"] = traceback.format_exc()[-1500:]
    _finalize_claim(args.cwd, out.get("status") or "unknown")
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("WROTE", args.out)


def cmd_call(args):
    gw = Gateway()
    value = gw.call(args.method, json.loads(args.args_json))
    print(json.dumps(value, ensure_ascii=False)[:3000])


def cmd_cmd(args):
    """Create a throwaway session, run one slash command, verify, report."""
    gw = Gateway()
    created = gw.call("session/create", {"request": {"cwd": args.cwd}})
    session_id = created["sessionId"]
    result = execute_command(gw, session_id, args.line)
    gw.call("session/wait", {"request": {"sessionId": session_id, "timeoutMs": 10000}})
    print(
        json.dumps(
            {
                "session_id": session_id,
                "execute_result": result,
                "preset_after": current_preset(gw, session_id),
            },
            ensure_ascii=False,
        )[:2000]
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run")
    p_run.add_argument("--cwd", required=True)
    p_run.add_argument("--session")
    p_run.add_argument("--preset")
    p_run.add_argument("--agent-teams", action="store_true")
    p_run.add_argument("--task", required=True)
    p_run.add_argument("--out", required=True)
    p_run.add_argument("--max-wait", type=int, default=1500)
    p_run.add_argument("--task-id", default=None,
                       help="resume the SAME task in a new session (stable identity)")
    p_run.add_argument("--follow-up", action="store_true",
                       help="count this launch as a follow-up of --task-id (max %d)" % CONTINUATION_MAX)
    p_run.set_defaults(fn=cmd_run)
    p_call = sub.add_parser("call")
    p_call.add_argument("method")
    p_call.add_argument("args_json")
    p_call.set_defaults(fn=cmd_call)
    p_cmd = sub.add_parser("cmd")
    p_cmd.add_argument("--cwd", default="/tmp/dsh-test")
    p_cmd.add_argument("--line", required=True)
    p_cmd.set_defaults(fn=cmd_cmd)
    p_approvals = sub.add_parser("approvals")
    p_approvals.add_argument("--session")
    p_approvals.add_argument("--json", action="store_true")
    p_approvals.set_defaults(fn=cmd_approvals)
    p_completions = sub.add_parser("completions")
    p_completions.add_argument("--since", type=int, default=None, help="epoch ms lower bound")
    p_completions.add_argument("--limit", type=int, default=None)
    p_completions.add_argument("--notifications-dir", default=None)
    p_completions.add_argument("--runs-dir", default=None)
    p_completions.add_argument("--registry", default=None)
    p_completions.add_argument("--coordination", default=None,
                               help="coordination ledger path (default $DSH_COORDINATION_FILE)")
    p_completions.add_argument("--no-record", dest="record", action="store_false",
                               help="read only: do not advance the completion cursor")
    p_completions.set_defaults(fn=cmd_completions, record=True)
    p_run.add_argument("--registry", default=None)
    p_questions = sub.add_parser("questions")
    p_questions.add_argument("--session")
    p_questions.add_argument("--json", action="store_true")
    p_questions.set_defaults(fn=cmd_questions)
    p_answer = sub.add_parser("answer")
    p_answer.add_argument("session_id")
    p_answer.add_argument("question_id")
    p_answer.add_argument("answer")
    p_answer.add_argument("--custom", action="store_true", help="send the answer as free text even when options exist")
    p_answer.add_argument("--also", action="append", default=[], metavar="ID=ANSWER", help="answer another question of a multi-question request")
    p_answer.add_argument("--expect", default=None, metavar="PENDINGKEY",
                          help="only answer if this is still the pending item you saw")
    p_answer.add_argument("--task", default=None, metavar="TASKID",
                          help="only answer if the session still belongs to this task")
    p_answer.add_argument("--registry", default=None)
    p_answer.add_argument("--coordination", default=None,
                          help="coordination ledger path (default $DSH_COORDINATION_FILE)")
    p_answer.set_defaults(fn=cmd_answer)
    p_tasks = sub.add_parser(
        "tasks", help="taskId -> sessionId(s), follow-up budget, descendants"
    )
    p_tasks.add_argument("--task-id", default=None)
    p_tasks.add_argument("--session", default=None)
    p_tasks.add_argument("--refresh", action="store_true",
                         help="record subagent descendants from ONE session listing")
    p_tasks.add_argument("--registry", default=None)
    p_tasks.add_argument("--json", action="store_true")
    p_tasks.set_defaults(fn=cmd_tasks)
    p_pending = sub.add_parser("pending", help="every user-blocking pending in one call")
    p_pending.add_argument("--session")
    p_pending.add_argument("--json", action="store_true")
    p_pending.add_argument("--coordination", default=None,
                           help="coordination ledger path (default $DSH_COORDINATION_FILE)")
    p_pending.add_argument("--no-record", dest="record", action="store_false",
                           help="read only: do not advance the pending cursor")
    p_pending.set_defaults(fn=cmd_pending, record=True)
    p_pending_watch = sub.add_parser("pending-watch", help="stream pendings into notifications/")
    p_pending_watch.add_argument("--notifications-dir", default=None)
    p_pending_watch.add_argument("--reconnect-seconds", type=float, default=2.0)
    p_pending_watch.add_argument("--max-rounds", type=int, default=None)
    p_pending_watch.set_defaults(fn=cmd_pending_watch)
    p_wait = sub.add_parser(
        "wait",
        help="block until one session stops or needs a human (no polling)")
    p_wait.add_argument("--session", required=True,
                        help="the session to watch (id, never a cwd)")
    p_wait.add_argument("--until", default=WAIT_UNTIL_TERMINAL, choices=WAIT_MODES,
                        help="terminal: until the turn ends (default); "
                             "change: until one coarse transition")
    p_wait.add_argument("--timeout", type=float, default=600.0, metavar="SECONDS",
                        help="give up (wakeReason=timeout) after this long; default 600")
    p_wait.add_argument("--window-ms", type=int, default=WAIT_WINDOW_MS,
                        help="one blocking host wait window in ms; default "
                             + str(WAIT_WINDOW_MS))
    p_wait.add_argument("--json", action="store_true", help="the whole result document")
    p_wait.add_argument("--full", action="store_true",
                        help="compact pointers plus one line per new message")
    p_wait.add_argument("--compact", action="store_true",
                        help="the compact wire document: ids, pointers, counts")
    p_wait.set_defaults(fn=cmd_wait)
    p_approve = sub.add_parser("approve")
    p_approve.add_argument("session_id")
    p_approve.add_argument("approval_id")
    p_approve.add_argument("decision", choices=["allowed-once", "denied"])
    p_approve.add_argument("--expect", default=None, metavar="PENDINGKEY",
                           help="only answer if this is still the pending item you saw")
    p_approve.add_argument("--task", default=None, metavar="TASKID",
                           help="only answer if the session still belongs to this task")
    p_approve.add_argument("--registry", default=None)
    p_approve.add_argument("--coordination", default=None,
                           help="coordination ledger path (default $DSH_COORDINATION_FILE)")
    p_approve.set_defaults(fn=cmd_approve)
    p_claim = sub.add_parser("claim", help="show one workspace claim (read-only)")
    p_claim.add_argument("--cwd", required=True)
    p_claim.add_argument("--json", action="store_true")
    p_claim.set_defaults(fn=cmd_claim)
    p_claim_release = sub.add_parser(
        "claim-release", help="release a workspace claim (the only way one ends)"
    )
    p_claim_release.add_argument("--cwd", required=True)
    p_claim_release.add_argument("--json", action="store_true")
    p_claim_release.set_defaults(fn=cmd_claim_release)
    p_doctor = sub.add_parser(
        "doctor", help="read-only: claims with age, stale hints, ledger sizes"
    )
    p_doctor.add_argument("--json", action="store_true")
    p_doctor.add_argument(
        "--stale-hours",
        type=float,
        default=CLAIM_STALE_HOURS,
        help="flag claims older than this as stale-looking (default %(default)s)",
    )
    p_doctor.set_defaults(fn=cmd_doctor)
    p_coordination = sub.add_parser(
        "coordination",
        help="pointer-only coordination ledger + cursor (refuses unrecoverable gaps)",
    )
    p_coordination.add_argument("--since-cursor", type=int, default=0, dest="since_cursor",
                                help="only records after this cursor (default 0 = all retained)")
    p_coordination.add_argument("--stream", default=None,
                                choices=list(COORDINATION_STREAMS),
                                help="only this coordination stream")
    p_coordination.add_argument("--limit", type=int, default=None)
    p_coordination.add_argument("--json", action="store_true")
    p_coordination.add_argument("--coordination", default=None,
                                help="ledger path (default $DSH_COORDINATION_FILE)")
    p_coordination.set_defaults(fn=cmd_coordination)
    p_status = sub.add_parser(
        "status",
        help="connection state and execution state, kept separate (never conflated)",
    )
    p_status.add_argument("--session", action="append", default=[],
                          metavar="ID", help="inspect this session (repeatable)")
    p_status.add_argument("--all", action="store_true",
                          help="also report sessions with no live agent")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(fn=cmd_status)
    p_cancel = sub.add_parser(
        "cancel",
        help="cancel a running turn or queued prompts (two separate operations)",
    )
    cancel_sub = p_cancel.add_subparsers(dest="cancel_cmd", required=True)
    p_cancel_turn = cancel_sub.add_parser(
        "turn", help="stop the running turn; queued prompts are retained"
    )
    p_cancel_turn.add_argument("--session", required=True)
    p_cancel_turn.add_argument("--cwd", default=None,
                               help="workspace, to report its claim with the result")
    p_cancel_turn.add_argument("--settle-ms", type=int, default=3000,
                               help="bounded wait for the turn to close (default 3000)")
    p_cancel_turn.add_argument("--json", action="store_true")
    p_cancel_turn.set_defaults(fn=cmd_cancel)
    p_cancel_queue = cancel_sub.add_parser(
        "queue", help="remove queued prompts, one item at a time"
    )
    p_cancel_queue.add_argument("--session", required=True)
    p_cancel_queue.add_argument("--item", action="append", default=[], metavar="ID",
                                help="cancel only this queued item (repeatable)")
    p_cancel_queue.add_argument("--cwd", default=None,
                                help="workspace, to report its claim with the result")
    p_cancel_queue.add_argument("--json", action="store_true")
    p_cancel_queue.set_defaults(fn=cmd_cancel)
    ns = ap.parse_args()
    if getattr(ns, "also", None):
        also = {}
        for item in ns.also:
            if "=" not in item:
                ap.error("--also expects ID=ANSWER, got " + item)
            key, value = item.split("=", 1)
            also[key] = value
        ns.also = also
    # Handlers may return an exit code (claim-release, doctor); anything else
    # keeps the historical always-zero behaviour of the inspection commands.
    # A refusal is a typed outcome, not a crash: print the one JSON object the
    # caller switches on and exit 1, with no traceback to read past.
    try:
        result = ns.fn(ns)
    except Refused as refused:
        raise SystemExit(emit_refusal(refused))
    if isinstance(result, int):
        raise SystemExit(result)
