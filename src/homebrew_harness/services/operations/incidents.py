"""Match ongoing problems and persist each occurrence with its diagnosis."""

import json
import time
import uuid

from homebrew_harness.runtime.errors import failure_message_signature
from ..protocol import fingerprint, request_key


def _key(issue):
    return issue["code"], issue["target"]


# Counters and scheduling timestamps do not change the evidence for a diagnosis.
_TELEMETRY = {"occurrences", "next_attempt", "last_progress_at", "queue_seconds"}


def _evidence(issue):
    evidence = {key: value for key, value in issue.items() if key not in _TELEMETRY}
    if isinstance(evidence.get("message"), str):
        evidence["message"] = failure_message_signature(evidence["message"])
    return evidence


def matches_revision(incident, job):
    # Revisions still advance for telemetry. A new basis (including A→B→A)
    # or a competing result invalidates work started before that boundary.
    floor = max(incident.get("diagnosis_basis", incident["revision"]),
                incident.get("diagnosis_result_revision", 0))
    return floor <= job["revision"] <= incident["revision"]


def current(incident, request):
    """Check an operation or model job already addressed to this incident ID."""
    if incident.get("state") != "open":
        return False
    if request.get("diagnosis_basis", 0) != incident.get("diagnosis_basis", 0):
        return False
    # Only legacy IDs could have referred to an earlier occurrence. For these
    # records the creation time is the only surviving boundary after reopening.
    legacy = "incident_" + fingerprint(_key(incident["issue"]))[:32]
    return incident["id"] != legacy or request["created_at"] >= incident["created_at"]


def _diagnosis(manager, conn, incident):
    identity = incident["id"]
    basis = incident.get("diagnosis_basis", 0)
    if not basis:
        # Before atomic dispatch a crash could leave an incident without an
        # operation. Adopt the old receipt when it belongs to this occurrence.
        legacy = "op_" + request_key("service-operation", manager.runtime.id, "diagnose:" + identity)
        old = manager.store.db._get(conn, "service_operations", legacy)
        if (old and old["kind"] == "diagnose" and old["payload"]["id"] == identity
                and current(incident, old)):
            return legacy
    key = f"{identity}:{basis}" if basis else identity
    operation = "op_" + request_key("incident-diagnosis", manager.runtime.id, key)
    manager._queue(conn, operation, "diagnose", {"id": identity}, diagnosis_basis=basis)
    return operation


def _needs_diagnosis(manager, incident):
    return (manager.spec["diagnose_incidents"] and manager.runtime.maintenance
            and not incident.get("diagnosis_operation_id")
            and not incident.get("assessment") and not incident.get("error"))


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
            if value is None:
                value = {
                    "id": "incident_" + uuid.uuid4().hex,
                    "state": "open",
                    "issue": issue,
                    "created_at": time.time(),
                    "service_id": manager.runtime.id,
                    "checkpoint": owner,
                    "revision": 0,
                    "diagnosis_basis": 0,
                }
            elif value["issue"] != issue:
                revision = value["revision"] + 1
                if _evidence(value["issue"]) != _evidence(issue):
                    if "assessment" in value:
                        value["previous_assessment"] = {
                            "issue": value["issue"],
                            "assessment": value.pop("assessment"),
                            "job_id": value.pop("assessment_job_id", None),
                        }
                    value.pop("error", None)
                    value.pop("diagnosis_operation_id", None)
                    value["diagnosis_basis"] = revision
                else:
                    if "diagnosis_basis" not in value:
                        value["diagnosis_result_revision"] = value["revision"]
                    value.setdefault("diagnosis_basis", 0)
                value.update(issue=issue, updated_at=time.time(), revision=revision)
            elif not _needs_diagnosis(manager, value):
                continue

            if _needs_diagnosis(manager, value):
                value["diagnosis_operation_id"] = _diagnosis(manager, conn, value)
            db._put(conn, "service_incidents", value["id"], value)

        for value in prior.values():
            value.update(state="resolved", resolved_at=time.time(), revision=value["revision"] + 1)
            db._put(conn, "service_incidents", value["id"], value)


def sync_operation(store, conn, job):
    """Publish the job's actual outcome in the same commit, including retries."""
    identity = job.get("operation_id")
    if not identity:
        return
    op = store.get("operations", identity, conn)
    if op["kind"] != "diagnose" or op["payload"]["id"] != job["target"]:
        raise ValueError("Diagnosis operation does not match its job.")
    state = job["state"]
    result = {"job_id": job["id"], "state": state}
    for field in ("error_detail", "error_info", "waiting_job_id", "completed_at"):
        op.pop(field, None)
    op.update(result=result, revision=op["revision"] + 1, error=None)
    if state in {"completed", "stale"}:
        if state == "completed":
            result["assessment"] = job["result"]
        op.update(state="completed", completed_at=time.time())
    elif state == "failed":
        op.update(state="blocked", error=job["error"], error_detail=job.get("error_detail"),
                  error_info=job.get("error_info"))
    else:
        # Maintenance owns the retry. The operations loop must not reclaim it.
        op.update(state="running", waiting_job_id=job["id"])
    store.put(conn, "operations", op)
