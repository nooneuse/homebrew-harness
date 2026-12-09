"""PR observation, semantic merge gates and actual integration progression."""

import time

from homebrew_harness.platforms.merges import receipt
from homebrew_harness.services.protocol import fingerprint
from .review_gate import check as review_check

OBSERVING = frozenset(
    {
        "ci_waiting",
        "review_waiting",
        "merge_ready",
        "merge_pending",
        "integration_required",
        "closed_unmerged",
        "verification_blocked",
        "superseded",
        "blocked",
    }
)
PASSIVE = frozenset(
    {
        "validating",
        "reviewing",
        "review_branch_ready",
        "ci_diagnosing",
        "repairing",
        "repair_waiting",
        "repair_waiting_authority",
        "quality_failed",
    }
)


def gate(feedback, spec):
    latest = {}
    for row in feedback["checks"]:
        if (
            row["head"] != feedback["head"]
            or row["app_id"] not in spec["check_app_ids"]
            or row["name"] not in spec["required_checks"]
        ):
            continue
        key = row["name"], row["app_id"]
        version = int(row["id"]) if str(row["id"]).isdecimal() else str(row["id"])
        old = latest.get(key)
        if old is None or str(version).zfill(30) > str(old[0]).zfill(30):
            latest[key] = version, row
    checks = [item[1] for item in latest.values()]
    passing = {"success", "neutral", "skipped"}
    failed = any(
        c["status"] == "completed" and c["conclusion"] not in passing for c in checks
    )
    ci_ready = set(spec["required_checks"]) <= {c["name"] for c in checks} and all(
        c["status"] == "completed" and c["conclusion"] in passing for c in checks
    )
    reviews = review_check(feedback, spec)
    basis = {
        "head": feedback["head"],
        "base": feedback["base"],
        "source_project": feedback["source_project"],
        "source_branch": feedback["source_branch"],
        "base_project": feedback["base_project"],
        "base_branch": feedback["base_branch"],
        "state": feedback["state"],
        "draft": feedback["draft"],
        "merged": feedback["merged"],
        "checks": sorted(
            (c["name"], c["app_id"], c["status"], c["conclusion"]) for c in checks
        ),
        "reviews": reviews,
    }
    return {
        "ci_ready": ci_ready,
        "failed": failed,
        "review_gate": reviews,
        "hash": fingerprint(basis),
    }


def platform_mergeable(observed):
    return (not observed.get("draft") and observed.get("mergeable") is True
            and observed.get("mergeable_state") not in {"blocked", "behind", "dirty", "draft", "unknown"})


