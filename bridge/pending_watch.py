import json, os, sys
# gw.py lives next to this helper; the explicit insert keeps the script runnable
# from any cwd, which is how the supervisor and cron-style callers invoke it.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gw import Gateway, question_frames, open_event_stream, _question_key, _question_items

def items_of(value):
    if isinstance(value, dict):
        for k in ("sessions", "items", "list", "results"):
            if isinstance(value.get(k), list):
                return value[k]
        return [value]
    if isinstance(value, list):
        return value
    return []

def question_rows(gw):
    """Live `user-questions/request` frames, as their own pending kind.

    Approvals and questions share the forwarded-event mux but nothing else:
    `gw.py approvals` never saw a question, which is why the 2026-12-05
    incident reported "no pending approvals" while a question blocked the turn.
    Question rows carry `"kind": "question"`; approval rows are left exactly as
    they were, so an existing reader keeps working and can tell the two apart by
    the presence of that key.
    """
    stream, stream_id, _client_id, frames = open_event_stream(gw)
    try:
        pending = question_frames(frames)
    finally:
        stream.close(stream_id)
    rows = []
    for frame in pending:
        request = frame.get("request") or {}
        wait = request.get("wait") or {}
        questions = _question_items(request)
        primary = questions[0] if questions else {}
        rows.append({
            "kind": "question",
            "sessionId": frame.get("agentId"),
            "questionId": _question_key(frame),
            "callId": wait.get("callId"),
            "eventId": frame.get("eventId"),
            "timed": bool(wait.get("timed")),
            "questionTitle": primary.get("header") or primary.get("question") or "",
            "question": primary.get("question") or "",
            "options": [o.get("label") for o in primary.get("options") or []],
            "count": len(questions),
        })
    return rows

def main():
    gw = Gateway()
    lst = gw.call("session/list", {"_request": {}})
    sessions = items_of(lst)
    out = []
    for s in sessions[:40]:
        if not isinstance(s, dict):
            continue
        sid = s.get("sessionId") or s.get("id")
        if not sid:
            continue
        try:
            st = gw.call("session/state", {"request": {"sessionId": sid}})
        except Exception:
            continue
        if not isinstance(st, dict):
            continue
        pending = st.get("pendingInput") or []
        if pending:
            values = (s.get("projections") or {}).get("values") or {}
            out.append({
                "sessionId": sid,
                "title": s.get("title") or s.get("name") or values.get("title") or "",
                "cwd": s.get("cwd") or values.get("workingDirectory") or "",
                "active": st.get("active"),
                "running": st.get("running"),
                "pending": pending,
            })
    out.extend(question_rows(gw))
    print(json.dumps(out, ensure_ascii=False))

main()
