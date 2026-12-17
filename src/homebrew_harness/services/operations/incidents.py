"""Match ongoing problems and persist each occurrence with its diagnosis."""

import json
import time
import uuid

from ..protocol import fingerprint, request_key


def _key(issue):
    return issue["code"], issue["target"]


def current(incident, request):
    """Check an operation or model job already addressed to this incident ID."""
    if incident.get("state") != "open":
        return False
    # Only legacy IDs could have referred to an earlier occurrence. For these
    # records the creation time is the only surviving boundary after reopening.
    legacy = "incident_" + fingerprint(_key(incident["issue"]))[:32]
    return incident["id"] != legacy or request["created_at"] >= incident["created_at"]


def _diagnosis(manager, conn, incident, *, existing):
    if not manager.spec["diagnose_incidents"] or not manager.runtime.maintenance:
        return None
    identity = incident["id"]
    if existing:
        # Before atomic dispatch a crash could leave an incident without an
        # operation. Adopt the old receipt when it belongs to this occurrence.
        legacy = "op_" + request_key("service-operation", manager.runtime.id, "diagnose:" + identity)
        old = manager.store.db._get(conn, "service_operations", legacy)
        if (old and old["kind"] == "diagnose" and old["payload"]["id"] == identity
                and current(incident, old)):
            return legacy
        if incident.get("assessment") or incident.get("error"):
            return None
    operation = "op_" + request_key("incident-diagnosis", manager.runtime.id, identity)
    manager._queue(conn, operation, "diagnose", {"id": identity})
    return operation


def record(manager, issues):
    """Match by problem only while open. A recurrence gets its own durable ID."""
    active = {_key(issue): issue for issue in issues}
    db = manager.store.db
    owner = "service:" + manager.runtime.id
    with db.write() as conn:
        meta = manager.store.guard(conn, manager.runtime.header)
        if meta["state"] in {"stopping", "stopped"}:
            return
        prior = {}
        for (raw,) in conn.execute(
            "SELECT value FROM records WHERE section='service_incidents' AND owner=? "
            "AND json_extract(value,'$.state')='open'",
            (owner,),
        ):
            row = json.loads(raw)
            prior[_key(row["issue"])] = row

        for key, issue in active.items():
            value = prior.pop(key, None)
            existing = value is not None
            if value is None:
                value = {
                    "id": "incident_" + uuid.uuid4().hex,
                    "state": "open",
                    "issue": issue,
                    "created_at": time.time(),
                    "service_id": manager.runtime.id,
                    "checkpoint": owner,
                    "revision": 0,
                }
            elif value["issue"] != issue:
                value.update(issue=issue, updated_at=time.time(), revision=value["revision"] + 1)
            elif "diagnosis_operation_id" in value:
                continue

            if "diagnosis_operation_id" not in value:
                value["diagnosis_operation_id"] = _diagnosis(manager, conn, value, existing=existing)
            db._put(conn, "service_incidents", value["id"], value)

        for value in prior.values():
            value.update(state="resolved", resolved_at=time.time(), revision=value["revision"] + 1)
            db._put(conn, "service_incidents", value["id"], value)