def observe(delivery, row):
    if not row.get("change_request") or row.get("next_merge", 0) > time.time():
        return False
    try:
        observed = delivery.adapter.metadata(row["change_request"])
    except Exception as error:
        from homebrew_harness.execution.execution_control import cleanup_scope

        if not delivery.stop.is_set():
            with cleanup_scope():
                delivery.store.read_failure(row["id"], "pr", error)
        return True
    delay = delivery.spec["merge"]["poll_seconds"]
    if row["state"] in PASSIVE and not observed["merged"]:
        delivery.store.observation(row["id"], observed, time.time() + delay)
        return False
    if (
        observed["head"] != row["candidate"]["commit"]
        or observed["source_branch"] != row["branch"]
        or observed["base_branch"] != delivery.spec["target_branch"]
    ):
        work = delivery.runtime.store.work(row["work_id"], delivery.ms.id)
        latest_id = work.get("changeset_id")
        if latest_id and latest_id != row["id"]:
            latest = delivery.store.get("changesets", latest_id)
            if (
                latest.get("change_request") == row["change_request"]
                and latest.get("candidate", {}).get("commit") == observed["head"]
            ):
                delivery.store.update(
                    "changesets",
                    row["id"],
                    state="superseded",
                    observation_terminal=True,
                    observed=observed,
                )
                return True
        delivery.store.update(
            "changesets",
            row["id"],
            state="verification_blocked"
            if observed["merged"]
            else "integration_required",
            observed=observed,
            next_merge=time.time() + delay,
            error="merged_unaccepted_version"
            if observed["merged"]
            else "pr_version_changed",
            foreign_merge=receipt(row["change_request"], observed, observed["head"])
            if observed["merged"]
            else None,
        )
        delivery.store.invalidate_merges(row["id"])
        return True
    if observed["merged"]:
        value = receipt(row["change_request"], observed, row["candidate"]["commit"])
        delivery.store.record_merge(row["id"], value)
        return True
    if observed["state"] == "closed":
        delivery.store.update(
            "changesets",
            row["id"],
            state="closed_unmerged",
            observed=observed,
            next_merge=time.time() + delay,
        )
        delivery.store.invalidate_merges(row["id"])
        return True
    if row["state"] == "closed_unmerged":
        delivery.store.update(
            "changesets",
            row["id"],
            state="ci_waiting",
            next_ci=0,
            ci_started=time.time(),
            next_merge=0,
        )
        return True
    delivery.store.observation(row["id"], observed, time.time() + delay)
    if delivery.spec.get("base_update") == "periodic":
        # Periodic integration records target drift without replacing the CI gate
        # or discarding current-head review and test evidence.
        if row["state"] == "merge_ready" and not platform_mergeable(observed):
            delivery.store.update("changesets", row["id"], state="review_waiting", next_ci=0,
                                  error="platform_merge_waiting")
            delivery.store.invalidate_merges(row["id"])
            return True
        return False
    if (
        row["state"] in {"ci_waiting", "review_waiting", "merge_ready"}
        and observed["base"] != row["candidate"]["target_base"]
    ):
        delivery.store.update(
            "changesets",
            row["id"],
            state="integration_required",
            error="target_base_changed",
            error_detail=("The PR target advanced. The published candidate and its fixed-base "
                          "quality evidence are retained; explicitly refresh delivery when integration is authorized."
                          if delivery.spec.get("base_update", "manual") == "manual" else
                          "The PR target advanced; automatic current-base integration is configured."),
            error_info=None, next_validation=0,
        )
        delivery.store.invalidate_merges(row["id"])
        return True
    return False


def verify_result(delivery, row):
    from .integration import prove
    from .quality import verify

    if row.get("next_merge", 0) > time.time():
        return
    value = row["merge"]
    identity = fingerprint([row["id"], value["head"], value["result_commit"]])
    directory = (
        delivery.runtime.store.root / ".harness/delivery/integrations" / identity
    )
    observation = {**value, "merged": True, "method": value.get("method")}
    from homebrew_harness.execution.execution_control import cleanup_scope

    with delivery.runtime.lock:
        delivery.preparing = True
    try:
        try:
            feedback = delivery.adapter.feedback(row["change_request"])
        except Exception as error:
            with cleanup_scope():
                delivery.store.read_failure(row["id"], "feedback", error)
            return
        delivery.store.clear_read_failure(row["id"], "feedback")
        delivery.store.clear_read_failure(row["id"], "pr")
        evaluation = gate(feedback, delivery.spec)
        if (
            feedback["head"] != value["head"]
            or feedback["result_commit"] != value["result_commit"]
            or not evaluation["ci_ready"]
            or not evaluation["review_gate"]["ready"]
        ):
            raise ValueError(
                "Merged PR lacks the required candidate CI or review evidence."
            )
        if delivery.spec["require_review"] and (
            not row.get("review")
            or any(f["severity"] == "blocking" for f in row["review"]["findings"])
        ):
            raise ValueError("Merged candidate lacks a passing independent review.")
        actual = prove(delivery.git, row["candidate"], observation, directory)
        work = delivery.runtime.store.work(row["work_id"], delivery.ms.id)
        # Verify the requirements accepted for this ChangeSet, including after
        # a later Work revision has made this delivery historical.
        work = {**work, "run_spec": {**work["run_spec"], "goal": row.get("goal")}}
        checked = verify(delivery, actual, work)
        if not checked["ok"]:
            raise ValueError("Merged result failed the original Goal.")
        delivery.store.complete_integration(row["id"], actual, checked)
    except Exception as error:
        if delivery.stop.is_set():
            return
        with cleanup_scope():
            delivery.store.update(
                "changesets",
                row["id"],
                state="verification_blocked",
                error=type(error).__name__,
                next_merge=time.time() + delivery.spec["merge"]["poll_seconds"],
            )
    finally:
        with cleanup_scope(), delivery.runtime.lock:
            delivery.preparing = False


