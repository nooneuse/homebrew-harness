"""Bounded, replayable input batches for repository Supervisor shifts."""

import json
from itertools import chain, islice

from homebrew_harness.runtime.limits import current_limits

from .inbox import _display

# A receipt can be accepted after later messages. Keep unresolved positions
# outside the job so even a long run of pending echoes cannot fill every batch.
_PENDING = "service_supervisor_pending"
_CONTROLS = ("submit", "work_pause", "work_resume", "work_cancel", "work_retry",
             "interrupt", "work_context", "work_recovery_plan", "steer")


def _pending(section, row):
    return ((section == "service_commands" and row.get("result") is None)
            or (section == "service_events" and row.get("echo") == "pending_echo"))


def _project(offset, section, key, row):
    event = {"id": key, "position": offset}
    preview_chars = min(240, max(1, current_limits().storage_record_bytes // 32))
    if section == "service_messages":
        event.update(kind="maintainer_message", work_id=row.get("work_id"),
                     preview=_display(row["text"], preview_chars))
    elif section == "service_commands":
        result = row["result"]
        if not isinstance(result, dict):
            raise ValueError("invalid receipt")
        if result.get("accepted", False) is False:
            return None
        if result["accepted"] is not True or not isinstance(result.get("id"), str) or not result["id"].strip():
            raise ValueError("invalid accepted receipt")
        if row["method"] not in _CONTROLS:
            return None
        event.update(kind=row["method"], work_id=result["id"])
        text = row.get("arguments", {}).get("text")
        if text:
            event["preview"] = _display(text, preview_chars)
    elif section == "service_events" and not row.get("echo"):
        content = row.get("content", {})
        event.update(kind="source_event", work_id=row.get("work_id"), discussion_id=row.get("discussion_id"),
                     preview=_display(content.get("title", "") + " " + content.get("body", ""), preview_chars))
    else:
        return None
    return event


def _rows(conn, owner, after, limit, *, recent):
    # Merge three ordered (section, owner, rowid) index ranges. A single OR
    # query would sort the entire remaining history before returning one page.
    # Recent previews have no cursor to advance. Skip unresolved echoes and
    # unaccepted commands before they can displace real input from the window.
    order = "DESC" if recent else "ASC"
    fresh = conn.execute(
        f"""SELECT rowid,section,key,value FROM records
             WHERE owner=?1 AND rowid>?2 AND section='service_messages'
           UNION ALL SELECT rowid,section,key,value FROM records
             WHERE owner=?1 AND rowid>?2 AND section='service_events'
               AND coalesce(json_extract(value,'$.echo'),'') IN ('','pending_echo')
               AND (NOT ?5 OR json_extract(value,'$.echo') IS NOT 'pending_echo')
           UNION ALL SELECT rowid,section,key,value FROM records
             WHERE owner=?1 AND rowid>?2 AND section='service_commands'
               AND json_extract(value,'$.method') IN (SELECT value FROM json_each(?3))
               AND (NOT ?5 OR json_type(value,'$.result.accepted')='true')
           ORDER BY 1 {order} LIMIT ?4""", (owner, after, json.dumps(_CONTROLS), limit, recent))
    if recent:
        return fresh
    # Read resolved holes first. Unresolved ones stay indexed for a later poll.
    late = conn.execute(
        """SELECT r.rowid,r.section,r.key,r.value FROM records p
           JOIN records r ON r.rowid=json_extract(p.value,'$.position') AND r.owner=p.owner
           WHERE p.section=? AND p.owner=? AND (
             (r.section='service_commands' AND json_extract(r.value,'$.result') IS NOT NULL) OR
             (r.section='service_events' AND json_extract(r.value,'$.echo') IS NOT 'pending_echo'))
           ORDER BY p.rowid LIMIT ?""", (_PENDING, owner, limit))
    return islice(chain(late, fresh), limit)


def batch(conn, store, state, *, preview_window=None):
    limits = current_limits()
    limit = min(100, limits.service_page_rows)
    # Leave space for the overview, model checkpoints and the eventual result.
    budget = min(64 * 1024, limits.storage_record_bytes // 4)
    recent = preview_window == "recent"
    after = 0 if recent else state.get("scanned", state["position"])
    data = {"events": [], "through": after, "defer": [], "settled": []}
    # Only previews need the extra row to distinguish a full page from truncation.
    size_limit = limit + 1 if preview_window else limit
    rows = _rows(conn, "service:" + store.id, after, size_limit, recent=recent)
    truncated = False
    for index, (offset, section, key, raw) in enumerate(rows):
        if index == limit:
            truncated = True
            break
        row = json.loads(raw)
        if isinstance(row, dict) and _pending(section, row):
            data["defer"].append(offset)
        else:
            try:
                event = _project(offset, section, key, row)
                if event:
                    size = len(json.dumps(event, ensure_ascii=False).encode()) + 2
                    if size > budget:
                        truncated = True
                        if data["events"]:
                            break
                        raise ValueError("oversize input reference")
            except (AttributeError, KeyError, TypeError, ValueError):
                # Remember the source reference, never the malformed payload.
                data["last_invalid_event"] = {"position": offset, "section": section, "id": key}
                event = None
            if event:
                data["events"].append(event)
                budget -= size
            if offset <= after:
                data["settled"].append(offset)
        data["through"] = max(data["through"], offset)
    if recent:
        data["events"].reverse()
    if preview_window:
        data.update(event_window=preview_window, events_truncated=truncated)
    return data


def matches(conn, store, events):
    # Compare the exact frozen inputs. Appends and newly resolved holes belong
    # to a later shift, even when their rowids precede this batch's last row.
    if not events:
        return True
    offsets = [event["position"] for event in events]
    rows = conn.execute(
        """SELECT rowid,section,key,value FROM records WHERE owner=?
           AND rowid IN (SELECT value FROM json_each(?))""",
        ("service:" + store.id, json.dumps(offsets)))
    expected = {event["position"]: event for event in events}
    for offset, section, key, raw in rows:
        try:
            if _project(offset, section, key, json.loads(raw)) != expected.pop(offset):
                return False
        except (AttributeError, KeyError, TypeError, ValueError):
            return False
    return not expected


def commit(conn, store, state, data):
    # Earlier B1 snapshots stored unresolved offsets inline.
    for offset in chain(state.pop("pending", ()), data["defer"]):
        store.db._put(conn, _PENDING, f"{store.id}:{offset}",
                      {"checkpoint": "service:" + store.id, "position": offset})
    for offset in data["settled"]:
        conn.execute("DELETE FROM records WHERE section=? AND key=?", (_PENDING, f"{store.id}:{offset}"))
    state["scanned"] = data["through"]
    for event in data["events"]:
        state["position"] = max(state["position"], event["position"])
