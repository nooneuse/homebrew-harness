"""Bounded, read-only repository views for operators and supervisors."""

import json
from itertools import islice

from homebrew_harness.runtime.limits import current_limits, expired

from .inbox import _display
from .operations import health, incidents
from .protocol import fingerprint, response_size
from .store import RecordUnavailable

SECTIONS = ("blockers", "decisions", "work", "deliveries", "discussions", "changes")
HISTORY_LIMIT = 100
UNAVAILABLE = ("delivery_unavailable", "progress_unavailable", "recovery_unavailable")


def _fields(row, *keys):
    return {k: row[k] for k in keys if row.get(k) is not None}


def _subject(value):
    return {k: _display(v, 120) if isinstance(v, str) else v
            for k, v in _fields(value or {}, "kind", "number", "project", "provider", "instance", "id").items()
            if isinstance(v, (str, int))}


def _decisions(runtime, observed, native, by_run, now, *, refs=False):
    review = runtime.approval_review
    for raw, view, reason in observed:
        item = _fields(raw, "id", "kind", "revision", "work_id", "changeset_id", "discussion_id",
                       "action_id", "expires_at")
        if reason:
            yield dict(item, state="expired" if reason == "expired" else "unavailable",
                       reason=reason, waiting_on="unknown")
            continue
        if refs:
            item["ref"] = view["ref"]
        delegated = review.config.mode == "auto_review" and review.delegated(view)
        text = view.get("question") or view.get("reason") or view["arguments"].get("plan")
        yield dict(item, state="pending", waiting_on="runtime" if delegated else "maintainer",
                   preview=_display(text or "", 200))
    for view in native:
        if view["state"] not in {"pending", "expired"}:
            continue
        ref = view["ref"]
        run_id = ref["target"]["id"]
        stale = view["state"] == "expired" or expired(view.get("expires_at"), now)
        yield dict(_fields(ref, "id", "revision"), **({"ref": ref} if refs else {}), kind=view["kind"], run_id=run_id,
                   work_id=by_run[run_id]["id"], expires_at=view.get("expires_at"),
                   state="expired" if stale else "pending", waiting_on="unknown" if stale else "maintainer",
                   preview=_display(view.get("question") or view.get("reason") or "", 200))


def _delivery_wait(row):
    error = row.get("error")
    if error == "baseline_ci_integration_pending" or row["state"] == "ci_waiting":
        return "external_ci"
    if error in {"native_merge_policy_unverified", "platform_merge_waiting"}:
        return "unknown"
    if error == "delivery_action_denied":
        return "maintainer"
    if row["state"] == "review_waiting":
        return "runtime" if error == "pr_feedback_pending" else "reviewer"
    if row["state"] in {"blocked", "failed", "quality_failed", "verification_blocked",
                        "publication_failed", "superseded", "closed_unmerged", "repair_waiting",
                        "repair_waiting_authority", "publication_attention", "publication_denied"}:
        return "unknown"
    return "runtime"


def _recovery(runtime, conn, work, item):
    from .job_contracts import work_context

    request = work.get("recovery_request")
    if not runtime.maintenance or not request or work.get("cancel_requested") or not work.get("pause_requested"):
        return {}
    store = runtime.maintenance.store
    if item.get("progress_unavailable"):
        return {"recovery_unavailable": True}
    try:
        job = store.get("jobs", request.get("job_id"), conn)
        if job["kind"] != "recovery_plan" or job["target"] != work["id"]:
            return {"recovery_unavailable": True}
        if (job["revision"] != work["requirements_revision"] or job["state"] == "stale"
                or job["input"]["basis"] != fingerprint(work_context(store, work, conn))):
            return {}
    except RecordUnavailable:
        # The recovery basis also references accepted requirements and progress.
        return {"recovery_unavailable": True}
    return {"recovery_job_id": job["id"], "recovery_state": job["state"]}


