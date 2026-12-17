"""Correct invalid discussion outputs and keep late failures local to their jobs."""

import json
import threading
import unittest
from unittest.mock import patch

from homebrew_harness.platforms.contracts import ObjectRef, SourceEvent
from homebrew_harness.runtime.runtime_state import RecoveryRequired
from homebrew_harness.services.communication import reasoning
from homebrew_harness.services.job_contracts import JobContract
from homebrew_harness.services.maintenance_store import MaintenanceStore
from tests.runtime.test_interaction import eventually
from tests.services.communication import test_reasoning as fixture
from tests.services.communication import test_remediation as review


WAIT = {"next_step": "wait", "reason": "Waiting for information.", "alignment": "Within scope."}
DRAFT = {"text": "Add the requested option.", "scope": "code", "acceptance": "The option works."}
THREAD = {"kind": "reply_thread", "intent": "followup", "body": "Thanks.", "thread_id": "900"}


class RoundRecovery(unittest.TestCase):
    setUp = fixture.DiscussionReasoning.setUp
    start = fixture.DiscussionReasoning.start
    active = fixture.DiscussionReasoning.active
    models = fixture.DiscussionReasoning.models
    discussion = review.Remediation.discussion
    pr = review.Remediation.pr
    claim_pr_round = review.Remediation.claim_pr_round

    def paused(self, *, split=False, **options):
        if split:
            self.models()
            options["model_profile"] = "reply"
        service = self.start(**options)
        service.pause("all")
        store, job = self.active(service)
        return service, store, job, service.runtime.maintenance.agent

    def comment(self, store, job):
        subject = ObjectRef(**job["input"]["subject"])
        item = SourceEvent(ObjectRef("github", "primary", "example/project", "comment", "901"),
                           subject, "901", {"body": "More details.", "metadata": {"thread_id": 900}})
        store.ingest("project", [item, item], subject.scope())
        return store.get("discussions", job["target"])

    def test_combined_corrects_both_errors_without_retrying_the_job(self):
        _, store, job, agent = self.paused()
        self.peer.proposals = [
            {**WAIT, "next_step": "develop"},
            {**WAIT, "communication": THREAD},
            WAIT,
        ]
        result = agent.run(job)
        self.assertEqual(len(self.peer.models), 3)
        messages = self.peer.models[-1]["messages"]
        errors = [json.loads(m["content"])["error"] for m in messages if m["role"] == "tool"]
        self.assertIn("host scope", errors[0])
        self.assertIn("observed discussion history", errors[1])
        saved = store.ms.finish(job, result)
        self.assertEqual(saved["attempts"], 1)
        self.assertEqual(saved["phase_outputs"]["combined"]["candidate"], WAIT)
        self.assertEqual(saved["state"], "completed")
        self.assertEqual(self.peer.writes, [])

    def test_split_corrects_each_stage_without_repeating_the_other(self):
        _, store, job, agent = self.paused(split=True)
        self.peer.proposals = [
            {**WAIT, "next_step": "develop", "draft": {**DRAFT, "scope": None}},
            {**WAIT, "next_step": "develop", "draft": DRAFT},
            {"communication": THREAD}, {"communication": None},
        ]
        result = agent.run(job)
        self.assertEqual(agent.run(job), result)
        self.assertEqual([req["model"] for req in self.peer.models], ["planner", "planner", "writer", "writer"])
        def guidance(request):
            return next(tool["function"]["description"] for tool in request["tools"]
                        if tool["function"]["name"] == "service_propose")
        self.assertIn("For develop", guidance(self.peer.models[0]))
        self.assertNotIn("For develop", guidance(self.peer.models[-1]))
        self.assertIn("thread_id", guidance(self.peer.models[-1]))
        saved = store.ms.finish(job, result)
        self.assertEqual(saved["discussion_assessment"]["plan"]["proposal"]["draft"], DRAFT)
        self.assertIsNone(saved["phase_outputs"]["reply"]["candidate"]["communication"])
        self.assertEqual(self.peer.writes, [])

    def test_omitted_draft_reuses_accepted_projection_but_an_incomplete_replacement_fails(self):
        service, store, job, agent = self.paused()
        store.ms.finish(job, {**WAIT, "draft": DRAFT})
        store, job = self.active(service, "Proceed.", 2, "comment")
        develop = {**WAIT, "next_step": "develop"}
        contract = JobContract(store.ms, job)
        with self.assertRaisesRegex(ValueError, "host scope"):
            contract.validate({**develop, "draft": {**DRAFT, "scope": None}})
        self.peer.proposals = [develop]
        self.assertEqual(store.ms.finish(job, agent.run(job))["state"], "completed")
        decision, = service.requests()
        self.assertEqual(decision.arguments["candidate"], DRAFT)
        self.assertEqual(len(self.peer.models), 1)

    def test_legacy_invalid_assessment_cannot_bypass_phase_validation(self):
        _, store, job, agent = self.paused(split=True)
        self.peer.proposals = [{**WAIT, "reply_required": False}, {**WAIT, "reply_required": False}]
        agent.run(job)
        saved = store.ms.job_get(job["id"])
        for plan in (saved["discussion_assessment"]["plan"], saved["phase_outputs"]["assessment"]["candidate"]):
            plan["proposal"]["next_step"] = "develop"
        store.ms.prepare_job(job, discussion_assessment=saved["discussion_assessment"],
                             phase_outputs=saved["phase_outputs"])
        with patch("homebrew_harness.services.maintenance_store.backoff", return_value=0):
            store.ms.finish(job, error=ValueError("Previous attempt failed."))
        retry = store.ms.claim_job()
        result = agent.run(retry)
        self.assertIn("host scope", str(self.peer.models[-1]["messages"]))
        self.assertEqual(result["next_step"], "wait")
        self.assertEqual(agent.run(retry), result)
        self.assertEqual([r["model"] for r in self.peer.models], ["planner", "planner"])

    def test_storage_error_during_cache_check_preserves_the_valid_output(self):
        _, store, job, agent = self.paused(split=True)
        self.peer.proposals = [{**WAIT, "reply_required": False}]
        first = agent.run(job)
        with patch.object(store, "validate_evidence", side_effect=RecoveryRequired("Storage offline")):
            with self.assertRaises(RecoveryRequired):
                agent.run(job)
        self.assertEqual(agent.run(job), first)
        self.assertEqual(len(self.peer.models), 1)

    def test_valid_assessment_cache_keeps_planner_errors_out_of_the_reply(self):
        _, store, job, agent = self.paused(split=True)
        self.peer.proposals = [WAIT, {"communication": None}, {"communication": None}]
        result = agent.run(job)
        saved = store.ms.job_get(job["id"])
        saved["discussion_assessment"]["plan"]["proposal"]["next_step"] = "develop"
        saved["phase_outputs"].pop("reply")
        store.ms.prepare_job(job, discussion_assessment=saved["discussion_assessment"],
                             phase_outputs=saved["phase_outputs"], phase_checkpoints={})
        self.assertEqual(agent.run(job), result)
        self.assertEqual([r["model"] for r in self.peer.models], ["planner", "writer", "writer"])
        self.assertNotIn("Saved phase output", str(self.peer.models[-1]["messages"]))

    def test_apply_retry_reuses_valid_phases_and_corrects_only_an_invalid_reply(self):
        _, store, job, agent = self.paused(split=True)
        self.peer.proposals = [WAIT, {"communication": None}, {"communication": None}]
        result = agent.run(job)
        with patch("homebrew_harness.services.maintenance_store.backoff", return_value=0):
            store.ms.finish(job, result=result, error=RecoveryRequired("Temporary storage failure"))
        retry = store.ms.claim_job()
        self.assertEqual(agent.run(retry), result)
        self.assertEqual(len(self.peer.models), 2)
        outputs = store.ms.job_get(job["id"])["phase_outputs"]
        outputs["reply"]["candidate"]["communication"] = THREAD
        store.ms.prepare_job(retry, phase_outputs=outputs)
        self.assertEqual(agent.run(retry), result)
        self.assertEqual([req["model"] for req in self.peer.models], ["planner", "writer", "writer"])
        self.assertIn("observed discussion history", str(self.peer.models[-1]["messages"]))
        self.assertEqual(self.peer.writes, [])

    def test_thread_must_exist_in_the_frozen_round(self):
        _, store, job, _ = self.paused()
        row = self.comment(store, job)
        proposal = {**WAIT, "communication": THREAD}
        with self.assertRaisesRegex(ValueError, "observed discussion history"):
            JobContract(store.ms, job).validate(proposal)
        old = store.ms.finish(job, error=ValueError("Retryable old error"))
        self.assertEqual(old["state"], "stale")
        new = store.queue_round(row, force=True)
        self.assertEqual(new["input"]["seq"], 2)
        self.assertEqual(JobContract(store.ms, new).validate(proposal), proposal)
        self.assertIsNone(store.queue_round(row, force=True))

    def test_frozen_publication_constraints_are_correctable_before_caching(self):
        _, store, job, agent = self.paused(enabled_actions=["post_comment", "submit_review"])
        self.peer.proposals = [
            {**WAIT, "communication": THREAD},
            {**WAIT, "communication": {"kind": "submit_review", "intent": "review_feedback",
                                       "body": "A review.", "event": "COMMENT"}},
            {**WAIT, "communication": {"kind": "post_comment", "intent": "own_pr_reply",
                                       "body": "An update."}},
            WAIT,
        ]
        result = agent.run(job)
        self.assertEqual(len(self.peer.models), 4)
        self.assertEqual(store.ms.finish(job, result)["result"], WAIT)
        self.assertFalse(store.page("communication_actions")["items"])

    def test_pr_checks_use_frozen_snapshot_and_effective_findings(self):
        _, did, communication = self.pr()
        store = communication.store
        job = self.claim_pr_round(store, did)
        contract = JobContract(store.ms, job)
        plan = {"kind": "submit_review", "intent": "approve_review", "event": "APPROVE", "body": "Approved."}
        approval = {**WAIT, "communication": plan}
        finding = {"id": "open", "text": "Check the result.", "status": "open"}
        with self.assertRaisesRegex(ValueError, "unresolved"):
            contract.validate({**approval, "findings": [finding]})
        job["input"]["projection"]["findings"] = [finding]
        with self.assertRaisesRegex(ValueError, "unresolved"):
            contract.validate(approval)
        resolved = {**approval, "findings": []}
        self.assertEqual(contract.validate(resolved), resolved)
        snapshot = store.get("review_snapshots", job["input"]["review_id"])
        with patch.object(store, "get", return_value={**snapshot, "coverage": {"complete": False}}):
            with self.assertRaisesRegex(ValueError, "complete coverage"):
                contract.validate(resolved)
        with patch.dict(store.policy, require_tests_for_approval=True):
            with self.assertRaisesRegex(ValueError, "test evidence"):
                contract.validate(resolved)
        comment = {"path": "src/value.py", "side": "RIGHT", "line": 999, "body": "Check."}
        with self.assertRaisesRegex(ValueError, "outside the fixed diff"):
            contract.validate({**resolved, "communication": {**plan, "comments": [comment]}})
        with patch.dict(job["input"], review_id=None):
            with self.assertRaisesRegex(ValueError, "fixed code snapshot"):
                contract.validate(resolved)
        self.assertEqual(self.peer.writes, [])

    def test_missing_findings_stay_unknown_until_explicitly_assessed(self):
        _, did, communication = self.pr()
        store = communication.store
        with store.db.write() as conn:
            row = store.get("discussions", did, conn)
            del row["projection"]["findings"]
            store.put(conn, "discussions", row)
        job = self.claim_pr_round(store, did)
        plan = reasoning.assessment(store.ms, job, WAIT)
        approval = {"kind": "submit_review", "intent": "approve_review", "event": "APPROVE", "body": "Approved."}
        with self.assertRaisesRegex(ValueError, "explicit findings"):
            reasoning.reply(plan, {"communication": approval}, store.ms, job)
        store.ms.finish(job, WAIT)
        next_job = self.claim_pr_round(store, did)
        contract = JobContract(store.ms, next_job)
        with self.assertRaisesRegex(ValueError, "explicit findings"):
            contract.validate({**WAIT, "communication": approval})
        resolved = {**WAIT, "communication": approval, "findings": []}
        self.assertEqual(contract.validate(resolved), resolved)
        self.assertEqual(store.ms.finish(next_job, resolved)["state"], "completed")
        self.assertEqual(store.get("discussions", did)["projection"]["findings"], [])
        self.assertEqual(self.peer.writes, [])

    def test_missing_legacy_findings_allow_ordinary_comments(self):
        _, store, job, _ = self.paused()
        del job["input"]["projection"]["findings"]
        contract = JobContract(store.ms, job)
        comment = {"kind": "post_comment", "intent": "followup", "body": "Thanks."}
        for fields in ({}, {"findings": []}):
            proposal = {**WAIT, "communication": comment, **fields}
            self.assertEqual(contract.validate(proposal), proposal)

    def test_restart_after_budget_change_resumes_the_pending_discussion(self):
        self.peer.issue()
        with patch.object(MaintenanceStore, "claim_job", return_value=None):
            service = self.start()
            did = self.discussion(service)
            old = eventually(lambda: service.discussion(did).get("last_job"), 10)
            self.assertEqual(service.job(old)["state"], "queued")
            service.stop()
            self.assertTrue(service.wait_closed(10))
        service.store.configure_stopped_budgets(
            service.id, {"maintenance": {"job_turns": 8}},
            service.store.get(service.id)["revision"], "change-budget",
        )
        resumed = self.host.services.start(identity=service.id)
        self.addCleanup(resumed.wait_closed, 10)
        self.addCleanup(resumed.stop)
        eventually(lambda: resumed.discussion(did)["processed_seq"] == 1, 10)
        self.assertEqual(resumed.job(old)["state"], "stale")
        self.assertEqual(resumed.discussion(did)["state"], "waiting_participant")
        self.assertEqual(len(self.peer.models), 1)

    def test_reverting_the_budget_cannot_reuse_a_stale_round(self):
        _, store, first, _ = self.paused()
        with patch("homebrew_harness.services.maintenance_store.backoff", return_value=0):
            store.ms.finish(first, error=ValueError("Retry later."))

        def replace(old):
            self.assertIsNone(store.ms.claim_job())
            self.assertEqual(store.ms.job_get(old["id"])["state"], "stale")
            row = store.get("discussions", old["target"])
            self.assertEqual((row["state"], row["ready_after"]), ("ready_to_assess", 0))
            self.assertEqual(row["analysis_epoch"], old["input"]["epoch"] + 1)
            return store.queue_round(row, force=True)

        with patch.dict(store.ms.policy, job_turns=8):
            second = replace(first)
        third = replace(second)
        self.assertNotEqual(first["id"], third["id"])
        claimed = store.ms.claim_job()
        self.assertEqual(claimed["id"], third["id"])
        self.assertEqual(store.ms.finish(claimed, WAIT)["state"], "completed")
        self.assertIsNone(store.ms.claim_job())

    def test_policy_drift_wakes_only_the_discussion_owned_by_the_failed_job(self):
        _, store, job, _ = self.paused()
        original = store.ms.policy["job_turns"]
        for turns, error, expected in [(8, ValueError("Retry later."), "stale"), (original, TimeoutError(), "failed")]:
            with patch.dict(store.ms.policy, job_turns=turns):
                old = store.ms.finish(job, error=error)
                self.assertEqual(old["state"], expected)
                row = store.get("discussions", job["target"])
                self.assertEqual((row["state"], row["ready_after"]), ("ready_to_assess", 0))
                store.queue_round(row, force=True)
                job = store.ms.claim_job()
                current = store.get("discussions", job["target"])
                with store.db.write() as conn:
                    store.ms.fail_target(conn, old)
                self.assertEqual(store.get("discussions", job["target"]), current)
        self.assertEqual(store.ms.finish(job, WAIT)["state"], "completed")

    def test_late_failure_cannot_block_new_comment_in_live_service(self):
        self.peer.issue()
        self.peer.hold = threading.Event()
        self.peer.proposals = [{**WAIT, "next_step": "develop"}, WAIT]
        service = self.start(maintenance={"job_turns": 1, "job_attempts": 1})
        self.addCleanup(self.peer.hold.set)
        eventually(lambda: self.peer.models, 10)
        did = self.discussion(service)
        old = service.discussion(did)["last_job"]
        self.peer.answer("Please also cover offline use.")
        eventually(lambda: service.discussion(did)["seq"] == 2, 10)
        self.peer.hold.set()
        eventually(lambda: service.discussion(did)["processed_seq"] == 2, 15)
        self.assertEqual(service.job(old)["state"], "failed")
        self.assertEqual(service.discussion(did)["state"], "waiting_participant")
        self.assertEqual(len(self.peer.models), 2)
        self.assertEqual(self.peer.writes, [])

    def test_new_input_replaces_a_queued_retry_without_waiting_for_backoff(self):
        service, store, job, _ = self.paused()
        with patch("homebrew_harness.services.maintenance_store.backoff", return_value=3600):
            failed = store.ms.finish(job, error=ValueError("Transient failure."))
        self.assertEqual(failed["state"], "queued")
        retry, = service.health()["communication"]["retrying"]["examples"]
        self.assertEqual(retry["job_id"], job["id"])
        self.assertEqual(retry["next_attempt"], failed["next_attempt"])
        row = self.comment(store, job)
        new = store.queue_round(row, force=True)
        self.assertEqual(store.ms.job_get(job["id"])["state"], "stale")
        self.assertEqual(store.ms.claim_job()["id"], new["id"])
        self.assertEqual(store.ms.finish(new, WAIT)["state"], "completed")
        self.assertFalse(service.health()["communication"]["retrying"]["count"])
        self.assertIsNone(store.ms.claim_job())

    def test_claim_rechecks_the_basis_and_a_current_failure_still_blocks(self):
        service, store, job, _ = self.paused()
        with patch("homebrew_harness.services.maintenance_store.backoff", return_value=0):
            store.ms.finish(job, error=ValueError("Retry later."))
        row = self.comment(store, job)
        self.assertIsNone(store.ms.claim_job())
        self.assertEqual(store.ms.job_get(job["id"])["state"], "stale")
        self.assertEqual(store.get("discussions", job["target"]), row)
        store.queue_round(row, force=True)
        current = store.ms.claim_job()
        store.ms.finish(current, error=TimeoutError())
        self.assertEqual(store.get("discussions", job["target"])["state"], "blocked")
        health = service.health()
        self.assertTrue(health["waiting_for_operator"])
        issue = next(i for i in health["issues"] if i["code"] == "discussion_blocked")
        self.assertEqual(issue["job_id"], current["id"])
        self.assertEqual(issue["occurrences"], 1)
        service.control_discussion(job["target"], "assess")
        self.assertEqual(service.health()["communication"]["blocked"]["count"], 0)

    def test_pause_reopen_and_snapshot_change_survive_terminal_failure(self):
        service, store, job, _ = self.paused()
        service.control_discussion(job["target"], "pause", request_id="pause")
        store.ms.finish(job, error=TimeoutError())
        row = store.get("discussions", job["target"])
        self.assertEqual(row["state"], "paused")
        service.control_discussion(row["id"], "reopen", request_id="reopen")
        store.queue_round(row, force=True)
        second = store.ms.claim_job()
        service.control_discussion(row["id"], "assess", request_id="assess")
        store.ms.finish(second, error=TimeoutError())
        self.assertEqual(store.get("discussions", row["id"])["state"], "ready_to_assess")
        store.queue_round(row, force=True)
        third = store.ms.claim_job()
        with store.db.write() as conn:
            latest = store.get("discussions", row["id"], conn)
            latest.update(review_id="new_snapshot", state="ready_to_assess")
            store.put(conn, "discussions", latest)
        store.ms.finish(third, error=TimeoutError())
        self.assertEqual(store.get("discussions", row["id"]), latest)

    def test_related_maintenance_failures_only_update_their_own_revision(self):
        _, store, _, _ = self.paused()
        with store.db.write() as conn:
            for kind, section in (("audit", "audits"), ("incident", "incidents"),
                                  ("upgrade_assessment", "upgrade_plans")):
                record = store.ms.put(conn, section, {"id": kind, "revision": 2, "state": "reviewing"})
                job = {"id": "job_" + kind, "kind": kind, "target": kind, "revision": 1, "error": "late"}
                store.ms.fail_target(conn, job)
                self.assertEqual(store.ms.get(section, kind, conn), record)
                store.ms.fail_target(conn, {**job, "revision": 2, "error": "current"})
                self.assertEqual(store.ms.get(section, kind, conn)["error"], "current")
