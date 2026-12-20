"""Deterministic liveness, execution readiness and progress facts; no model calls."""

from contextlib import nullcontext
import json
import shutil
import time


def snapshot(runtime, *, connection=None, observed_decisions=None, native_sample=None):
    from ..communication.health import progress

    def reading():
        return nullcontext(connection) if connection is not None else runtime.store.db.connection()

    meta = (runtime.store.get(runtime.id) if connection is None else
            runtime.store.db._get(connection, "service_meta", runtime.id))
    now = time.time()
    counts = {}
    maintenance = runtime.maintenance
    communication = getattr(maintenance, "communication", None)
    delivery = maintenance.delivery if maintenance else None
    with reading() as conn:
        # Counts, publication actions and discussions must describe one snapshot.
        if connection is None:
            conn.execute("BEGIN")
        for section in (
            "service_work",
            "service_decisions",
            "service_actions",
            "service_changesets",
            "service_jobs_model",
            "service_communication_actions",
            "service_discussions",
            "service_review_operations",
        ):
            counts[section] = {
                state: n
                for state, n in conn.execute(
                    "SELECT json_extract(value,'$.state'),count(*) FROM records WHERE section=? AND owner=? GROUP BY json_extract(value,'$.state')",
                    (section, "service:" + runtime.id),
                )
            }
        communication_progress, blockers = progress(conn, runtime.id, now, communication)
        sources = [
            {**json.loads(r[1]), "id": r[0]}
            for r in conn.execute(
                "SELECT key,value FROM records WHERE section='service_sources' AND owner=?",
                ("service:" + runtime.id,),
            )
        ]
        handoff_failures = conn.execute(
            "SELECT key,json_extract(value,'$.handoff_failure') FROM records "
            "WHERE section='service_work' AND owner=? AND json_extract(value,'$.state')='review' "
            "AND json_extract(value,'$.handoff_failure.revision')=json_extract(value,'$.revision')",
            ("service:" + runtime.id,),
        ).fetchall()
        # A Work can retain its previous candidate while a replacement is prepared.
        delivery_blockers = []
        for raw, work in conn.execute(
            "SELECT candidate.value,work.value FROM records AS candidate JOIN records AS work "
            "ON work.section='service_work' AND work.owner=candidate.owner "
            "AND work.key=json_extract(candidate.value,'$.work_id') "
            "AND json_extract(work.value,'$.changeset_id')=candidate.key "
            "AND json_extract(work.value,'$.state')='review' "
            "WHERE candidate.section='service_changesets' AND candidate.owner=? "
            "AND (json_extract(candidate.value,'$.state') IN ('failed','quality_failed','blocked','verification_blocked','repair_waiting','repair_waiting_authority','publication_denied','publication_attention','publication_failed') "
            "OR json_extract(candidate.value,'$.error')='delivery_action_denied')",
            ("service:" + runtime.id,)):
            row = json.loads(raw)
            if delivery and delivery.store.inactive_reason(row, json.loads(work)) is None:
                delivery_blockers.append(row)

    free = shutil.disk_usage(runtime.store.root).free
    from homebrew_harness.services.request_views import summary
    decisions = summary(maintenance, connection=connection, observed=observed_decisions) if maintenance else {"actionable": 0, "unavailable": 0, "unavailable_examples": [], "oldest_actionable": None}
    pending = decisions["oldest_actionable"]
    if native_sample is None:
        unavailable = []
        native, _ = runtime.native_requests(unavailable=unavailable)
    else:
        native, unavailable = native_sample
    native_pending = any(r["state"] == "pending" and
                         (r.get("expires_at") is None or r["expires_at"] > now)
                         for r in native)
    issues = [{"code": "native_requests_unavailable", "target": identity}
              for identity in unavailable]
    for identity, raw in handoff_failures:
        failure = json.loads(raw)
        issues.append({"code": "handoff_failed", "target": identity,
                       "message": failure["error_detail"], "next_attempt": failure["next_attempt"],
                       "occurrences": failure["occurrences"]})
    for row in delivery_blockers:
        denial = None
        if row.get("denied_request_id") and row.get("error") == "delivery_action_denied":
            with reading() as conn:
                value = conn.execute(
                    "SELECT value FROM records WHERE section='approval_reviews' AND owner=? "
                    "AND json_extract(value,'$.request_id')=? AND json_extract(value,'$.state')='denied' "
                    "ORDER BY rowid DESC LIMIT 1", ("service:" + runtime.id, row["denied_request_id"])).fetchone()
                denial = (json.loads(value[0]).get("verdict") or {}).get("reason") if value else None
        issues.append({"code": "delivery_blocked", "target": row["work_id"],
                       "changeset_id": row["id"], "state": row["state"],
                       "message": denial or row.get("error_detail") or row.get("error") or (row.get("ci_diagnosis") or {}).get("reason") or "Delivery awaits a current repair decision.",
                       "reason_code": (row.get("error_info") or {}).get("code"),
                       "reasoning_job_id": row.get("reasoning_job_id"),
                       "action_id": row.get("denied_action_id"), "request_id": row.get("denied_request_id"),
                       "diagnostic_ref": {"record": "changesets", "id": row["id"]}})
    active_faults = {k: v for k, v in meta.get("runtime_failures", {}).items() if not v.get("resolved_at")}
    age = now - (meta["heartbeat_at"] or meta["created_at"])
    if age > runtime.spec.operations["stale_seconds"]:
        issues.append({"code": "heartbeat_stale", "target": runtime.id})
    if free < runtime.spec.operations["min_free_bytes"]:
        issues.append({"code": "storage_space_low", "target": runtime.id})
    phase = meta.get("operations_phase", "active")
    if phase == "active":
        if maintenance and maintenance.agent:
            for model in maintenance.agent.model_control.view():
                if model["blocked"]:
                    issues.append(
                        {"code": "model_connection_blocked", "target": model["profile"]}
                    )
        if (maintenance and maintenance.poll_finished.is_set() and not maintenance.stop.is_set()
                and meta["state"] not in {"stopping", "stopped"} and "inbox:loop" not in active_faults):
            issues.append({"code": "source_poller_stopped", "target": runtime.id})
        for name, worker in (
            ("maintenance", maintenance),
            ("delivery", delivery),
            ("communication", communication),
        ):
            if worker and (worker.error or worker.finished.is_set()) and name + ":loop" not in active_faults:
                issues.append({"code": name + "_stopped", "target": runtime.id})
    for row in sources:
        if row.get("error"):
            issues.append({"code": "source_failed", "target": row["id"]})
    with reading() as conn:
        sync_count = conn.execute(
            "SELECT count(*) FROM records WHERE section='service_work' AND owner=? AND json_extract(value,'$.workspace_sync.state') IN ('pending','conflict')",
            ("service:" + runtime.id,),
        ).fetchone()[0]
    if sync_count:
        issues.append(
            {"code": "workspace_synchronization_pending", "target": runtime.id}
        )
    if runtime.operations.error and "operations:loop" not in active_faults:
        issues.append({"code": "operations_stopped", "target": runtime.id})
    unknown = counts["service_actions"].get("unknown", 0) + counts[
        "service_actions"
    ].get("started", 0)
    if unknown:
        issues.append({"code": "delivery_inspection_required", "target": runtime.id})
    blocked = communication_progress["blocked"]
    for item in blockers:
        code = {"unknown": "communication_inspection_required", "failed": "communication_failed",
                "blocked": "discussion_blocked"}[item["state"]]
        issues.append({"code": code, "target": item.get("action_id", item["discussion_id"]), **item})
    unknown += counts["service_communication_actions"].get("unknown", 0)
    for key, fault in active_faults.items():
        issues.append({"code": "runtime_failed", "target": key,
                       "message": fault.get("error_detail"), "diagnostic_ref": {"query": "snapshot", "field": "runtime_failures", "key": key}})
    pending_fault = getattr(runtime, "unpersisted_failure", None)
    if pending_fault:
        issues.append({"code": "runtime_failure_not_persisted", "target": runtime.id, "message": pending_fault["error_detail"]})
    if meta.get("error"):
        issues.append({"code": meta["error"], "target": runtime.id})
    live = runtime.leases.held("service") and not runtime.finished.is_set()
    ready = live and meta["state"] == "running" and phase == "active" and not issues
    return {
        "service_id": runtime.id,
        "observed_at": now,
        "live": live,
        "ready": ready,
        "state": meta["state"],
        "operations_phase": phase,
        "heartbeat_age_seconds": max(0, age),
        "counts": counts,
        "communication": communication_progress,
        "disk_free_bytes": free,
        "pending_decision_age_seconds": max(0, now - pending) if pending else None,
        "unknown_actions": unknown,
        "workspace_sync_pending": sync_count,
        "sources": [
            {
                **{k: r.get(k) for k in ("id", "next_poll", "last_success", "attempts", "error")},
                "reason": (r.get("error_detail") or "")[:500],
                "diagnostic_ref": {"record": "sources", "id": r["id"]} if r.get("error") else None
            }
            for r in sources
        ],
        "issues": issues,
        "waiting_for_operator": bool(native_pending or decisions["actionable"] or blocked["count"]
                                     or communication_progress["waiting_operator"]["count"] or any(
            row["state"] == "publication_attention" or row.get("error") == "delivery_action_denied"
            for row in delivery_blockers)),
        "decisions": decisions,
        "active_work": meta.get("active_work"),
        "active_run": meta.get("active_run"),
        "active_works": meta.get("active_works", []),
    }


