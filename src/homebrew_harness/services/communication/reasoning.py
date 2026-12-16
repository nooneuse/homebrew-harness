"""Lead assessment and bounded drafting inside the existing discussion job."""

import copy

from homebrew_harness.services.protocol import fingerprint
from homebrew_harness.services.phase_output import has_pr_snapshot, overview_signature, versions
from homebrew_harness.runtime.runtime_state import RecoveryRequired
from .spec import validate_proposal, validate_plan, open_questions


def assessment(store, job, raw, *, require_recipient=True):
    if not isinstance(raw, dict):
        raise ValueError("Assessment must be a complete proposal object.")
    value = copy.deepcopy(raw)
    required = value.pop("reply_required", True)
    if type(required) is not bool or value.get("communication") is not None:
        raise ValueError("Lead assessment cannot propose publication; reply_required must be Boolean.")
    value.pop("communication", None)
    for field in ("facts", "questions", "findings"):
        if field == "findings" and field not in job["input"]["projection"]:
            # Only an explicit assessment can fill in missing legacy findings.
            continue
        historical_only = (field == "findings" and not job["input"].get("review_id")
                           and job["input"].get("subject", {}).get("kind") == "change_request")
        value.setdefault(field, [] if historical_only else copy.deepcopy(job["input"]["projection"].get(field, [])))
    if value.get("draft") is None:
        value["draft"] = copy.deepcopy(job["input"]["projection"].get("draft"))
    if not require_recipient:
        for q in value.get("questions", []):
            q.setdefault("recipient", "requester")
    if any("recipient" not in q for q in value.get("questions", [])):
        raise ValueError("Lead assessment must explicitly classify each question recipient.")
    validate_proposal(value, store.policy)
    store.communication.validate_evidence(job, value)
    return {"proposal": value, "reply_required": required}


def restore_assessment(store, job, plan):
    return assessment(store, job, {**plan["proposal"], "reply_required": plan["reply_required"]})


def reply(plan, raw, store, job):
    if not isinstance(raw, dict):
        raise ValueError("Reply must be an object containing communication.")
    value = copy.deepcopy(plan["proposal"])
    for key, item in raw.items():
        if key != "communication" and (key not in value or value[key] != item):
            raise ValueError("Drafting cannot change the Lead assessment; submit only communication.")
    value["communication"] = raw.get("communication")
    if value["communication"] is not None:
        validate_plan(value["communication"])
        questions = open_questions(value, "requester")
        if questions and value["communication"].get("intent") == "clarify" and "question_ids" not in value["communication"]:
            raise ValueError("Draft clarification must name the requester question IDs it asks.")
    validate_proposal(value, store.policy)
    store.communication.validate_evidence(job, value)
    return value


def public(plan):
    value = plan["proposal"]
    if "reply_brief" in value:
        return {"next_step": value["next_step"],
                "reply_brief": copy.deepcopy(value["reply_brief"]),
                "public_questions": copy.deepcopy(open_questions(value, "requester"))}
    return {"next_step": value["next_step"], "facts": value.get("facts", []),
            "draft": value.get("draft"), "public_questions": open_questions(value, "requester"),
            **({"repair_plan": value["repair"]["plan"]} if value.get("repair") else {})}


def work_status(store, job):
    identity = job["input"].get("work_id")
    work = store.store.work(identity, store.id) if identity else None
    value = {"work_exists": work is not None, "state": work["state"] if work else None,
             "development_authorized": bool(work and work["state"] != "delivered" and store.valid_authority(work)),
             "execution_created": bool(work and work.get("run_id"))}
    if work and work.get("changeset_id"):
        from homebrew_harness.services.delivery.store import observed_merge

        row = store.db.get("service_changesets", work["changeset_id"])
        subject = job["input"].get("subject") or {}
        if (row and row["work_id"] == work["id"]
                and row["requirements_revision"] == work["requirements_revision"]
                and (subject.get("kind") != "change_request" or row.get("change_request") == subject)
                and (merge := observed_merge(row))):
            integration = row.get("integration") or {}
            value["merge"] = {"subject": merge["subject"], "head": merge["head"],
                              "result_commit": merge["result_commit"], "platform_merged": True,
                              "verified": row["state"] == "delivered" and integration.get("commit") == merge["result_commit"]}
    return value


def signature(job, project, binding):
    return {"input": fingerprint(job["input"]), "project": overview_signature(project),
            "model": binding.identity(), "policy": job["input"]["policy_hash"],
            "prompts": job.get("discussion_prompts", {}).get("signature"),
            **({"evidence_paths": "head_and_base"} if has_pr_snapshot(job) else {})}


def valid(record, project, binding, root, *, pr_snapshot=False):
    return bool(record and record["signature"]["project"] == overview_signature(project)
                and record["signature"]["model"] == binding.identity()
                and record.get("evidence", {}) == versions(root, record.get("evidence", {}), pr_snapshot=pr_snapshot))


def run(agent, job, project, deadline):
    store = agent.store
    job = {**job, "discussion_prompts": agent.discussion_prompts}
    draft = (agent.binding, agent.gateway)
    lead = agent.model_control.assessment()
    sig = signature(job, project, lead[0])
    current = store.job_get(job["id"])
    saved = current.get("discussion_assessment")
    root = agent.code_root() if project is not None else None
    plan = None
    cache_feedback = None
    if saved and saved["signature"] == sig and valid(
        saved, project, lead[0], root, pr_snapshot=has_pr_snapshot(job)
    ):
        try:
            plan = restore_assessment(store, job, saved["plan"])
        except RecoveryRequired:
            raise
        except (ValueError, KeyError, TypeError) as error:
            cache_feedback = agent.invalid_saved_output(error)
    if plan is None:
        if lead[0].identity() == agent.binding.identity():
            result = agent._execute(job, project=project, deadline=deadline, cache_feedback=cache_feedback)
            project = agent.project_context
            sig = signature(job, project, lead[0])
            raw = copy.deepcopy({k: v for k, v in result.items() if k != "communication"})
            for question in raw.get("questions", []):
                question.setdefault("recipient", "requester")
            plan = assessment(store, job, raw, require_recipient=False)
            record = {"signature": sig, "plan": plan, "evidence": agent.code_evidence}
            store.prepare_job(job, discussion_assessment=record)
            return result
        plan = agent._execute(job, project=project, stage="assessment", deadline=deadline,
                              selected=lead, cache_feedback=cache_feedback)
        project = agent.project_context
        sig = signature(job, project, lead[0])
        record = {"signature": sig, "plan": plan, "evidence": agent.code_evidence}
        store.prepare_job(job, discussion_assessment=record)
    if not plan["reply_required"]:
        return plan["proposal"]
    if lead[0].identity() == draft[0].identity():
        return agent._execute(job, project=project, deadline=deadline, selected=draft)
    return agent._execute(job, project=project, stage="reply", deadline=deadline, plan=plan, selected=draft)