def refresh_fence(delivery, row, conn, *, periodic_plan=None):
    """Do not replace a candidate while its external publication is uncertain."""
    from homebrew_harness.runtime.errors import boundary_error
    meta = delivery.runtime.store.guard(conn, delivery.runtime.header)
    current = delivery.store.get("changesets", row["id"], conn)
    work = delivery.store.current(current, conn)
    if current.get("frozen") != row.get("frozen") or current.get("merge"):
        raise ValueError("Delivery changed while refreshing the fixed candidate.")
    if periodic_plan is not None:
        from .periodic import eligible, has_risk

        schedule = current.get("integration_schedule") or {}
        if (meta["state"] != "running" or not eligible(delivery, current, work)
                or not delivery.ms.valid_authority(work)
                or schedule.get("state") != "selected" or schedule.get("selection") != periodic_plan
                or current["candidate"]["commit"] != periodic_plan["head"]
                or not has_risk(delivery.spec, current)):
            raise ValueError("Periodic integration selection no longer applies.")
    pending = conn.execute(
        "SELECT key FROM records WHERE section='service_actions' AND owner=? "
        "AND json_extract(value,'$.work_id')=? "
        "AND json_extract(value,'$.kind') IN ('publish_branch','ensure_change_request','merge_change_request') "
        "AND json_extract(value,'$.state') IN ('started','unknown') LIMIT 1",
        ("service:" + delivery.ms.id, row["work_id"]),
    ).fetchone()
    if pending:
        raise boundary_error(ValueError, "integration_effect_unknown",
            "Inspect the uncertain publication before refreshing its candidate.", action_id=pending[0])
    return current


def refresh_waiting(delivery, row):
    """Resume a target-change preparation on the existing delivery worker."""
    from homebrew_harness.execution.execution_control import cleanup_scope
    from .git import StaleDelivery
    try:
        refresh(delivery, row["id"])
    except StaleDelivery:
        raise
    except Exception as error:
        if delivery.stop.is_set():
            return
        with cleanup_scope():
            delivery.store.read_failure(row["id"], "integration", error)
            with delivery.ms.db.write() as conn:
                delivery.runtime.store.guard(conn, delivery.runtime.header)
                current = delivery.store.get("changesets", row["id"], conn)
                if (current["state"] == "integration_required"
                        and current["candidate"]["commit"] == row["candidate"]["commit"]):
                    current["next_validation"] = time.time() + delivery.spec["ci_poll_seconds"]
                    delivery.store.put(conn, "changesets", current)