def _planning_eligible(runtime, conn, work, item, run, unavailable):
    from .supervisor_coordination import recovery_run

    if (not work.get("pause_requested") or work.get("cancel_requested")
            or item.get("recovery_job_id") or item.get("recovery_unavailable")
            or item.get("progress_unavailable") or work["id"] in unavailable):
        return False
    try:
        # A new request will need these records to build its planning context.
        if work.get("requirements_id"):
            runtime.maintenance.store.get("requirements", work["requirements_id"], conn)
        if not work.get("run_id"):
            return True
        # Only in-progress runs are sampled for native inbox requests.
        native = run or recovery_run(runtime, work)
        return bool(native.get("cleanup_complete"))
    except RecordUnavailable:
        item["recovery_unavailable"] = True
        return False


def _delivery(store, conn, work, item, waits):
    try:
        row = store.get("changesets", work["changeset_id"], conn)
    except RecordUnavailable:
        row = None
    reason = store.inactive_reason(row, work)
    if reason:
        if reason == "unavailable":
            item["delivery_unavailable"] = True
        elif reason not in {"requirements_changed", "handoff_changed"}:
            item["delivery_inactive_reason"] = reason
        return None
    item["changeset_id"] = row["id"]
    candidate = _fields(row, "id", "work_id", "revision", "state", "requirements_revision")
    if row.get("error"):
        candidate["reason"] = _display(row["error"], 100)
    if (row.get("candidate") or {}).get("commit"):
        candidate["commit"] = row["candidate"]["commit"]
    if row.get("change_request"):
        candidate["change_request"] = _subject(row["change_request"])
    candidate["waiting_on"] = waits.get(row["id"], _delivery_wait(row))
    return candidate


def _work(runtime, conn, rows, runs, unavailable, waits, groups, *, coordinating=False):
    from . import supervisor_coordination as coordination
    from .work_progress import matches

    delivery = runtime.maintenance and runtime.maintenance.delivery
    for work in rows("work", "json_extract(value,'$.state') NOT IN "
                     "('completed','rejected','cancelled','delivered','merged')"):
        wid, state = work["id"], work["state"]
        item = _fields(work, "id", "state", "revision", "requirements_revision", "run_id", "requirements_id", "priority")
        for flag in ("pause_requested", "cancel_requested"):
            if work.get(flag):
                item[flag] = True
        if work.get("progress_ref") and runtime.maintenance:
            try:
                progress = runtime.maintenance.store.get("work_progress", work["progress_ref"], conn)
            except RecordUnavailable:
                progress = None
            if not progress or progress.get("work_id") != wid:
                item["progress_unavailable"] = True
            elif matches(work, progress):
                item["progress_ref"] = work["progress_ref"]
        item.update(_recovery(runtime, conn, work, item))
        if work.get("subject"):
            item["subject"] = _subject(work["subject"])
        run = runs.get(work.get("run_id"), {})
        if run:
            item["run_state"] = run["status"]
        wait = "unknown" if state in {"deferred", "failed", "needs_info", "proposed"} else "runtime"
        if work.get("changeset_id") and delivery:
            candidate = _delivery(delivery.store, conn, work, item, waits)
            if candidate:
                groups["deliveries"].append(candidate)
                wait = candidate["waiting_on"]
            elif item.get("delivery_inactive_reason"):
                wait = "unknown"
        code = None
        if state == "new" and work.get("error") == "triage_failed":
            code, wait = "triage_failed", "unknown"
        if state == "failed" or run.get("status") == "blocked":
            code = "work_failed" if state == "failed" else "run_blocked"
            wait = "unknown"
        # A decision cannot resume paused work or replace missing evidence.
        wait = waits.get(wid, wait)
        if work.get("pause_requested") or run.get("status") == "paused":
            code = code or "work_paused"
            wait = "runtime" if item.get("recovery_state") in {"queued", "running"} else "maintainer"
        if coordinating or coordination.enabled(runtime):
            directive = coordination.directive(runtime, conn, work)
            if directive:
                item["directive"] = directive
                if not coordinating and directive["kind"] == "defer":
                    wait = "supervisor"
            if coordinating:
                if work.get("pause_requested") or state == "approved":
                    item["work_revision"] = work["revision"]
                item["start_eligible"] = coordination.eligible(runtime.maintenance.store, work)
                item["planning_eligible"] = _planning_eligible(runtime, conn, work, item, run, unavailable)
                plan = work.get("recovery_plan") or {}
                if (item.get("recovery_state") == "completed"
                        and plan.get("job_id") == item.get("recovery_job_id")):
                    item["recovery_preview"] = _display(plan.get("text", ""), 400)
                item["preview"] = _display(work.get("prompt") or "", 240)
                item["write_paths"] = [_display(p, 120) for p in (work.get("run_spec") or {}).get("write_paths", [])[:8]]
        if wid in unavailable or any(item.get(key) for key in UNAVAILABLE):
            wait = "unknown"
        item["waiting_on"] = wait
        if code:
            blocker = (run.get("model_blocker") or {}) if code == "run_blocked" else {}
            groups["blockers"].append(dict(
                code=code, target=wid, work_id=wid, waiting_on=item["waiting_on"],
                message=_display(blocker.get("reason") or work.get("error_detail") or work.get("error") or "", 200),
                **_fields(item, "revision", "run_id", "progress_ref", "recovery_job_id", "recovery_state",
                          *UNAVAILABLE)))
        groups["work"].append(item)


