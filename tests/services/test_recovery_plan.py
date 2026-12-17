import json
import unittest
from homebrew_harness.services.job_contracts import JobContract, work_context
from homebrew_harness.services.protocol import fingerprint
from tests.services.p2_fixture import completion
from tests.services import test_maintenance as fixture
from tests.runtime.test_interaction import eventually


class RecoveryPlan(unittest.TestCase):
    setUp=fixture.MaintenanceTests.setUp
    start=fixture.MaintenanceTests.start

    def test_paused_triage_waits_through_recovery_and_independent_conversation(self):
        service = self.start(auto=False, job_attempts=1)
        service.pause("all")
        work = service.work.submit("Inspect before proceeding.")
        work.pause()
        plan = work.plan_recovery(request_id="plan")
        other = service.converse("Question about another task.")
        sequence = []

        def respond(messages):
            job = next(json.loads(m["content"])["job"] for m in messages
                       if m["role"] == "user" and m["content"].startswith('{"job":'))
            sequence.append(job["kind"])
            if sequence == ["recovery_plan"]:
                return completion(tool="service_read", arguments={"kind": "work", "identity": work.id})
            result = self.peer.triage if job["kind"] == "triage" else {"text": "Done."}
            return completion(tool="service_propose", arguments={"proposal": json.dumps(result)})

        self.peer.model_response = respond
        service.resume()
        eventually(lambda: service.job(plan["job_id"])["state"] in {"completed", "stale"}, 10)
        self.assertEqual(sequence, ["recovery_plan", "conversation", "recovery_plan"])
        self.assertEqual(service.job(other["job_id"])["state"], "completed")
        row = service.store.work(work.id)
        store = service.runtime.maintenance.store
        self.assertEqual(row["recovery_plan"]["basis"], fingerprint(work_context(store, row)))
        self.assertFalse(store.has_waiter())
        work.resume()
        eventually(lambda: service.store.work(work.id).get("triage"), 10)
        self.assertEqual(sequence[-1], "triage")

    def test_late_triage_failure_leaves_paused_work_unchanged(self):
        service = self.start(auto=False, job_attempts=1)
        service.pause("all")
        store = service.runtime.maintenance.store
        work = service.work.submit("Pause during assessment.")
        triage = store.claim_job()
        work.pause()
        plan = work.plan_recovery()
        before = service.store.work(work.id)
        store.finish(triage, error=ValueError("Invalid proposal."))
        self.assertEqual(service.job(triage["id"])["state"], "failed")
        self.assertEqual(service.store.work(work.id), before)
        self.assertEqual(store.claim_job()["id"], plan["job_id"])

    def test_pause_after_triage_claim_prevents_late_application(self):
        service = self.start(auto=False, job_attempts=1)
        service.pause("all")
        store = service.runtime.maintenance.store
        work = service.work.submit("Pause during assessment.")
        triage = store.claim_job()
        result = service.runtime.maintenance.agent.run(triage)
        work.pause()
        plan = work.plan_recovery()
        before = service.store.work(work.id)
        store.finish(triage, result)
        self.assertEqual(service.store.work(work.id), before)
        self.assertEqual(store.claim_job()["id"], plan["job_id"])
        self.assertFalse(store.has_waiter())
        work.resume()
        resumed = store.claim_job()
        self.assertEqual(resumed["id"], triage["id"])
        self.assertEqual(resumed["attempts"], 1)

    def test_native_plan_keeps_same_paused_work_and_never_launches_a_run(self):
        service=self.start(auto=False);service.pause('all')
        work=service.work.submit('Preserve the existing feature.')
        work.pause()
        before=service.store.work(work.id)
        result=work.plan_recovery('Develop on the recorded branch; defer target integration.',revision=before['revision'],request_id='plan-one')
        self.assertFalse(result['execution_authorized'])
        self.assertEqual(work.plan_recovery('Develop on the recorded branch; defer target integration.',revision=before['revision'],request_id='plan-one'),result)
        service.resume()
        row=eventually(lambda: service.runtime.maintenance.store.job_get(result['job_id']) if service.runtime.maintenance.store.job_get(result['job_id'])['state']=='completed' else None,20)
        current=service.store.work(work.id)
        self.assertTrue(current['pause_requested']);self.assertEqual(current['run_id'],before['run_id'])
        self.assertEqual(current['requirements_revision'],before['requirements_revision'])
        self.assertFalse(current['recovery_plan']['execution_authorized'])
        self.assertIn('text',row['result'])
        request=next(r for r in self.peer.model_requests if 'recovery_plan' in json.dumps(r))
        self.assertIn('recorded branch',json.dumps(request))
        self.assertNotIn('write_file',{t['function']['name'] for t in request['tools']})

    def test_recovery_job_cannot_read_another_works_evidence(self):
        service=self.start(auto=False);service.pause('all')
        work=service.work.submit('Preserve existing work.');work.pause()
        other=service.work.submit('Unrelated work.')
        result=work.plan_recovery(request_id='one')
        job=service.runtime.maintenance.store.job_get(result['job_id'])
        contract=JobContract(service.runtime.maintenance.store,job)
        contract.authorize('work',work.id)
        with self.assertRaises(ValueError):contract.authorize('work',other.id)