def page(runtime, *, cursor=0, limit=20, expected_version=None):
    """Page the public issue list. Observers and safety checks use snapshot()."""
    from homebrew_harness.runtime.limits import current_limits
    from ..protocol import fingerprint, response_size

    if (type(cursor) is not int or cursor < 0
            or type(limit) is not int or not 1 <= limit <= 100):
        raise ValueError("Invalid health issue page.")
    result = snapshot(runtime)
    issues = result.pop("issues")
    version = fingerprint(issues)
    if expected_version is not None and expected_version != version:
        raise ValueError("Health issues changed between pages; restart at cursor 0.")
    if cursor > len(issues):
        raise ValueError("Health issue cursor exceeds the list.")
    result.update(issue_count=len(issues), issues_version=version, issues=[],
                  issues_truncated=False, next_cursor=len(issues))
    budget = current_limits().control_frame_bytes
    # Reserve room for either the longest cursor or null and a non-empty page.
    def available():
        return budget - response_size(runtime.id, result) - 4

    def size(item):
        return len(json.dumps(item, ensure_ascii=False, allow_nan=False).encode())

    if available() < (size(issues[cursor]) if cursor < len(issues) else 0):
        # Keep group totals and global readiness even on small control frames.
        for group in result["communication"].values():
            group["examples"] = []
        result["source_count"] = len(result["sources"])
        result["sources"] = []
        result["summary_truncated"] = True

    remaining = available()
    for issue in issues[cursor:cursor + limit]:
        required = size(issue) + (2 if result["issues"] else 0)
        if required > remaining:
            if not result["issues"]:
                raise ValueError("A single health issue exceeds the control frame limit.")
            break
        result["issues"].append(issue)
        remaining -= required
    end = cursor + len(result["issues"])
    result["next_cursor"] = end if end < len(issues) else None
    result["issues_truncated"] = len(result["issues"]) < len(issues)
    return result