def _blockers(rows, snapshot, groups, *, coordinating=False):
    opened = {(r["issue"]["code"], r["issue"]["target"]): r
              for r in rows("incidents", "json_extract(value,'$.state')='open'")}
    # Manual requests live only in the operations queue. Match their occurrence
    # and basis just as the worker does, including retries owned by maintenance.
    unlinked = {r["id"]: r for r in opened.values() if not r.get("diagnosis_operation_id")}
    if unlinked:
        for op in rows("operations", "json_extract(value,'$.kind')='diagnose' AND "
                       "json_extract(value,'$.state') IN ('queued','running')"):
            incident = unlinked.get(op["payload"]["id"])
            if incident and incidents.current(incident, op):
                incident["diagnosis_operation_id"] = op["id"]
                del unlinked[incident["id"]]
    candidates = {r["id"]: r["waiting_on"] for r in groups["deliveries"]}
    sources = {s["id"]: s["reason"] for s in snapshot["sources"]}
    for issue in snapshot["issues"]:
        code, target = issue["code"], issue["target"]
        item = _fields(issue, "code", "target", "state", "changeset_id", "job_id", "reasoning_job_id",
                       "action_id", "request_id", "discussion_id", "operation", "reason_code", "next_attempt")
        if code in {"delivery_blocked", "handoff_failed", "native_requests_unavailable"}:
            item["work_id"] = target
        message = sources.get(target) if code == "source_failed" else issue.get("message")
        if message:
            item["message"] = _display(message, 200)
        match = opened.get((code, target))
        if match and incidents._evidence(match["issue"]) == incidents._evidence(issue):
            item.update(incident_id=match["id"], incident_revision=match["revision"],
                        **({"diagnosis_basis": match.get("diagnosis_basis", 0)} if coordinating else {}),
                        **_fields(match, "diagnosis_operation_id", "assessment_job_id"))
            if coordinating and match.get("assessment"):
                item["diagnosis_preview"] = _display(match["assessment"].get("text", ""), 400)
            if match.get("error"):
                item["diagnosis_error"] = _display(match["error"], 100)
        item["waiting_on"] = candidates.get(issue.get("changeset_id"), "unknown")
        if code == "handoff_failed" and issue.get("next_attempt"):
            item["waiting_on"] = "runtime"
        if code == "workspace_synchronization_pending":
            for work in rows("work", "json_extract(value,'$.workspace_sync.state') IN ('pending','conflict')"):
                yield dict(item, work_id=work["id"], state=work["workspace_sync"]["state"])
        elif code == "delivery_inspection_required":
            for action in rows("actions", "json_extract(value,'$.state') IN ('started','unknown')"):
                yield dict(item, action_id=action["id"], **_fields(action, "state", "changeset_id", "work_id"))
        else:
            yield item
    for op in rows("operations", "json_extract(value,'$.state')='blocked'"):
        # Diagnosis failures belong to one evidence basis only.
        if op["kind"] == "diagnose":
            continue
        yield dict(code="operation_blocked", target=op["id"], waiting_on="unknown", **_fields(op, "revision", "kind"),
                   message=_display(op.get("error_detail") or op.get("error") or "", 200))


