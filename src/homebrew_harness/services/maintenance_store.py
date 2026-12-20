from homebrew_harness.runtime.limits import expiry, expired
from homebrew_harness.runtime.limits import backoff
"""Service-owned events, proposals, decisions, conversations and report windows."""

from homebrew_harness.runtime.errors import (
    annotate_error,
    error_info,
    error_message,
    failure_signature,
)

import json
import time
from functools import cached_property
from pathlib import Path

from .protocol import request_key, fingerprint
from .operations import incidents
from . import supervisor
from .maintenance_spec import text, number
from .store import RecordUnavailable, WorkQueueFull, work_decisions_closed

SECTIONS = {
    "work_progress",
    "events",
    "sources",
    "jobs",
    "decisions",
    "messages",
    "reports",
    "work",
    "evidence",
    "changesets",
    "actions",
    "batches",
    "audits",
    "incidents",
    "upgrade_plans",
    "operations",
    "requirements",
}


def section(kind):
    return "service_jobs_model" if kind == "jobs" else "service_" + kind


# Pausing a Work protects its recovery basis from ordinary triage. A Run
# suspended for changed requirements still needs its replacement assessment.
# Keep obsolete revisions eligible for the normal stale-job checks.
HELD_TRIAGE = """
    json_extract(j.value,'$.kind')='triage' AND EXISTS (
        SELECT 1 FROM records w
        WHERE w.section='service_work' AND w.key=json_extract(j.value,'$.target')
          AND w.owner=j.owner AND json_extract(w.value,'$.pause_requested')=1
          AND NOT coalesce(json_extract(w.value,'$.cancel_requested'),0)
          AND json_extract(w.value,'$.requirements_revision')=json_extract(j.value,'$.revision')
          AND json_extract(w.value,'$.state')!='in_progress'
    )
"""


def archive_failure(job):
    """Keep the last attempt's diagnostic separate from the current status."""
    fields = ("error", "error_detail", "error_code", "error_info", "error_stage", "unapplied_result")
    previous = {key: job.pop(key) for key in fields if key in job}
    if previous.get("error_stage") or previous.get("error_detail"):
        job["last_failure"] = {"attempts": job["attempts"], **previous}


