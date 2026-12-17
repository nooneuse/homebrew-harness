"""Contributor invitations are public information, with independent work authority."""

import json
import unittest
from unittest.mock import patch

from homebrew_harness.services.communication.reasoning import public, reply
from homebrew_harness.services.communication.spec import validate_proposal
from tests.services.communication import test_reasoning as fixture


class ContributionQuestions(unittest.TestCase):
    setUp = fixture.DiscussionReasoning.setUp
    start = fixture.DiscussionReasoning.start
    models = fixture.DiscussionReasoning.models
    active = fixture.DiscussionReasoning.active

    def proposal(self, step="develop"):
        return {
            "next_step": step,
            "reason": "The feature is clear; optional collaboration can be arranged separately.",
            "alignment": "Fits the project goals.",
            "questions": [{
                "id": "offer-pr", "text": "Would you like to contribute a PR?",
                "recipient": "requester", "status": "open", "sources": [],
            }],
            "draft": {"text": "Add the bounded requested behavior.", "scope": "code",
                      "acceptance": "The registered checks confirm the requested behavior.",
                      "out_of_scope": "No unrelated API or infrastructure redesign."},
        }

    def communication(self, ids=None):
        return {"communication": {
            "kind": "post_comment", "intent": "followup",
            "body": "Would you like to contribute a PR? No pressure if you lack time; work can be arranged through the maintenance process.",
            "question_ids": ["offer-pr"] if ids is None else ids,
        }}

    def mixed(self, job, step="develop"):
        proposal = self.proposal(step)
        proposal["category"] = "bug"
        proposal["questions"].append({
            "id": "public-default", "text": "May we change the public default?",
            "recipient": "maintainer", "status": "open",
        })
        for question in proposal["questions"]:
            question["sources"] = job["input"]["events"]
        return proposal

    def test_combined_corrects_before_auto_grant_and_resumes_after_answer(self):
        service = self.start(maintenance={"auto_categories": ["bug"], "job_attempts": 1})
        service.pause("all")
        store, job = self.active(service)
        agent = service.runtime.maintenance.agent
        proposal = self.mixed(job)
        corrected = {**proposal, "next_step": "operator", "reason": "We need a policy decision."}
        self.peer.proposals = [proposal, corrected]
        saved = store.ms.finish(job, agent.run(job))
        self.assertEqual(saved["attempts"], 1)
        self.assertEqual(saved["phase_outputs"]["combined"]["candidate"], corrected)
        self.assertEqual(service.work.list()["items"], [])
        self.assertEqual(len(self.peer.models), 2)
        error, = [json.loads(m["content"])["error"] for m in self.peer.models[-1]["messages"]
                  if m["role"] == "tool"]
        self.assertIn("public-default", error)
        self.assertIn("operator", error)
        self.assertNotIn("offer-pr", error)
        request, = service.requests()
        self.assertEqual(request.kind, "discussion_information")
        self.assertIn("May we change the public default?", request.question)
        self.assertNotIn("contribute a PR", request.question)
        self.assertIn("May we change the public default?", service.inbox()["items"][0]["preview"])

        service.decide(request, "answer", text="Keep the existing default.")
        store.queue_round(store.get("discussions", job["target"]))
        later = store.ms.claim_job()
        self.assertEqual(later["input"]["operator_note"], "Keep the existing default.")
        self.assertEqual(later["input"]["projection"]["questions"][1]["status"], "open")
        resolved = self.mixed(job)
        resolved["questions"][1]["status"] = "resolved"
        self.peer.proposals = [resolved]
        store.ms.finish(later, agent.run(later))
        work, = service.work.list()["items"]
        self.assertEqual(service.store.work(work["id"])["authority"]["origin"], "host_policy")
        self.assertFalse(service.requests())
        self.assertFalse(self.peer.writes)

    def test_split_rechecks_inherited_questions_before_drafting(self):
        service, store, job = self.setup_round("operator")
        agent = service.runtime.maintenance.agent
        initial = self.mixed(job, "operator")
        initial["questions"][1]["status"] = "needs_explanation"
        self.peer.proposals = [{**initial, "reply_required": False}]
        store.ms.finish(job, agent.run(job))
        store, later = self.active(service, "Happy to test.", identity=2, kind="comment")
        inherited = {k: v for k, v in initial.items() if k != "questions"}
        self.peer.proposals = [{**inherited, "next_step": "develop"}, inherited, self.communication()]
        saved = store.ms.finish(later, agent.run(later))
        self.assertEqual([r["model"] for r in self.peer.models], ["planner", "planner", "planner", "writer"])
        self.assertEqual(saved["discussion_assessment"]["plan"]["proposal"]["next_step"], "operator")
        self.assertIn("public-default", str(self.peer.models[-2]["messages"]))
        self.assertNotIn("public-default", str(self.peer.models[-1]["messages"]))
        self.assertEqual({r.kind for r in service.requests()}, {"discussion_information", "communication_authority"})
        self.assertFalse(service.work.list()["items"])

    def test_clarification_can_still_reach_both_audiences(self):
        service, store, job = self.setup_round()
        proposal = self.mixed(job, "clarify")
        proposal["questions"].extend([
            {"id": "runner", "recipient": "maintainer", "status": "needs_explanation",
             "text": "Which runner can we use?"},
            {"id": "old", "recipient": "maintainer", "status": "resolved",
             "text": "Previous decision"},
        ])
        message = self.communication()
        message["communication"]["intent"] = "clarify"
        self.peer.proposals = [proposal, message]
        store.ms.finish(job, service.runtime.maintenance.agent.run(job))
        requests = {r.kind: r for r in service.requests()}
        self.assertEqual(set(requests), {"discussion_information", "communication_authority"})
        self.assertEqual(requests["discussion_information"].question.splitlines(), [
            "May we change the public default?", "Which runner can we use?",
        ])
        public_request = requests["communication_authority"]
        action = service.communication(public_request.arguments["action_id"])
        self.assertEqual(action["plan"]["question_ids"], ["offer-pr"])
        self.assertFalse(service.work.list()["items"])

    def test_cached_mixed_development_reaches_assessor_again(self):
        service, store, job = self.setup_round()
        agent = service.runtime.maintenance.agent
        corrected = {**self.mixed(job, "operator"), "reply_required": False}
        self.peer.proposals = [corrected, corrected]
        agent.run(job)
        saved = store.ms.job_get(job["id"])
        for plan in (saved["discussion_assessment"]["plan"], saved["phase_outputs"]["assessment"]["candidate"]):
            plan["proposal"]["next_step"] = "develop"
        store.ms.prepare_job(job, discussion_assessment=saved["discussion_assessment"],
                             phase_outputs=saved["phase_outputs"])
        result = agent.run(job)
        self.assertEqual(result["next_step"], "operator")
        self.assertIn("public-default", str(self.peer.models[-1]["messages"]))
        self.assertEqual(agent.run(job), result)
        self.assertEqual([r["model"] for r in self.peer.models], ["planner", "planner"])

    def test_apply_rejects_mixed_development_before_creating_any_records(self):
        service, store, job = self.setup_round()
        proposal = {**self.mixed(job), **self.communication()}
        before = store.get("discussions", job["target"])
        with self.assertRaisesRegex(ValueError, "public-default"):
            store.ms.finish(job, proposal)
        self.assertEqual(store.get("discussions", job["target"]), before)
        self.assertFalse(service.work.list()["items"])
        self.assertFalse(service.requests())
        self.assertFalse(service.communication_actions()["items"])

    def test_recovery_reassesses_a_legacy_pending_requirement_only_once(self):
        service, store, job = self.setup_round()
        store.ms.finish(job, self.proposal())
        request, = service.requests()
        # Reconstruct the projection stored by the old develop path.
        with store.db.write() as conn:
            row = store.get("discussions", job["target"], conn)
            row["projection"]["questions"] = self.mixed(job)["questions"]
            store.put(conn, "discussions", row)
        with self.assertRaisesRegex(ValueError, "public-default"):
            with store.db.write() as conn:
                store.accept_requirements(conn, row, row["projection"]["draft"], "bug")
        store.recover()
        store.recover()
        self.assertEqual(store.ms.get("decisions", request.ref.id)["state"], "stale")
        current = store.get("discussions", job["target"])
        self.assertEqual(current["state"], "ready_to_assess")
        self.assertEqual(current["analysis_epoch"], row["analysis_epoch"] + 1)
        self.assertEqual(current["projection"], row["projection"])
        self.assertFalse(service.work.list()["items"])

    def setup_round(self, step="develop"):
        self.models()
        service = self.start(model_profile="reply")
        service.pause("all")
        store, job = self.active(service, body="Please add the feature described here. Its desired behavior is fully specified.")
        proposal = self.proposal(step)
        proposal["questions"][0]["sources"] = job["input"]["events"]
        self.peer.proposals = [proposal, self.communication()]
        return service, store, job

    def test_open_invitation_can_accompany_ready_requirement(self):
        proposal = self.proposal()
        validate_proposal(proposal, {"scopes": {"code": {}}})
        self.assertEqual(public({"proposal": proposal})["public_questions"], proposal["questions"])
        self.assertEqual(proposal["next_step"], "develop")

    def test_two_models_invite_unvolunteered_author_without_granting_work(self):
        service, store, job = self.setup_round()
        result = service.runtime.maintenance.agent.run(job)
        self.assertEqual([r["model"] for r in self.peer.models], ["planner", "writer"])
        self.assertEqual(result["next_step"], "develop")
        self.assertEqual(result["questions"][0]["recipient"], "requester")
        self.assertIn("offer-pr", str(self.peer.models[1]["messages"]))
        store.ms.finish(job, result)
        kinds = {r.kind for r in service.requests()}
        self.assertEqual(kinds, {"discussion_requirements", "communication_authority"})
        self.assertEqual(service.work.list()["items"], [])
        self.assertEqual(self.peer.writes, [])

    def test_resource_decision_stays_internal_beside_public_invitation(self):
        service, store, job = self.setup_round("operator")
        proposal = self.peer.proposals[0]
        proposal["questions"].append({
            "id": "ci-access", "text": "Can the operator provision the required runner access?",
            "recipient": "maintainer", "status": "open", "sources": job["input"]["events"],
        })
        result = service.runtime.maintenance.agent.run(job)
        self.assertEqual(result["communication"]["question_ids"], ["offer-pr"])
        saved = {"proposal": proposal}
        self.assertEqual([q["id"] for q in public(saved)["public_questions"]], ["offer-pr"])
        invalid = self.communication(["ci-access"])
        with self.assertRaisesRegex(ValueError, "open requester"):
            reply(saved, invalid, store.ms, job)
        store.ms.finish(job, result)
        self.assertIn("discussion_information", {r.kind for r in service.requests()})
        self.assertEqual(self.peer.writes, [])

    def test_obsolete_invitation_retires_the_pending_requirements_decision(self):
        service, store, job = self.setup_round()
        store.ms.finish(job, service.runtime.maintenance.agent.run(job))
        requests = {r.kind: r for r in service.requests()}
        approval = requests["communication_authority"]
        requirements = requests["discussion_requirements"]
        service.decide(approval, "approve")
        worker = service.runtime.maintenance.communication
        with patch.object(worker, "rows", return_value=[]), patch.dict(store.ms.policy, job_turns=8):
            service.resume()
            worker.execute(service.communication(approval.arguments["action_id"]))
            self.assertEqual(service.discussion(job["target"])["state"], "ready_to_assess")
            self.assertEqual(store.ms.get("decisions", requirements.ref.id)["state"], "stale")
            self.assertEqual(store.ms.get("decisions", approval.ref.id)["state"], "approved")
            self.assertFalse(service.requests())
            health = service.health()
            self.assertEqual(health["decisions"]["unavailable"], 0)
            self.assertFalse(health["waiting_for_operator"])
        self.assertFalse(self.peer.writes)

    def test_answer_cancels_an_authorized_invitation_in_backoff(self):
        service, store, job = self.setup_round("operator")
        store.ms.finish(job, service.runtime.maintenance.agent.run(job))
        requests = {r.kind: r for r in service.requests()}
        approval = requests["communication_authority"]
        service.decide(approval, "approve")
        action_id = approval.arguments["action_id"]
        worker = service.runtime.maintenance.communication
        with patch.object(worker, "rows", return_value=[]):
            service.resume()
            store.check_publication(service.communication(action_id), TimeoutError())
            self.assertEqual(service.health()["communication"]["retrying"]["count"], 1)
            service.decide(requests["discussion_information"], "answer", text="Use the existing runner.")
            action = service.communication(action_id)
            self.assertEqual(action["state"], "superseded")
            self.assertIsNone(action["authorization"])
            self.assertEqual(store.ms.get("decisions", approval.ref.id)["state"], "approved")
            self.assertEqual(service.health()["communication"]["retrying"]["count"], 0)
        self.assertFalse(self.peer.writes)

    def test_drafter_cannot_invent_contribution_question(self):
        service, store, job = self.setup_round()
        plan = {"proposal": {**self.proposal(), "questions": []}}
        with self.assertRaisesRegex(ValueError, "open requester"):
            reply(plan, self.communication(), store.ms, job)

    def followup(self, willing):
        service, store, job = self.setup_round("discuss")
        agent = service.runtime.maintenance.agent
        store.ms.finish(job, agent.run(job))
        body = "I can contribute a PR and expect it next week." if willing else "I do not have time to contribute a PR."
        store, later = self.active(service, body=body, identity=2, kind="comment")
        proposal = self.proposal("wait" if willing else "develop")
        proposal["questions"][0].update(status="resolved", sources=later["input"]["events"])
        proposal["facts"] = [{"id": "contribution-intent", "text": body,
                                "sources": later["input"]["events"]}]
        self.peer.proposals = [proposal, self.communication([])]
        result = agent.run(later)
        store.ms.finish(later, result)
        self.assertEqual(result["questions"][0]["status"], "resolved")
        self.assertEqual(result["facts"][0]["text"], body)
        self.assertEqual(service.work.list()["items"], [])
        self.assertEqual(self.peer.writes, [])
        return service, result

    def test_declined_invitation_does_not_decline_requirement(self):
        service, result = self.followup(False)
        self.assertEqual(result["next_step"], "develop")
        self.assertIn("discussion_requirements", {r.kind for r in service.requests()})

    def test_volunteering_is_a_fact_not_work_authority(self):
        service, result = self.followup(True)
        self.assertEqual(result["next_step"], "wait")
        self.assertNotIn("discussion_requirements", {r.kind for r in service.requests()})