def _changes(conn, owner):
    # Receipts cover controls that do not produce a maintenance activity. Never
    # return the original command arguments, event bodies or report snapshots.
    for section, key, raw in conn.execute(
        """SELECT section,key,value FROM records WHERE owner=? AND (
             section IN ('service_activity','service_events') OR
             (section='service_commands' AND json_extract(value,'$.result.accepted')=1
              AND json_extract(value,'$.method') IN ('submit','work_pause','work_resume','work_cancel','work_retry')))
           ORDER BY rowid DESC LIMIT ?""", (owner, HISTORY_LIMIT + 1)):
        row = json.loads(raw)
        if section == "service_commands":
            yield dict(id=key, kind=row["method"], work_id=row["result"]["id"])
        elif section == "service_events":
            yield dict(id=key, kind="event", **_fields(row, "discussion_id", "sequence", "work_id"))
        else:
            detail = row["snapshot"]
            item = _fields(detail, "state", "revision", "discussion_id", "action_id", "service_state",
                           "job_id", "changeset_id", "progress_ref")
            if detail.get("id") and detail.get("requirements_revision") is not None:
                item["work_id"] = detail["id"]
            yield dict(item, id=key, kind="activity", sequence=row["sequence"], created_at=row["created_at"])


def _snapshot(runtime, conn, *, include_history=True, dry_run=False):
    owner = "service:" + runtime.id

    def rows(kind, condition="1"):
        # Conditions are internal constants. No user input is interpolated.
        for raw, in conn.execute("SELECT value FROM records WHERE owner=? AND section=? AND "
                                 + condition + " ORDER BY rowid", (owner, "service_" + kind)):
            yield json.loads(raw)

    meta = runtime.store.db._get(conn, "service_meta", runtime.id)
    unavailable, runs, observed = [], {}, []
    active = runtime.store.active_works(runtime.id, connection=conn)
    native, by_run = runtime.native_requests(active_works=active, run_states=runs, unavailable=unavailable)
    facts = health.snapshot(runtime, connection=conn, observed_decisions=observed,
                            native_sample=(native, unavailable))
    groups = {name: [] for name in SECTIONS}
    from .supervisor_coordination import enabled
    coordinating = not include_history and (dry_run or enabled(runtime))
    groups["decisions"] = list(_decisions(runtime, observed, native, by_run, facts["observed_at"], refs=coordinating))
    waits = {}
    for item in groups["decisions"]:
        if item["state"] == "pending":
            for key in ("work_id", "changeset_id", "discussion_id"):
                if item.get(key) and waits.get(item[key]) != "maintainer":
                    waits[item[key]] = item["waiting_on"]
    for row in rows("discussions", "json_extract(value,'$.state') NOT IN ('closed','resolved','ignored','settled')"):
        item = _fields(row, "id", "state", "revision", "seq", "work_id", "input_revision")
        wait = {"waiting_participant": "participant", "waiting_operator": "maintainer",
                "paused": "maintainer", "blocked": "unknown"}.get(row["state"], "runtime")
        if row["state"] != "paused":
            wait = waits.get(row["id"], wait)
        item.update(subject=_subject(row["subject"]), waiting_on=wait)
        groups["discussions"].append(item)
    _work(runtime, conn, rows, runs, set(unavailable), waits, groups, coordinating=coordinating)
    groups["blockers"].extend(_blockers(rows, facts, groups, coordinating=coordinating))
    changes = list(_changes(conn, owner)) if include_history else []
    groups["changes"] = changes[:HISTORY_LIMIT]
    header = _fields(facts, "service_id", "state", "operations_phase", "live", "ready")
    header.update(generation=meta["generation"], scope=meta["scope"], history_has_more=len(changes) > HISTORY_LIMIT,
                  counts={k: len(v) for k, v in groups.items()})
    return header, groups, facts["observed_at"]