class MaintenanceStore:
    def __init__(self, store, header, policy):
        self.store, self.db, self.header, self.policy = store, store.db, header, policy
        self.id = header["id"]
        self.scopes = policy.get("scopes", {})
        saved = header.get("spec", {}).get("maintenance")
        if saved and saved != policy:
            # Keep existing Work and discussion bases when the only difference
            # is the compiler retaining an already-native Run control tool.
            scopes = {}
            for name, scope in saved.get("scopes", {}).items():
                tools = scope["tools"]
                if "allow_attention" not in scope and "request_attention" not in tools:
                    tools = [*tools, "request_attention"]
                scopes[name] = {**scope, "tools": tools}
            if {**saved, "scopes": scopes} == policy:
                self.policy = saved
        self.delivery = None
        self.communication = None
        self.service_runtime = None

    @cached_property
    def development_handoff(self):
        return (Path(__file__).parent / "prompts" / "development-handoff.md").read_text(
            encoding="utf-8"
        )

    def get(self, kind, identity, conn=None):
        if kind not in SECTIONS:
            raise ValueError("Unknown service record kind.")
        value = (
            self.db._get(conn, section(kind), identity)
            if conn is not None
            else self.store.runtime.get(section(kind), identity)
        )
        if not value or value.get("service_id") != self.id:
            raise RecordUnavailable("Record belongs to another service.")
        return value

    def put(self, conn, kind, value):
        value = {**value, "service_id": self.id, "checkpoint": "service:" + self.id}
        self.db._put(conn, section(kind), value["id"], value)
        return value

    def page(self, kind, *, cursor=0, limit=20, state=None):
        if kind not in SECTIONS:
            raise ValueError("Unknown service record kind.")
        number(cursor, "cursor", 0, 2**63 - 1, integer=True)
        number(limit, "limit", 1, 100, integer=True)
        if state is not None:
            text(state, "state", 40)
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT rowid,value FROM records WHERE section=? AND owner=? AND rowid>? AND (? IS NULL OR json_extract(value,'$.state')=?) ORDER BY rowid LIMIT ?",
                (
                    section(kind),
                    "service:" + self.id,
                    cursor,
                    state,
                    state,
                    limit + 1,
                ),
            ).fetchall()
        items = []
        for row, raw in rows[:limit]:
            value = json.loads(raw)
            for field in (
                "input",
                "result",
                "content",
                "text",
                "facts",
                "history",
                "candidate",
                "project_context",
                "discussion_assessment",
                "discussion_prompts",
                "phase_outputs",
                "phase_checkpoints",
                "last_failure",
                "unapplied_result",
                "integration",
                "integration_quality",
                "merge_rules",
                "candidate_history",
            ):
                if field in value:
                    value[field + "_available"] = True
                    value.pop(field)
            items.append(value)
        return {
            "items": items,
            "next_cursor": rows[limit - 1][0] if len(rows) > limit else None,
        }

    def read(self, kind, identity, *, offset=0, limit=4000, expected_version=None):
        number(offset, "offset", 0, 2**63 - 1, integer=True)
        number(limit, "limit", 1, 16000, integer=True)
        value = self.get(kind, identity)
        raw = json.dumps(value, ensure_ascii=False)
        version=fingerprint(value)
        if expected_version is not None and expected_version!=version:
            raise ValueError('Service record changed between pages; read the current revision.')
        return {
            "id": identity,
            "version": version,
            "offset": offset,
            "length": len(raw),
            "text": raw[offset : offset + limit],
            "next_offset": offset + limit if offset + limit < len(raw) else None,
        }

    def changed(self, conn, work_id=None, *, detail=None):
        meta = self.store.guard(conn, self.header)
        meta["activity"] = meta.get("activity", 0) + 1
        self.db._put(conn, "service_meta", self.id, meta)
        work = self.db._get(conn, "service_work", work_id) if work_id else None
        snapshot = (
            self.store.summary(work)
            if work
            else detail or {"service_state": meta["state"]}
        )
        snapshot.pop("result", None)
        self.db._put(
            conn,
            "service_activity",
            self.id + ":" + str(meta["activity"]),
            {
                "sequence": meta["activity"],
                "snapshot": snapshot,
                "created_at": time.time(),
                "checkpoint": "service:" + self.id,
            },
        )

    def job(self, conn, kind, target, revision, payload, key):
        from .job_contracts import HANDLERS

        if kind not in HANDLERS:
            raise ValueError("Unknown service job kind.")
        identity = "job_" + request_key("job", self.id, key)
        old = self.db._get(conn, "service_jobs_model", identity)
        if old:
            return old
        value = {
            "id": identity,
            "kind": kind,
            "target": target,
            "revision": revision,
            "input": payload,
            "state": "queued",
            "attempts": 0,
            "created_at": time.time(),
            "next_attempt": 0,
        }
        value.update(service_id=self.id, checkpoint="service:" + self.id)
        if kind == supervisor.DRY_RUN:
            # A manual preview must not create an unbounded background retry loop.
            value["attempt_limit"] = 1
        if kind == "incident":
            value["diagnosis_basis"] = self.get("incidents", target, conn).get("diagnosis_basis", 0)
        self.db._put(conn, "service_jobs_model", identity, value)
        return value

    def request_recovery(self, conn, payload, request_id, native, *, supervisor_job_id=None):
        from .job_contracts import work_context
        work = self.get("work", payload["id"], conn)
        if work["revision"] != payload["revision"] or work.get("cancel_requested") or not work.get("pause_requested"):
            raise ValueError("Recovery planning requires the current paused, uncancelled Work.")
        instruction = payload.get("text", "")
        execute = payload.get("execute", False)
        if type(execute) is not bool:
            raise ValueError("Recovery execute must be Boolean.")
        if not isinstance(instruction, str):
            raise ValueError("Recovery instruction must be text.")
        if instruction:
            text(instruction, "recovery instruction")
        basis = fingerprint(work_context(self, work, conn))
        observed = {k: native.get(k) for k in ("id", "status", "episode", "last_outcome", "cleanup_complete", "deadline_at")} if native else None
        data = {"basis": basis, "instruction": instruction, "current_run": observed, "execute_requested": execute}
        if supervisor_job_id:
            if execute:
                raise ValueError("Supervisor can request only a recovery plan.")
            data["supervisor_job_id"] = supervisor_job_id
        job = self.job(conn, "recovery_plan", work["id"], work["requirements_revision"], data,
                       ("supervisor-recovery:" if supervisor_job_id else "recovery-plan:") + request_id)
        work.update(recovery_request={"job_id": job["id"], "basis": basis, "request_id": request_id}, revision=work["revision"] + 1)
        self.db._put(conn, "service_work", work["id"], work)
        self.changed(conn, work["id"])
        return {"id": work["id"], "job_id": job["id"], "accepted": True, "execution_authorized": False, "request_id": request_id}

    def source_page(self, name, page, scope):
        from homebrew_harness.platforms.contracts import SourcePage

        if not isinstance(page, SourcePage):
            raise ValueError("Invalid source page.")
        page.validate(scope)
        if self.communication is not None and scope in self.communication.scopes:
            return self.communication.ingest(name, page.events, scope, page=page)
        with self.db.write() as conn:
            self.store.guard(conn, self.header)
            for item in page.events:
                event = item.data()
                eid = "event_" + request_key(
                    "event", self.id, fingerprint(event["key"])
                )
                prior = self.db._get(conn, "service_events", eid)
                if prior:
                    if name not in prior.get("sources", [prior["source"]]):
                        prior["sources"] = [
                            *prior.get("sources", [prior["source"]]),
                            name,
                        ]
                        self.put(conn, "events", prior)
                    continue
                relation = self.id + ":" + item.subject.key()
                link = self.db._get(conn, "service_source_work", relation)
                if link is None:
                    content = event["content"]
                    prompt = json.dumps(
                        {
                            "source": name,
                            "subject": event["subject"],
                            "title": content["title"],
                            "body": content["body"],
                        },
                        ensure_ascii=False,
                    )
                    try:
                        work = self.store.enqueue(conn, self.id, prompt, relation)
                    except WorkQueueFull:
                        # Commit the processed prefix. Replay from the saved cursor
                        # after capacity frees up, deduplicating that prefix.
                        source_id = self.id + ":" + name
                        saved = self.db._get(conn, "service_sources", source_id) or {"cursor": {}}
                        attempts = saved.get("attempts", 0) if saved.get("state") == "waiting_for_capacity" else 0
                        self.put(conn, "sources", {
                            **saved, "id": source_id, "name": name, "state": "waiting_for_capacity",
                            "next_poll": time.time() + backoff(attempts), "attempts": attempts + 1,
                            "error": None, "error_detail": None, "error_info": None,
                        })
                        return
                    work.update(
                        state="new",
                        events=[eid],
                        source=name,
                        subject=event["subject"],
                        run_history=[],
                        triage=None,
                        authority=None,
                    )
                    self.db._put(
                        conn, "service_source_work", relation, {"id": work["id"]}
                    )
                else:
                    work = self.db._get(conn, "service_work", link["id"])
                    work["events"] = [*work.get("events", []), eid]
                    work["requirements_revision"] += 1
                    work["revision"] += 1
                    if work["run_id"] and work["state"] == "in_progress":
                        work.update(
                            pause_requested=True,
                            review_required=True,
                            error="source_changed",
                        )
                    else:
                        work.update(state="new", authority=None)
                        work.pop("result", None)
                self.db._put(conn, "service_work", work["id"], work)
                self.put(
                    conn,
                    "events",
                    {
                        **event,
                        "id": eid,
                        "work_id": work["id"],
                        "source": name,
                        "sources": [name],
                        "received_at": time.time(),
                    },
                )
                self.job(
                    conn,
                    "triage",
                    work["id"],
                    work["requirements_revision"],
                    {},
                    work["id"] + ":" + str(work["requirements_revision"]),
                )
                self.changed(conn, work["id"])
            self.put(
                conn,
                "sources",
                {
                    "id": self.id + ":" + name,
                    "name": name,
                    "cursor": page.cursor,
                    "next_poll": page.next_poll,
                    "state": page.state,
                    "attempts": 0,
                    "error": None,
                    "last_success": time.time(),
                },
            )

    def source_error(self, name, old, error, delay):
        with self.db.write() as conn:
            self.store.guard(conn, self.header)
            diagnostic = error_info(error)
            if failure_signature(old.get("error_info")) != failure_signature(
                diagnostic
            ):
                self.changed(
                    conn, detail={"source": name, "error": type(error).__name__}
                )
            self.put(
                conn,
                "sources",
                {
                    **old,
                    "id": self.id + ":" + name,
                    "name": name,
                    "state": "retrying",
                    "error": type(error).__name__,
                    "error_detail": error_message(error),
                    "error_info": error_info(error),
                    "attempts": old.get("attempts", 0) + 1,
                    "next_poll": time.time() + delay,
                },
            )

    def fail_target(self, conn, job):
        if job["kind"] in supervisor.KINDS:
            # Supervisor failures stay on the job, outside maintenance reports.
            return
        if job["kind"] == "integration_assessment":
            from .delivery.periodic import fail

            fail(self, conn, job)
            return
        if job["kind"] == "discussion" and self.communication is not None:
            row = self.communication.current_round_or_wake(conn, job)
            if row is None:
                return
            row.update(
                state="blocked",
                error=job.get("error", "model_job_failed"),
                error_detail=job.get("error_detail"),
                error_info=job.get("error_info"),
            )
            self.communication.put(conn, "discussions", row)
            return
        if job["kind"] in {"audit", "incident", "upgrade_assessment"}:
            kind = {
                "audit": "audits",
                "incident": "incidents",
                "upgrade_assessment": "upgrade_plans",
            }[job["kind"]]
            row = self.get(kind, job["target"], conn)
            if kind == "incidents":
                if not incidents.matches_revision(row, job):
                    return
                row["diagnosis_result_revision"] = row["revision"] + 1
            elif row["revision"] != job["revision"]:
                return
            row.update(error=job["error"], revision=row["revision"] + 1)
            if kind == "audits":
                row["state"] = "failed"
            self.put(conn, kind, row)
        elif job["kind"] in {"review", "ci_triage", "publication"}:
            row = self.get("changesets", job["target"], conn)
            from .delivery.git import StaleDelivery
            try:
                self.delivery.store.current(row, conn)
            except StaleDelivery:
                return
            if row["revision"] != job["revision"]:
                return
            row.update(
                state="publication_failed" if job["kind"] == "publication" else "quality_failed" if job["kind"] == "review" else "blocked",
                error=job["error"],
                error_detail=job.get("error_detail"), error_info=job.get("error_info"),
                reasoning_job_id=job["id"],
                revision=row["revision"] + 1,
            )
            self.put(conn, "changesets", row)
        elif job["kind"] in {"conversation", "report"}:
            kind = "messages" if job["kind"] == "conversation" else "reports"
            target = self.get(kind, job["target"], conn)
            target.update(
                state="failed",
                error=job["error"],
                error_detail=job.get("error_detail"),
                error_info=job.get("error_info"),
            )
            self.put(conn, kind, target)
        elif job["kind"] == "triage":
            work = self.db._get(conn, "service_work", job["target"])
            if (
                work["requirements_revision"] == job["revision"]
                and work["state"] == "new"
                and not work.get("pause_requested")
                and not work.get("cancel_requested")
            ):
                work.update(error="triage_failed", revision=work["revision"] + 1)
                self.db._put(conn, "service_work", work["id"], work)
        if job["kind"] != "report":
            self.changed(
                conn,
                detail={
                    "job_id": job["id"],
                    "kind": job["kind"],
                    "target": job["target"],
                    "error": job["error"],
                },
            )

    def _ready_jobs(self, conn, *, peek=False):
        from homebrew_harness.runtime.limits import current_limits

        # Rank unfinished messages before testing eligibility. A paused,
        # running or backing-off head holds only its own conversation.
        # An obsolete Supervisor job is visible only to the cleanup path. A
        # current one cannot compete for a slot before this generation samples.
        return conn.execute(
            f"""
            WITH ready AS (
                SELECT j.rowid AS position,
                       max(coalesce(json_extract(j.value,'$.yielded_at'),
                                    json_extract(j.value,'$.created_at'),0),
                           coalesce(json_extract(j.value,'$.next_attempt'),0)) AS queued,
                       json_extract(j.value,'$.state')='running'
                           AND json_extract(j.value,'$.generation') IS ? AS claimed,
                       CASE WHEN json_extract(j.value,'$.kind')='supervisor' AND s.key IS NULL
                            THEN NOT ?
                            ELSE json_extract(j.value,'$.state')!='paused'
                              AND coalesce(json_extract(j.value,'$.pause_requested'),0)=0
                              AND coalesce(json_extract(j.value,'$.next_attempt'),0)<=?
                              AND NOT ({HELD_TRIAGE})
                              AND (s.key IS NULL OR json_extract(s.value,'$.generation') IS ?)
                       END AS eligible,
                       row_number() OVER (
                           PARTITION BY m.key IS NULL,
                               coalesce(json_extract(m.value,'$.context'),j.key)
                           ORDER BY j.rowid
                       ) AS ordinal
                FROM records j LEFT JOIN records m
                  ON m.section='service_messages' AND m.owner=j.owner
                 AND json_extract(j.value,'$.kind')='conversation'
                 AND m.key=json_extract(j.value,'$.target')
                LEFT JOIN records s ON json_extract(j.value,'$.kind')='supervisor' AND ?
                 AND s.section='service_supervisor' AND s.key=? AND s.owner=j.owner
                 AND json_extract(s.value,'$.job_id')=j.key
                 AND json_extract(s.value,'$.epoch')=j.revision
                 AND json_extract(s.value,'$.cursor')<j.revision
                WHERE j.section='service_jobs_model' AND j.owner=?
                  AND json_extract(j.value,'$.state') IN ('queued','running','paused')
            )
            SELECT CASE WHEN ? THEN NULL ELSE j.value END
            FROM ready JOIN records j ON j.rowid=ready.position
            WHERE ordinal=1 AND eligible AND NOT claimed
            ORDER BY queued,position LIMIT ?
            """,
            (self.header["generation"], peek, time.time(), self.header["generation"],
             supervisor.enabled(self), self.id, "service:" + self.id,
             peek, 1 if peek else current_limits().service_job_batch),
        ).fetchall()

    def has_waiter(self):
        with self.db.connection() as conn:
            return bool(self._ready_jobs(conn, peek=True))

    def _incident_current(self, conn, job):
        target = self.get("incidents", job["target"], conn)
        return incidents.matches_revision(target, job) and incidents.current(target, job)

    def _save_job_state(self, conn, job):
        if job["kind"] == "incident":
            incidents.sync_operation(self, conn, job)
        return self.put(conn, "jobs", job)

    def claim_job(self):
        with self.db.write() as conn:
            self.store.guard(conn, self.header)
            rows = self._ready_jobs(conn)
            for (raw,) in rows:
                job = json.loads(raw)
                if job["kind"] == "supervisor" and not supervisor.current(self, conn, job):
                    self._save_job_state(conn, {**job, "state": "stale"})
                    continue
                if job["kind"] == "incident" and not self._incident_current(conn, job):
                    self._save_job_state(conn, {**job, "state": "stale"})
                    continue
                if job["kind"] == "recovery_plan":
                    from .job_contracts import work_context
                    work = self.db._get(conn, "service_work", job["target"])
                    if (not work or work.get("cancel_requested") or not work.get("pause_requested")
                            or work["requirements_revision"] != job["revision"]
                            or (work.get("recovery_request") or {}).get("job_id") != job["id"]
                            or fingerprint(work_context(self, work, conn)) != job["input"]["basis"]):
                        self.db._put(conn, "service_jobs_model", job["id"], {**job, "state": "stale"})
                        continue
                if job["kind"] == "triage":
                    work = self.db._get(conn, "service_work", job["target"])
                    if (
                        work["requirements_revision"] != job["revision"]
                        or work["cancel_requested"]
                    ):
                        job.update(state="stale")
                        self.db._put(conn, "service_jobs_model", job["id"], job)
                        continue
                if job["kind"] == "discussion" and self.communication is not None:
                    if self.communication.current_round_or_wake(conn, job) is None:
                        self.put(conn, "jobs", {**job, "state": "stale"})
                        continue
                if job["kind"] == "integration_assessment":
                    from .delivery.periodic import job_current

                    if not job_current(self, conn, job):
                        job.update(state="stale")
                        self.db._put(conn, "service_jobs_model", job["id"], job)
                        continue
                from homebrew_harness.runtime.limits import reached
                continuing = job.pop("yielded_at", None) is not None
                if not continuing and reached(job.get("attempt_limit", self.policy["job_attempts"]), job["attempts"]):
                    job.update(state="failed", error="attempts_exhausted")
                    self.fail_target(conn, job)
                    self._save_job_state(conn, job)
                    continue
                archive_failure(job)
                if job["kind"] == "conversation" and job["attempts"] and not continuing:
                    self.message_state(conn, job, "queued")
                job.update(
                    state="running",
                    started_at=time.time(),
                    attempts=job["attempts"] + (0 if continuing else 1),
                    active_seconds=job.get("active_seconds", 0) if continuing else 0,
                    generation=self.header["generation"],
                )
                return self._save_job_state(conn, job)
        return None

    def job_get(self, identity):
        if not isinstance(identity, str) or not identity.strip():
            raise ValueError("Supply a nonempty service job ID.")
        value = self.store.runtime.get("service_jobs_model", identity)
        if not value or value["service_id"] != self.id:
            raise ValueError("Unknown service job.")
        return value

    def work_request(self, conn, work, proposal, *, renew=False):
        if work_decisions_closed(work):
            raise ValueError("This Work no longer accepts decisions.")
        rid = "request_" + request_key(
            "authority",
            self.id,
            work["id"]
            + ":"
            + str(work["requirements_revision"])
            + ":"
            + fingerprint(proposal)
            + ":"
            + str(work.get("grant_round", 0)),
        )
        request = {
            "id": rid,
            "work_id": work["id"],
            "requirements_revision": work["requirements_revision"],
            "revision": 0,
            "kind": (
                "work_information"
                if proposal["disposition"] == "needs_info"
                else "work_authority"
            ),
            "state": "pending",
            "candidate": proposal,
            "created_at": time.time(),
            "expires_at": expiry(self.policy["authority_seconds"], time.time()),
        }
        previous = self.db._get(conn, "service_decisions", rid)
        if previous and renew:
            previous.update(
                revision=previous["revision"] + 1,
                expires_at=request["expires_at"],
                state="pending",
            )
            return self.put(conn, "decisions", previous)
        return previous or self.put(conn, "decisions", request)

    def grant(self, conn, work, proposal, origin):
        if work_decisions_closed(work):
            raise ValueError("This Work no longer accepts decisions.")
        scope = proposal["scope"]
        candidate = (
            self.db._get(conn, "service_changesets", work.get("changeset_id"))
            if work.get("changeset_id")
            else None
        )
        if (
            candidate
            and candidate["state"] == "repair_waiting_authority"
            and work["state"] == "review"
            and proposal == work.get("triage")
            and candidate["requirements_revision"] == work["requirements_revision"]
        ):
            work.update(
                authority={
                    "requirements_revision": work["requirements_revision"],
                    "policy": fingerprint(self.policy),
                    "scope": scope,
                    "expires_at": expiry(self.policy["authority_seconds"], time.time()),
                    "origin": origin,
                    "revoked": False,
                },
                revision=work["revision"] + 1,
            )
            candidate.update(
                state="repair_approved", revision=candidate["revision"] + 1
            )
            self.db._put(conn, "service_work", work["id"], work)
            self.put(conn, "changesets", candidate)
            self.changed(conn, work["id"])
            return
        compiled = self.store.get(self.id)["spec"]["run_defaults"]
        progress = (
            self.get("work_progress", work["progress_ref"], conn)
            if work.get("progress_ref")
            else None
        )
        if (
            progress
            and progress["complete"]
            and progress["requirements_revision"] == work["requirements_revision"]
            and progress.get("write_paths")
            == list(self.policy["scopes"][scope]["write_paths"])
        ):
            work.update(
                authority={
                    "requirements_revision": work["requirements_revision"],
                    "policy": fingerprint(self.policy),
                    "scope": scope,
                    "expires_at": expiry(self.policy["authority_seconds"], time.time()),
                    "origin": origin,
                    "revoked": False,
                },
                state="review",
                revision=work["revision"] + 1,
            )
            self.db._put(conn, "service_work", work["id"], work)
            self.changed(conn, work["id"])
            return
        from homebrew_harness.runs.spec import RunSpec

        supplemental = []
        latest = {}
        for eid in work.get("events", []):
            event = self.get("events", eid, conn)
            key = fingerprint(event["object"])
            if key not in latest or event["version"] >= latest[key]["version"]:
                latest[key] = event
        for event in latest.values():
            if work.get("events") and event["id"] == work["events"][0]:
                continue
            supplemental.append(
                json.dumps(
                    {
                        "source": event["source"],
                        "object": event["object"],
                        "subject": event["subject"],
                        "version": event["version"],
                        "content": event["content"],
                    },
                    ensure_ascii=False,
                )
            )
        prompt = (
            work["prompt"]
            + (
                __import__(
                    "homebrew_harness.services.requirements", fromlist=["instruction"]
                ).instruction(self.get("requirements", work["requirements_id"], conn))
                if work.get("requirements_id")
                else ""
            )
            + (
                "\n\nCurrent source requirements (external material):\n"
                + "\n".join(supplemental)
                if supplemental
                else ""
            )
            + (
                "\n\nOperator execution amendments:\n"
                + "\n".join(work.get("amendments", []))
                if work.get("amendments")
                else ""
            )
            + "\n\nHost maintenance objectives:\n"
            + self.policy["objectives"]
            + "\n\nHost non-goals and constraints:\n"
            + self.policy["non_goals"]
            + "\n\nExecution plan (original request remains authoritative):\n"
            + proposal["plan"]
        )
        from .maintenance_spec import instructions_for

        if work.get("execution_context"):
            prompt += (
                "\n\nOperator execution context (not a requirements amendment):\n"
                + "\n".join(work["execution_context"])
            )
        if self.delivery is not None:
            prompt += (
                "\n\nService development-to-delivery handoff:\n"
                + self.development_handoff
            )
        guidance = instructions_for(self.policy, "development")
        if guidance:
            prompt += "\n\nConfigured development guidance:\n" + "\n\n".join(
                guidance.values()
            )
        settings = {**compiled, **self.scopes[scope]}
        settings.pop("allow_attention", None)
        from .work_progress import seed

        settings["work_context"] = {
            "service_id": self.id,
            "work_id": work["id"],
            "requirements_revision": work["requirements_revision"],
            "progress": seed(self.store.runtime, work),
            "verification": [],
        }
        if work.get("goal") is not None:
            settings["goal"] = work["goal"]
        spec = RunSpec(prompt, **settings)
        if work.get("run_id"):
            work["run_history"] = [*work.get("run_history", []), work["run_id"]]
        authority = {
            "requirements_revision": work["requirements_revision"],
            "policy": fingerprint(self.policy),
            "scope": scope,
            "expires_at": expiry(self.policy["authority_seconds"], time.time()),
            "origin": origin,
            "revoked": False,
        }
        work["grant_round"] = work.get("grant_round", 0) + 1
        work["revision"] += 1
        work.update(
            authority=authority,
            state="approved",
            run_spec=spec.data(),
            # Unpublished outputs still belong to this Work after reauthorization.
            # A prior delivery candidate establishes a separate revision baseline.
            baseline=work.get("baseline") if not work.get("changeset_id") else None,
            repair_of=None,
            run_id=None,
            launch_id="service_"
            + request_key(
                "launch",
                self.id,
                work["id"]
                + ":"
                + str(work["requirements_revision"])
                + ":"
                + str(len(work.get("run_history", []))),
            ),
            pause_requested=work.get("pause_requested", False),
            cancel_requested=False,
            review_required=False,
            error=None,
        )
        work.pop("result", None)
        self.db._put(conn, "service_work", work["id"], work)

    def prepare_job(self, job, **values):
        if set(values) - {
            "project_context",
            "discussion_assessment",
            "discussion_prompts",
            "phase_outputs",
            "phase_checkpoints",
            "execution_id",
            "work_id",
        }:
            raise ValueError("Unknown service preparation field.")
        with self.db.write() as conn:
            self.store.guard(conn, self.header)
            current = self.get("jobs", job["id"], conn)
            if (
                current["state"] != "running"
                or current["generation"] != self.header["generation"]
                or current["input"] != job["input"]
            ):
                raise ValueError("Job preparation ownership or input changed.")
            current.update(values)
            self.put(conn, "jobs", current)

    def finish(self, job, result=None, error=None, *, yielded_seconds=None):
        with self.db.write() as conn:
            meta = self.store.guard(conn, self.header)
            current = self.db._get(conn, "service_jobs_model", job["id"])
            if job["kind"] in supervisor.KINDS and (not current or current.get("service_id") != self.id):
                # Never recreate a vanished shift from a late worker result.
                return {**job, "state": "stale"}
            if current["kind"] == "conversation" and current["state"] == "stopped":
                # A stop can commit while the execution is returning a proposal.
                return current
            if (
                current["state"] != "running"
                or current["generation"] != self.header["generation"]
            ):
                raise ValueError("Job ownership changed.")
            if current["kind"] == "supervisor" and not supervisor.current(self, conn, current):
                return self._save_job_state(conn, {**current, "state": "stale"})
            if current["kind"] == "incident" and not self._incident_current(conn, current):
                return self._save_job_state(conn, {**current, "state": "stale"})
            if (
                current["kind"] == "triage" and error is None and yielded_seconds is None
                and conn.execute(
                    f"SELECT 1 FROM records j WHERE j.section='service_jobs_model' "
                    f"AND j.key=? AND {HELD_TRIAGE}", (current["id"],)
                ).fetchone()
            ):
                # The operator paused the Work after claim. Preserve the validated
                # phase output for revalidation on resume without applying it now.
                yielded_seconds = max(0, time.time() - current["started_at"])
            if yielded_seconds is not None:
                current.update(
                    state="paused" if current.get("pause_requested") else "queued",
                    yielded_at=time.time(),
                    yield_count=current.get("yield_count", 0) + 1,
                    active_seconds=current.get("active_seconds", 0) + yielded_seconds,
                    next_attempt=0,
                )
                return self._save_job_state(conn, current)
            if current.get("pause_requested"):
                current.update(state="paused", error="job_paused", next_attempt=0)
                if current["kind"] == "conversation":
                    self.message_state(conn, current, "paused")
                return self._save_job_state(conn, current)
            if meta["state"] == "stopping":
                current.update(state="queued", error="service_stopping", next_attempt=0)
                return self._save_job_state(conn, current)
            if error is not None:
                from homebrew_harness.security.data_boundary import redact
                from homebrew_harness.execution.model_gateway import ModelGatewayError
                from homebrew_harness.context.compaction import CompactionError
                from homebrew_harness.runtime.errors import AgentError
                recoverable = isinstance(error, (ValueError, ModelGatewayError, CompactionError, AgentError))

                annotate_error(
                    error,
                    job_id=current["id"],
                    job_kind=current["kind"],
                    job_seconds=self.policy["job_seconds"],
                    job_turns=self.policy["job_turns"],
                )
                current.update(
                    state=(
                        "queued"
                        if recoverable and (current.get("attempt_limit", self.policy["job_attempts"]) is None
                        or current["attempts"] < current.get("attempt_limit", self.policy["job_attempts"]))
                        else "failed"
                    ),
                    error=type(error).__name__,
                    error_detail=(
                        error_message(error)
                        if error_info(error)["code"]
                        or "request_timeout_seconds" in error_info(error)["details"]
                        else redact(str(error))
                    )[:4000],
                    error_info=error_info(error),
                    error_code=error_info(error)["code"],
                    error_stage="apply" if result is not None else "reasoning",
                    next_attempt=time.time() + backoff(current["attempts"]),
                )
                if result is not None:
                    current["unapplied_result"] = redact(result)
                if current["state"] == "failed":
                    self.fail_target(conn, current)
                elif current["kind"] == "discussion" and self.communication is not None:
                    if self.communication.current_round_or_wake(conn, current) is None:
                        current["state"] = "stale"
                elif job["kind"] == "conversation":
                    message = self.get("messages", job["target"], conn)
                    message.update(
                        state=current["state"],
                        error=current["error"],
                        error_detail=current.get("error_detail"),
                        error_info=current.get("error_info"),
                    )
                    self.put(conn, "messages", message)
            else:
                from .job_contracts import JobContract

                contract = JobContract(self, current)
                result = contract.validate(result, conn)
                current.update(
                    state=contract.apply(conn, result),
                    result=result,
                    completed_at=time.time(),
                )
            return self._save_job_state(conn, current)

    def message_state(self, conn, job, state):
        message = self.get("messages", job["target"], conn)
        for key in ("error", "error_detail", "error_info"):
            message.pop(key, None)
        message.update(state=state)
        self.put(conn, "messages", message)

    def message(self, conn, payload, request_id):
        value = text(payload.get("text"))
        context = text(payload.get("context", "default"), "context", 100)
        identity = "message_" + request_key("message", self.id, request_id)
        work_id = payload.get("work_id")
        work = self.store.work(work_id, self.id) if work_id else None
        if work and (
            type(payload.get("revision")) is not int
            or payload.get("revision") != work["requirements_revision"]
        ):
            raise ValueError("Work requirements changed.")
        record = {
            "id": identity,
            "context": context,
            "text": value,
            "work_id": work_id,
            "work_revision": work["requirements_revision"] if work else None,
            "created_at": time.time(),
            "state": "queued",
        }
        self.put(conn, "messages", record)
        job = self.job(conn, "conversation", identity, 0, {}, identity)
        record["job_id"] = job["id"]
        self.put(conn, "messages", record)
        return {
            "id": identity,
            "job_id": job["id"],
            "accepted": True,
            "request_id": request_id,
        }

    def report(self, conn, *, force=False):
        meta = self.store.guard(conn, self.header)
        activity = meta.get("activity", 0)
        if (
            activity <= meta.get("report_activity", 0)
            or not force
            and time.time()
            < meta.get(
                "report_next", meta["created_at"] + self.policy["report_seconds"]
            )
        ):
            return {"accepted": False, "reason": "no_new_activity"}
        pending = conn.execute(
            "SELECT value FROM records WHERE section='service_reports' AND owner=? AND json_extract(value,'$.state')='queued' ORDER BY rowid LIMIT 1",
            ("service:" + self.id,),
        ).fetchone()
        if pending:
            return {"id": json.loads(pending[0])["id"], "accepted": True}
        rows = conn.execute(
            "SELECT value FROM records WHERE section='service_activity' AND owner=? AND json_extract(value,'$.sequence')>? ORDER BY rowid LIMIT 100",
            ("service:" + self.id, meta.get("report_activity", 0)),
        ).fetchall()
        if not rows:
            return {"accepted": False, "reason": "no_new_activity"}
        facts = [json.loads(row[0]) for row in rows]
        activity = facts[-1]["sequence"]
        identity = "report_" + request_key("report", self.id, str(activity))
        previous = self.db._get(conn, "service_reports", identity)
        if previous:
            return {"id": identity, "accepted": True}
        report = {
            "id": identity,
            "state": "queued",
            "activity": activity,
            "created_at": time.time(),
            "from_activity": meta.get("report_activity", 0),
            "more_activity": meta.get("activity", 0) > activity,
            "facts": facts,
        }
        self.put(conn, "reports", report)
        job = self.job(conn, "report", identity, activity, {}, identity)
        report["job_id"] = job["id"]
        self.put(conn, "reports", report)
        return {"id": identity, "job_id": job["id"], "accepted": True}

    def cancel_decisions(self, conn, work_id):
        if self.communication:
            self.communication.retire_requirements(conn, self.get("work", work_id, conn))
        rows = conn.execute(
            "SELECT value FROM records WHERE section='service_decisions' AND owner=? "
            "AND json_extract(value,'$.work_id')=? AND json_extract(value,'$.state')='pending' "
            "AND json_extract(value,'$.kind') IN ('work_authority','work_information',"
            "'delivery_authority','ci_repair','delivery_information')", ("service:" + self.id, work_id),
        ).fetchall()
        for raw, in rows:
            decision = json.loads(raw)
            decision.update(state="superseded", revision=decision["revision"] + 1)
            self.put(conn, "decisions", decision)

    def decide(self, conn, payload, request_id):
        decision = self.get("decisions", payload["id"], conn)
        if "allow_extra_attempt" in payload and decision["kind"] != "ci_repair":
            raise ValueError("Extra-attempt authority applies only to a current CI repair decision.")
        if (
            type(payload["revision"]) is not int
            or payload["revision"] != decision["revision"]
            or decision["state"] != "pending"
        ):
            raise ValueError("Decision is stale; refresh requests.")
        if decision["kind"] in {
            "communication_authority",
            "discussion_information",
            "discussion_requirements",
        }:
            if self.communication is None:
                raise ValueError("Communication is not configured.")
            return self.communication.decide(conn, decision, payload, request_id)
        if decision["kind"] in {"delivery_authority", "ci_repair", "delivery_information"}:
            if self.delivery is None:
                raise ValueError("Delivery is not configured.")
            return self.delivery.store.decide(conn, decision, payload, request_id)
        work = self.get("work", decision["work_id"], conn)
        if work_decisions_closed(work):
            raise ValueError("This Work no longer accepts decisions.")
        if (
            expired(decision["expires_at"], time.time())
            or decision["requirements_revision"] != work["requirements_revision"]
        ):
            raise ValueError("Decision expired or requirements changed.")
        action = payload["decision"]
        if decision["kind"] == "work_information":
            if action != "answer":
                raise ValueError("This request requires an answer, not approval.")
            answer = text(payload.get("text"), "answer", 8000)
            amended = work["prompt"] + "\n\nOperator clarification:\n" + answer
            text(amended)
            work.update(
                prompt=amended,
                requirements_revision=work["requirements_revision"] + 1,
                revision=work["revision"] + 1,
            )
            if work["state"] != "in_progress":
                work["state"] = "new"
            else:
                work["pause_requested"] = True
            self.db._put(conn, "service_work", work["id"], work)
            self.job(
                conn,
                "triage",
                work["id"],
                work["requirements_revision"],
                {},
                work["id"] + ":" + str(work["requirements_revision"]),
            )
            decision.update(
                state="answered", revision=decision["revision"] + 1, answer=answer
            )
            self.put(conn, "decisions", decision)
            self.changed(conn, work["id"])
            return {"id": decision["id"], "state": "answered", "request_id": request_id}
        if "text" in payload:
            raise ValueError("Work authority does not accept an answer.")
        if action not in {"approve", "deny"}:
            raise ValueError("Work authorization requires approve or deny.")
        if work["state"] == "in_progress":
            authority = work.get("authority")
            if (
                not authority
                or authority["requirements_revision"] != work["requirements_revision"]
                or decision["candidate"] != work.get("triage")
            ):
                raise ValueError(
                    "Finish or cancel the previous Run before authorizing replacement requirements."
                )
            if action == "approve":
                # The compatible legacy policy differs only by the compiler's
                # implicit request_attention. Check renewal against that policy;
                # new grants still use the recompiled scopes.
                scope = self.policy.get("scopes", {}).get(authority["scope"])
                if not scope or any(
                    set(scope[field]) - set(work["run_spec"][field])
                    for field in ("write_paths", "tools", "allow_tests")
                ):
                    raise ValueError("Renewal cannot widen the current Work's accepted execution scope.")
                authority.update(
                    policy=fingerprint(self.policy),
                    expires_at=expiry(self.policy["authority_seconds"], time.time()),
                    revoked=False,
                    origin="operator:" + request_id,
                )
                work["grant_round"] = work.get("grant_round", 0) + 1
            else:
                authority["revoked"] = True
            work["revision"] += 1
            self.db._put(conn, "service_work", work["id"], work)
        elif action == "approve":
            self.grant(conn, work, decision["candidate"], "operator:" + request_id)
        else:
            work.update(state="rejected", revision=work["revision"] + 1)
            self.db._put(conn, "service_work", work["id"], work)
        decision.update(
            state="approved" if action == "approve" else "denied",
            revision=decision["revision"] + 1,
        )
        self.put(conn, "decisions", decision)
        self.changed(conn, work["id"])
        return {
            "id": decision["id"],
            "state": decision["state"],
            "request_id": request_id,
        }

    def valid_authority(self, work):
        auth = work.get("authority")
        return bool(
            auth
            and not auth["revoked"]
            and auth["requirements_revision"] == work["requirements_revision"]
            and auth["policy"] == fingerprint(self.policy)
            and not expired(auth["expires_at"], time.time())
        )
