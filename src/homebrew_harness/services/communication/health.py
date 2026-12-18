"""Current discussion and publication progress without model calls or message bodies."""

import json


def progress(conn, service_id, now, communication):
    blockers = []
    groups = {name: {"count": 0, "examples": []} for name in (
        "queued", "retrying", "waiting_participant", "waiting_operator", "blocked",
    )}

    def record(group, identity, state, last, *, since=None, **fields):
        bucket = groups[group]
        bucket["count"] += 1
        if group != "blocked" and len(bucket["examples"]) >= 10:
            return
        item = {"discussion_id": identity, "state": state, "last_progress_at": last, **fields}
        if since is not None:
            item["queue_seconds"] = max(0, now - since)
        if group == "blocked":
            blockers.append(item)
        if len(bucket["examples"]) < 10:
            bucket["examples"].append(item)

    owner = "service:" + service_id
    # Include manually planned messages as well as messages proposed by the model.
    active = set()
    for (aid, did, state, last, queued, failures, restart, reason, basis, failed_row) in conn.execute(
        """SELECT a.key, d.key, json_extract(a.value,'$.state'),
                  json_extract(d.value,'$.last_progress_at'),
                  coalesce(json_extract(a.value,'$.queued_at'), json_extract(a.value,'$.created_at')),
                  json_extract(a.value,'$.preflight_failures'), json_extract(a.value,'$.next_attempt'),
                  substr(coalesce(json_extract(a.value,'$.error_detail'), json_extract(a.value,'$.error')),1,500),
                  json_extract(a.value,'$.basis'),
                  CASE WHEN json_extract(a.value,'$.state')='failed' THEN d.value END
           FROM records a JOIN records d ON d.section='service_discussions' AND d.owner=a.owner
                AND d.key=json_extract(a.value,'$.discussion_id')
           WHERE a.section='service_communication_actions' AND a.owner=? AND
                (json_extract(a.value,'$.state') IN ('queued','awaiting_approval','unknown')
                 OR (json_extract(a.value,'$.state')='failed' AND a.key=json_extract(d.value,'$.last_action')))
           ORDER BY json_extract(a.value,'$.state')='unknown' DESC, a.rowid""", (owner,)
    ):
        if failed_row and communication and basis != communication.store.basis(json.loads(failed_row)):
            continue
        active.add(did)
        if state == "queued":
            record("retrying" if failures else "queued", did, state, last, action_id=aid,
                   since=queued, occurrences=failures or 0, message=reason, next_attempt=restart)
        elif state == "awaiting_approval":
            record("waiting_operator", did, state, last, action_id=aid, operation="approve_or_deny")
        else:
            operation = "inspect_communication" if state == "unknown" else "request_communication_authority"
            record("blocked", did, state, last, action_id=aid, message=reason,
                   occurrences=failures or 0, operation=operation)

    for (did, state, last, attempts, retry, reason, job, queued, tries, next_try, job_error) in conn.execute(
        """SELECT d.key, json_extract(d.value,'$.state'), json_extract(d.value,'$.last_progress_at'),
                  json_extract(d.value,'$.poll_attempts'), json_extract(d.value,'$.retry_after'),
                  substr(coalesce(json_extract(d.value,'$.error_detail'),json_extract(d.value,'$.error')),1,500),
                  j.key, coalesce(json_extract(j.value,'$.yielded_at'), json_extract(j.value,'$.created_at')),
                  CASE WHEN json_extract(j.value,'$.yielded_at') IS NOT NULL THEN 0
                       ELSE json_extract(j.value,'$.attempts') END,
                  json_extract(j.value,'$.next_attempt'), substr(json_extract(j.value,'$.error_detail'),1,500)
           FROM records d LEFT JOIN records j ON j.section='service_jobs_model' AND j.owner=d.owner
                AND j.key=json_extract(d.value,'$.last_job')
                AND ((json_extract(d.value,'$.state')='assessing' AND json_extract(j.value,'$.state')='queued')
                     OR (json_extract(d.value,'$.state')='blocked' AND json_extract(j.value,'$.state')='failed'
                         AND NOT coalesce(json_extract(d.value,'$.poll_budget_blocked'),0)))
           WHERE d.section='service_discussions' AND d.owner=? ORDER BY d.rowid""", (owner,)
    ):
        if state == "blocked":
            record("blocked", did, state, last, job_id=job, message=job_error or reason,
                   occurrences=tries or attempts or 0, operation="assess")
        elif job:
            record("retrying" if tries else "queued", did, state, last, job_id=job, since=queued,
                   occurrences=tries, next_attempt=next_try, message=job_error)
        elif attempts and retry and state != "paused":
            record("retrying", did, state, last, occurrences=attempts, next_attempt=retry, message=reason)
        elif state in {"waiting_participant", "waiting_operator"} and did not in active:
            record(state, did, state, last)
    return groups, blockers