def page(runtime, *, section="all", cursor=0, limit=20, expected_version=None):
    if (section not in ("all", *SECTIONS) or type(cursor) is not int or cursor < 0
            or type(limit) is not int or not 1 <= limit <= 100):
        raise ValueError("Invalid overview section or page bounds.")
    if cursor and expected_version is None:
        raise ValueError("Pass the first overview page's version to continue.")
    with runtime.store.db.connection() as conn:
        conn.execute("BEGIN")
        header, groups, now = _snapshot(runtime, conn)
    version = fingerprint([header, groups])
    if expected_version is not None and expected_version != version:
        raise ValueError("Repository overview changed between pages; restart at cursor 0.")
    selected = SECTIONS if section == "all" else (section,)
    total = sum(len(groups[name]) for name in selected)
    if cursor > total:
        raise ValueError("Overview cursor exceeds the list.")
    result = dict(header, observed_at=now, version=version, section=section, total=total,
                  items=[], next_cursor=total)
    remaining = current_limits().control_frame_bytes - response_size(runtime.id, result) - 4
    if remaining < 0:
        raise ValueError("The overview summary exceeds the control frame limit.")
    items = (dict(section=name, **item) for name in selected for item in groups[name])
    for item in islice(items, cursor, cursor + limit):
        size = len(json.dumps(item, ensure_ascii=False, allow_nan=False).encode()) + 2
        if size > remaining and not result["items"]:
            for key in ("preview", "message", "subject", "change_request", "reason"):
                item.pop(key, None)
            item["details_omitted"] = True
            size = len(json.dumps(item, ensure_ascii=False, allow_nan=False).encode()) + 2
        if size > remaining:
            if not result["items"]:
                raise ValueError("One overview item exceeds the control frame limit.")
            break
        result["items"].append(item)
        remaining -= size
    end = cursor + len(result["items"])
    result["next_cursor"] = end if end < total else None
    return result


def render_text(page):
    scope = f' ({page["scope"]})' if page["state"] == "paused" else ""
    lines = [f'{page["service_id"]}  {page["state"]}{scope}  {page["operations_phase"]}',
             "  ".join(f"{key} {n}" for key, n in page["counts"].items())]
    for row in page["items"]:
        subject = row.get("change_request") or row.get("subject") or {}
        parts = [row["section"], row.get("code") or row.get("kind"), row.get("state"),
                 f'#{subject["number"]}' if subject.get("number") else None,
                 row.get("id") or row.get("target"), row.get("work_id"), row.get("discussion_id"),
                 row.get("action_id"), row.get("changeset_id"), row.get("job_id"),
                 row.get("incident_id"), row.get("diagnosis_operation_id"),
                 row.get("recovery_job_id"), row.get("recovery_state"),
                 *(key for key in UNAVAILABLE if row.get(key)), row.get("delivery_inactive_reason"),
                 "waiting on " + row["waiting_on"] if row.get("waiting_on") else None,
                 row.get("preview") or row.get("message") or row.get("reason"),
                 "details omitted" if row.get("details_omitted") else None]
        lines.append(_display("  ".join(dict.fromkeys(str(p) for p in parts if p)), 650))
    if page["next_cursor"] is not None:
        lines.append(f'--section {page["section"]} --cursor {page["next_cursor"]} --expected-version {page["version"]}')
    return "\n".join(lines)