def refresh(delivery, identity, *, periodic_plan=None):
    from homebrew_harness.execution.execution_control import (
        cleanup_scope,
        control_scope,
    )
    from homebrew_harness.execution.model_gateway import Deadline
    from .integration import refresh_candidate

    row = delivery.store.get("changesets", identity)
    from .store import scoped_repair
    if row["state"] == "repair_waiting":
        return delivery.store.renew_repair_request(row)
    if row["state"] == "failed" and scoped_repair(row):
        return delivery.store.retry_unstarted_repair(row)
    if row['state']=='failed':
        if row.get('candidate'):return delivery.store.retry_validation(row)
        return delivery.store.update('changesets',identity,state='queued',error=None,next_validation=0)
    if not row.get("change_request") and row.get("candidate"):
        return delivery.store.retry_validation(row)
    if row["state"] == "verification_blocked" and row.get("merge"):
        return delivery.store.update(
            "changesets", identity, state="merged_verifying", error=None, next_merge=0
        )
    if (row["state"] not in {
        "integration_required",
        "ci_waiting",
        "review_waiting",
        "merge_ready",
        "blocked",
        "closed_unmerged",
    } and not (periodic_plan is not None and row["state"] == "diagnosis_waiting")):
        raise ValueError("Refresh a waiting PR or a blocked integration verification.")
    delivery.store.current(row)
    fence_options = {"periodic_plan": periodic_plan} if periodic_plan is not None else {}
    with delivery.ms.db.write() as conn:
        refresh_fence(delivery, row, conn, **fence_options)
    with delivery.runtime.lock:
        if delivery.preparing:
            raise ValueError("Delivery already owns a slow preparation.")
        delivery.preparing = True
    try:
        with control_scope(
            Deadline.after(delivery.spec["gate_seconds"]),
            cancel_events=(delivery.stop,),
        ):
            observed = delivery.adapter.metadata(row["change_request"])
            if observed["merged"]:
                return delivery.store.record_merge(
                    identity,
                    receipt(
                        row["change_request"], observed, row["candidate"]["commit"]
                    ),
                )
            if (
                observed["state"] != "open"
                or observed["source_branch"] != row["branch"]
                or observed["base_branch"] != delivery.spec["target_branch"]
            ):
                raise ValueError(
                    "Reopen or restore the registered PR before refreshing."
                )
            if periodic_plan is not None:
                from .periodic import has_risk

                if observed["head"] != periodic_plan["head"] or not has_risk(delivery.spec, row, observed):
                    delivery.store.observation(identity, observed, time.time())
                    return row  # Observe the new eligibility before any local preparation.
                observed = {**observed, "base": periodic_plan["target"]}
            if (
                observed["head"] == row["candidate"]["commit"]
                and observed["base"] == row["candidate"]["target_base"]
            ):
                return delivery.store.update(
                    "changesets",
                    identity,
                    state="ci_waiting",
                    next_ci=0,
                    next_merge=0,
                    ci_started=time.time(),
                )
            attempts = row["attempts"] + 1
            directory = (
                delivery.runtime.store.root
                / ".harness/delivery/candidates"
                / row["id"]
                / str(attempts)
                / fingerprint([row["candidate"]["commit"], observed["head"], observed["base"],
                               delivery.spec["merge"].get("method")])
            )
            candidate, published = refresh_candidate(
                delivery.git,
                row["candidate"],
                observed,
                directory,
                linear=delivery.spec["merge"].get("method") == "rebase",
                **({"fixed_target": True} if periodic_plan is not None else {}),
            )
            with delivery.ms.db.write() as conn:
                current = refresh_fence(delivery, row, conn, **fence_options)
                history = {
                    k: row["candidate"][k]
                    for k in (
                        "commit",
                        "tree",
                        "target_base",
                        "content_hash",
                        "repo",
                        "workspace",
                    )
                }
                history["attempt"] = row["attempts"]
                history.update(quality=row.get("quality"), review=row.get("review"),
                               publication=row.get("publication"), frozen=row.get("frozen"),
                               ci=row.get("ci"), goal_evidence=row.get("goal_evidence"))
                conflicts = candidate.get("conflicts")
                current.update(
                    candidate=candidate,
                    candidate_history=[*current.get("candidate_history", []), history],
                    attempts=attempts,
                    state="ci_diagnosing" if conflicts else "validating",
                    quality=None,
                    review=None,
                    goal_evidence=None,
                    ci=None,
                    ci_diagnosis=None,
                    publication=None,
                    publication_feedback=None,
                    frozen=None,
                    revision=current["revision"] + 1,
                    publish_base=published,
                    review_commit=None,
                    next_merge=0,
                    next_ci=0,
                    error=None,
                    error_detail=None, error_info=None,
                )
                if conflicts:
                    current["ci"] = {"kind": "candidate_merge_conflict",
                        "head": candidate["commit"], "base": candidate["target_base"],
                        "previous_head": row["candidate"]["commit"], "conflicts": conflicts}
                    current.pop("ci_diagnosis", None)
                current.setdefault("read_errors", {}).pop("integration", None)
                if current.get("integration_schedule"):
                    from .periodic import after_preparation, now

                    current["integration_schedule"] = after_preparation(current, now())
                delivery.store.put(conn, "changesets", current)
                if conflicts:
                    delivery.ms.job(conn, "ci_triage", identity, current["revision"], {},
                                    identity + ":integration:" + candidate["commit"])
                delivery.ms.changed(conn, current["work_id"])
            delivery.store.invalidate_merges(identity)
            return current
    finally:
        with cleanup_scope(), delivery.runtime.lock:
            delivery.preparing = False
