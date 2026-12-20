"""Opt-in Supervisor coordination through the ordinary service queue and receipts."""

import threading
import time
import unittest
from unittest.mock import Mock, patch

from homebrew_harness import ServiceSpec
from homebrew_harness.services import supervisor_coordination as coordination
from homebrew_harness.services.job_contracts import JobContract
from homebrew_harness.services.operations import incidents
from homebrew_harness.services.operations.runtime import Operations
from homebrew_harness.services.protocol import fingerprint
from tests.runtime.test_interaction import eventually
from tests.services import test_supervisor as fixture

SLEEP = fixture.SLEEP


class CoordinationFixture:
    setUp = fixture.SupervisorTests.setUp
    start = fixture.SupervisorTests.start
    completed = fixture.SupervisorTests.completed
    seed = fixture.SupervisorTests.seed
    change = fixture.SupervisorTests.change

    def hold(self, obj, name):
        gate = patch.object(obj, name, return_value=None)
        gate.start()
        self.addCleanup(gate.stop)

    def open(self, *, automatic=False, **options):
        # Do not let the initial background poll observe half the test setup.
        started = threading.Event()
        with patch.object(Operations, "observe", side_effect=started.set):
            self.service = self.start(operations={"supervisor": True, "supervisor_coordination": True,
                                                  "health_seconds": 60, **options},
                                      maintenance={"job_attempts": 1, "job_turns": 3}, poll_seconds=43200)
            self.assertTrue(started.wait(5))
        self.runtime = self.service.runtime
        self.manager = self.runtime.operations
        self.store = self.runtime.maintenance.store
        self.claim = self.store.claim_job
        # Drive the real admission and settlement paths at deterministic times.
        self.tick = self.runtime._tick
        self.hold(self.runtime, "_tick")
        if not automatic:
            self.hold(self.store, "claim_job")

    def work(self, name, priority=10, **changes):
        with self.store.db.write() as conn:
            work = self.runtime.store.enqueue(conn, self.service.id, name, name, priority=priority)
            work.update(authority=dict(requirements_revision=0, scope="code", origin="operator", revoked=False,
                                       expires_at=time.time() + 3600, policy=fingerprint(self.store.policy)))
            return self.store.put(conn, "work", dict(work, **changes))

    def question(self, name):
        proposal = dict(disposition="needs_info", plan=name, scope="code")
        work = self.work(name, state="needs_info", triage=proposal, triage_revision=0)
        with self.store.db.write() as conn:
            return self.store.work_request(conn, work, proposal)["id"]

    def shift(self):
        self.manager.observe()
        job = self.claim()
        self.assertIsNotNone(job, self.service.supervisor_status())
        self.assertEqual(job["kind"], "supervisor")
        return job

    def settle(self, job, *actions):
        result = self.store.finish(job, dict(SLEEP, actions=list(actions)))
        self.assertEqual(result["state"], "completed")
        return result["result"]["receipts"]

    def preference(self, work, kind="defer"):
        return dict(kind=kind, work_id=work["id"], reason="Same migration", expires_at=time.time() + 120)

    def plan(self, work):
        return dict(kind="plan_recovery", work_id=work["id"], reason="Inspect the prior attempt")

    def assert_quiet(self):
        status = self.service.supervisor_status()
        self.manager.observe()
        self.assertEqual(self.service.supervisor_status()["epoch"], status["epoch"])


class CoordinationTests(CoordinationFixture, unittest.TestCase):
    def test_explicit_opt_in_and_closed_contract(self):
        for policy in ({"supervisor_coordination": True}, {"supervisor": True, "supervisor_coordination": 1}):
            with self.assertRaises(ValueError):
                ServiceSpec(str(self.project), profile="repository_maintenance", operations=policy)
        self.open()
        work = self.work("first")
        job = self.shift()
        contract = JobContract(self.store, job)
        valid = self.preference(work)
        for action in [dict(valid, kind="approve"), dict(valid, execute=True), dict(valid, work_id="elsewhere"),
                       dict(valid, expires_at=job["input"]["observed_at"] + 3601),
                       dict(valid, expires_at=True), dict(valid, expires_at=time.time() - 1),
                       dict(kind="release", work_id=work["id"], directive_id="operator", reason="x"),
                       dict(kind="plan_recovery", work_id=work["id"], reason="x"),
                       dict(kind="diagnose", incident_id="other", reason="x")]:
            with self.subTest(action=action), self.assertRaises(ValueError):
                contract.validate(dict(SLEEP, actions=[action]))
        with self.assertRaises(ValueError):
            contract.validate(dict(SLEEP, actions=[valid, valid]))
        readonly = dict(job, input=dict(job["input"], coordination=False))
        with self.assertRaises(ValueError):
            JobContract(self.store, readonly).validate(dict(SLEEP, actions=[valid]))
        self.assertEqual(self.store.get("work", work["id"]), work)

    def test_order_and_deferral_preserve_authority_priority_and_shared_admission(self):
        self.open()
        a, b, c, high = self.work("a"), self.work("b"), self.work("c"), self.work("high", 20)
        job = self.shift()
        receipts = self.settle(job, self.preference(a), self.preference(c, "prefer"))
        self.assertEqual([r["state"] for r in receipts], ["applied", "applied"])
        self.assertEqual(coordination.ready(self.runtime), [high, c, b])
        with patch.object(self.runtime, "_tick_work") as advance:
            self.tick()
            self.assertEqual(advance.call_args.args[1], high)
        self.assertIsNone(self.runtime._admit_run(a))
        self.assertEqual(self.store.get("work", a["id"]), a)
        item = next(row for row in self.service.overview(section="work")["items"] if row["id"] == a["id"])
        self.assertEqual(item["waiting_on"], "supervisor")
        self.assertEqual(item["directive"]["id"], receipts[0]["directive_id"])
        self.manager.observe()
        self.assertFalse(self.store.has_waiter())
        with patch.object(coordination.time, "time", return_value=time.time() + 180):
            self.assertEqual(coordination.ready(self.runtime), [high, a, b, c])
        self.assertEqual(self.store.get("work", c["id"]), c)

    def test_release_requires_own_exact_directive_and_never_resumes_user_pause(self):
        self.open()
        a, b = self.work("a"), self.work("b")
        holds = self.settle(self.shift(), self.preference(a), self.preference(b))
        self.work("new input")
        job = self.shift()
        release = dict(kind="release", work_id=a["id"], reason="Dependency cleared",
                       directive_id=holds[0]["directive_id"])
        with self.assertRaises(ValueError):
            JobContract(self.store, job).validate(dict(SLEEP, actions=[dict(release, directive_id="old")]))
        self.service.work.get(b["id"]).pause()
        receipt = self.settle(job, release, dict(release, work_id=b["id"], directive_id=holds[1]["directive_id"]))
        self.assertEqual([r["state"] for r in receipt], ["applied", "stale"])
        self.assertIn(a, coordination.ready(self.runtime))
        self.assertTrue(self.store.get("work", b["id"])["pause_requested"])

    def test_revoked_authority_and_late_revisions_do_not_block_other_actions(self):
        self.open()
        a, b, c = self.work("a"), self.work("b"), self.work("c")
        job = self.shift()
        with self.store.db.write() as conn:
            self.store.put(conn, "work", dict(a, revision=1))
            self.store.put(conn, "work", dict(b, authority=dict(b["authority"], revoked=True)))
        receipts = self.settle(job, *(self.preference(w) for w in (a, b, c)))
        self.assertEqual([r["state"] for r in receipts], ["stale", "stale", "applied"])
        self.assertEqual([w["id"] for w in coordination.ready(self.runtime)], [a["id"], b["id"]])

    def test_paused_service_rejects_late_actions(self):
        self.open()
        work = self.work("a")
        job = self.shift()
        self.service.pause("execution")
        self.assertEqual(self.settle(job, self.preference(work))[0]["state"], "stale")
        self.assertEqual(coordination.ready(self.runtime), [work])

    def test_recovery_is_planning_only_and_a_second_plan_cannot_replace_it(self):
        self.open()
        work = self.work("paused", pause_requested=True)
        action = dict(kind="plan_recovery", work_id=work["id"], reason="Preserve existing changes")
        receipt, = self.settle(self.shift(), action)
        self.assertFalse(receipt["execution_authorized"])
        self.assert_quiet()
        plan = self.claim()
        self.assertEqual(plan["id"], receipt["job_id"])
        self.assert_quiet()
        self.assertFalse(plan["input"]["execute_requested"])
        model_input = JobContract(self.store, plan).input()
        self.assertNotIn("operator_request", model_input)
        self.assertEqual(model_input["supervisor_suggestion"], action["reason"])
        self.store.finish(plan, {"text": "Inspect prior CI."})
        current = self.store.get("work", work["id"])
        self.assertTrue(current["pause_requested"])
        self.assertFalse(current["recovery_plan"]["execute_requested"])
        self.assertIsNone(current["run_id"])
        next_shift = self.shift()
        self.assertIn("Inspect prior CI.", str(next_shift["input"]["facts"]))
        with self.assertRaises(ValueError):
            JobContract(self.store, next_shift).validate(dict(SLEEP, actions=[action]))

    def test_internal_diagnosis_reuses_incident_dispatch_and_rejects_duplicates(self):
        self.open()
        self.hold(self.manager, "claim")
        discussion = self.seed()
        self.change(discussion, state="blocked", error="failure")
        job = self.shift()
        blocker = next(row for row in job["input"]["facts"] if row.get("incident_id"))
        action = dict(kind="diagnose", incident_id=blocker["incident_id"], reason="Investigate blockage")
        receipt, = self.settle(job, action)
        operation = self.manager.get(receipt["operation_id"])
        self.assertEqual(operation["kind"], "diagnose")
        self.assertEqual(operation["payload"]["id"], action["incident_id"])
        self.assertEqual(self.store.get("incidents", action["incident_id"])["diagnosis_operation_id"], operation["id"])
        self.assert_quiet()
        running = self.manager.update(operation, state="running")
        self.assert_quiet()
        with patch("homebrew_harness.services.agent.ServiceAgent.run", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                self.manager.perform(running)
        followup = self.shift()
        self.assertTrue(any(r.get("diagnosis_error") for r in followup["input"]["facts"]))
        with self.assertRaises(ValueError):
            JobContract(self.store, followup).validate(dict(SLEEP, actions=[action]))

    def test_historical_run_needs_cleanup_before_planning(self):
        self.open()
        work = self.work("failed", state="failed", pause_requested=True, run_id="prior")
        run = dict(id="prior", status="failed", cleanup_complete=False)
        with patch.object(self.runtime, "child_for") as child:
            child.return_value.run_store.get.return_value = run
            job = self.shift()
            action = self.plan(work)
            with self.assertRaises(ValueError):
                JobContract(self.store, job).validate(dict(SLEEP, actions=[action]))
            self.store.finish(job, SLEEP)
            run["cleanup_complete"] = True
            receipt, = self.settle(self.shift(), action)
            self.assertEqual(receipt["state"], "applied")
            self.assert_quiet()
            plan = self.claim()
            self.assertEqual(plan["input"]["current_run"]["id"], "prior")
            self.assertFalse(plan["input"]["execute_requested"])
            self.assert_quiet()
            self.store.finish(plan, error=ValueError("planning failed"))
            followup = self.shift()
            self.assertIn("failed", [r.get("recovery_state") for r in followup["input"]["facts"]])

    def test_unavailable_recovery_evidence_only_invalidates_affected_actions(self):
        self.open()
        retired = self.work("retired", state="review", pause_requested=True, run_id="old",
                            run_workspace=str(self.project))
        missing = self.work("requirements", pause_requested=True, requirements_id="req")
        broken = self.work("unreadable", state="failed", pause_requested=True, run_id="broken")
        other = self.work("ready")
        with self.store.db.write() as conn:
            self.store.put(conn, "requirements", {"id": "req"})
        child = Mock()
        child.run_store.get.side_effect = lambda i: dict(id=i, status="failed", cleanup_complete=True)
        with patch.object(self.runtime, "child_for", return_value=child):
            job = self.shift()
            with self.store.db.write() as conn:
                self.store.put(conn, "work", dict(retired, retired_workspaces=[str(self.project)]))
                conn.execute("DELETE FROM records WHERE section='service_requirements' AND key='req'")
            child.run_store.get.reset_mock()
            child.run_store.get.side_effect = ValueError("missing Run")
            note = dict(target=other["id"], evidence=other["id"], reason="Check", check_when="Ready")
            result = self.store.finish(job, dict(SLEEP, memory=[note], actions=[
                self.plan(retired), self.plan(missing), self.plan(broken), self.preference(other)]))
            self.assertEqual([r["state"] for r in result["result"]["receipts"]],
                             ["stale", "stale", "stale", "applied"])
            child.run_store.get.assert_called_once_with("broken")
            status = self.service.supervisor_status()
            self.assertEqual((status["cursor"], status["memory"]), (job["revision"], [note]))
            facts = self.shift()["input"]["facts"]
            unavailable = [r for r in facts if r["section"] == "work" and r.get("recovery_unavailable")]
            self.assertEqual({r["id"] for r in unavailable}, {retired["id"], missing["id"], broken["id"]})
            self.assertFalse(any(r["planning_eligible"] for r in unavailable))

    def test_run_lost_after_settlement_sample_does_not_abort_shift(self):
        self.open()
        work = self.work("active", state="in_progress", pause_requested=True, run_id="prior")
        self.addCleanup(self.runtime.store.update_work, self.runtime.header, work["id"], state="failed")
        other = self.work("other")
        with patch.object(self.runtime, "child_for") as child:
            child.return_value.requests.list.return_value = []
            run = dict(id="prior", status="paused", cleanup_complete=True)
            read = child.return_value.run_store.get
            read.return_value = run
            job = self.shift()
            read.side_effect = [run, OSError("lost after sample")]
            results = self.settle(job, self.plan(work), self.preference(other))
            self.assertEqual([r["state"] for r in results], ["stale", "applied"])
            self.assertNotIn("recovery_request", self.store.get("work", work["id"]))
            self.assertEqual(self.service.supervisor_status()["cursor"], job["revision"])

    def test_brief_via_model_http_preserves_each_inbox_reference(self):
        self.open(automatic=True)
        ids = [self.question("First?"), self.question("Second?")]
        before = self.service.inbox()
        brief = dict(kind="brief", decision_ids=ids, summary="Related changes password=abcdefghijklmnop")
        self.peer.proposals = [dict(SLEEP, actions=[brief])]
        self.manager.observe()
        status = self.completed(1)
        result = status["last_brief"]
        self.assertEqual(result["refs"], [next(r["ref"] for r in before["items"] if r["ref"]["id"] == i) for i in ids])
        self.assertNotIn("abcdefghijklmnop", str(result))
        self.assertEqual(self.service.inbox(), before)
        self.assertFalse(self.peer.writes)
        self.assertIn("plan_recovery", str(self.peer.models[0]["messages"]))
        self.manager.observe()
        self.assertEqual(self.service.supervisor_status(), status)

    def test_brief_never_silently_drops_a_changed_reference(self):
        self.open()
        ids = [self.question("First?"), self.question("Second?")]
        job = self.shift()
        with self.store.db.write() as conn:
            row = self.store.get("decisions", ids[0], conn)
            self.store.put(conn, "decisions", dict(row, revision=1))
        receipt, = self.settle(job, dict(kind="brief", decision_ids=ids, summary="Review both"))
        self.assertEqual(receipt["state"], "stale")
        self.assertIsNone(self.service.supervisor_status()["last_brief"])

    def test_rollback_does_not_leave_an_unreceipted_directive(self):
        self.open()
        work = self.work("one")
        job = self.shift()
        with patch("homebrew_harness.services.supervisor_events.commit", side_effect=RuntimeError("rollback")):
            with self.assertRaises(RuntimeError):
                self.settle(job, self.preference(work))
        self.assertEqual(coordination.ready(self.runtime), [work])
        self.assertEqual(self.service.supervisor_status()["cursor"], 0)
        self.settle(job, self.preference(work))
        self.assertEqual(coordination.ready(self.runtime), [])

    def test_resolved_incident_cannot_trigger_late_diagnosis(self):
        self.open()
        self.hold(self.manager, "claim")
        discussion = self.seed()
        self.change(discussion, state="blocked", error="offline")
        job = self.shift()
        issue = next(row for row in job["input"]["facts"] if row.get("incident_id"))
        self.change(discussion, state="waiting_participant")
        receipt, = self.settle(job, dict(kind="diagnose", incident_id=issue["incident_id"], reason="Check"))
        self.assertEqual(receipt["state"], "stale")
        self.assertFalse(self.store.get("incidents", issue["incident_id"]).get("diagnosis_operation_id"))

    def test_operator_diagnosis_in_progress_prevents_duplicate_dispatch(self):
        self.open()
        self.hold(self.manager, "claim")
        self.change(self.seed(), state="blocked", error="offline")
        job = self.shift()
        identity = next(r["incident_id"] for r in job["input"]["facts"] if r.get("incident_id"))
        with self.store.db.write() as conn:
            self.manager._queue(conn, "manual", "diagnose", {"id": identity}, diagnosis_basis=0)
        receipt, = self.settle(job, dict(kind="diagnose", incident_id=identity, reason="Check"))
        self.assertEqual(receipt["state"], "stale")
        self.assertEqual(list(self.runtime.store.runtime.items("service_operations")), ["manual"])

    def test_manual_diagnosis_is_visible_only_for_current_evidence(self):
        self.open()
        self.hold(self.manager, "claim")
        self.change(self.seed(), state="blocked", error="offline")
        incidents.record(self.manager, self.manager.health_snapshot()["issues"])
        identity = next(iter(self.runtime.store.runtime.items("service_incidents")))
        operation = self.manager.enqueue("diagnose", {"id": identity}, "manual")
        action = dict(kind="diagnose", incident_id=identity, reason="Check")
        job = self.shift()
        blocker = next(r for r in job["input"]["facts"] if r.get("incident_id") == identity)
        self.assertEqual(blocker["diagnosis_operation_id"], operation["id"])
        with self.assertRaises(ValueError):
            JobContract(self.store, job).validate(dict(SLEEP, actions=[action]))
        self.store.finish(job, SLEEP)
        self.manager.update(operation, state="running", waiting_job_id="retry")
        self.assert_quiet()
        page = self.service.overview(section="blockers")
        self.assertIn(operation["id"], [r.get("diagnosis_operation_id") for r in page["items"]])
        with self.store.db.write() as conn:
            incident = self.store.get("incidents", identity, conn)
            self.store.put(conn, "incidents", dict(incident, diagnosis_basis=1, revision=1))
        receipt, = self.settle(self.shift(), action)
        self.assertEqual(receipt["state"], "applied")
        self.assertNotEqual(receipt["operation_id"], operation["id"])

    def test_diagnosis_rechecks_every_expanded_row_independent_of_order(self):
        self.open()
        self.hold(self.manager, "claim")
        for name in ("first", "second"):
            self.work(name, workspace_sync={"state": "pending"})
        job = self.shift()
        rows = [r for r in job["input"]["facts"] if r.get("code") == "workspace_synchronization_pending"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(coordination._targets(rows), coordination._targets(reversed(rows)))
        action = dict(kind="diagnose", incident_id=rows[0]["incident_id"], reason="Check")
        self.runtime.store.update_work(self.runtime.header, rows[0]["work_id"], workspace_sync={"state": "conflict"})
        self.assertEqual(self.settle(job, action)[0]["state"], "stale")
        self.assertEqual(self.settle(self.shift(), action)[0]["state"], "applied")
        self.assert_quiet()

    def test_delivery_inspection_losing_one_action_invalidates_diagnosis(self):
        self.open()
        self.hold(self.manager, "claim")
        work = self.work("delivery", state="review")
        with self.store.db.write() as conn:
            for name in ("first", "second"):
                self.store.put(conn, "actions", dict(id=name, state="unknown",
                                                    work_id=work["id"], changeset_id="candidate"))
        job = self.shift()
        rows = [r for r in job["input"]["facts"] if r.get("code") == "delivery_inspection_required"]
        self.assertEqual(len(rows), 2)
        with self.store.db.write() as conn:
            first = self.store.get("actions", rows[0]["action_id"], conn)
            self.store.put(conn, "actions", dict(first, state="completed"))
        action = dict(kind="diagnose", incident_id=rows[0]["incident_id"], reason="Inspect delivery")
        self.assertEqual(self.settle(job, action)[0]["state"], "stale")
        followup = self.shift()
        self.assertIn(rows[0]["action_id"], [r.get("action_id") for r in followup["input"]["removed"]])

    def test_dispatch_only_acknowledges_its_own_changes(self):
        self.open()
        self.hold(self.manager, "claim")
        self.change(self.seed(), state="blocked", error="offline")
        work = self.work("paused", pause_requested=True)
        job = self.shift()
        incident = next(r["incident_id"] for r in job["input"]["facts"] if r.get("incident_id"))
        other = self.work("arrived during shift")
        receipts = self.settle(job, self.plan(work), dict(kind="diagnose", incident_id=incident, reason="Check"))
        self.assertEqual([r["state"] for r in receipts], ["applied", "applied"])
        self.manager.observe()
        status = self.service.supervisor_status()
        self.assertEqual(status["epoch"], job["revision"] + 1)
        data = self.store.job_get(status["job_id"])["input"]
        self.assertEqual([data["facts"][i].get("id") for i in data["changed"]], [other["id"]])

    def test_receipts_survive_supersession_then_leave_the_model_preview(self):
        self.open()
        work = self.work("one")
        receipt, = self.settle(self.shift(), self.preference(work))
        self.work("two")
        superseded = self.shift()
        self.work("three")
        self.manager.observe()
        self.assertEqual(self.store.finish(superseded, SLEEP)["state"], "stale")
        current = self.claim()
        for job in (superseded, current):
            preview = JobContract(self.store, job).input()
            self.assertEqual(preview["prior_receipts"][0]["directive_id"], receipt["directive_id"])
        self.store.finish(current, SLEEP)
        self.work("four")
        self.assertEqual(JobContract(self.store, self.shift()).input()["prior_receipts"], [])
        self.assertEqual(self.service.supervisor_status()["receipts"], [receipt])

    def test_revision_alone_does_not_wake_but_still_invalidates_action(self):
        self.open()
        work = self.work("first")
        job = self.shift()
        self.runtime.store.update_work(self.runtime.header, work["id"], run_workspace=str(self.project))
        self.assert_quiet()
        self.assertEqual(self.settle(job, self.preference(work))[0]["state"], "stale")
        self.assert_quiet()

    def test_missing_runtime_cannot_apply_actions(self):
        self.open()
        work = self.work("one")
        job = self.shift()
        with patch.object(self.store, "service_runtime", None):
            self.assertEqual(self.settle(job, self.preference(work))[0]["state"], "stale")
        self.assertEqual(coordination.ready(self.runtime), [work])

    def test_checkouts_keep_existing_deferral_but_new_authority_drops_it(self):
        self.open()
        work = self.work("blocked")
        self.settle(self.shift(), self.preference(work))
        prepared = self.runtime.store.update_work(self.runtime.header, work["id"], run_workspace="prepared")
        self.assertIsNone(self.runtime._admit_run(prepared))
        updated = self.runtime.store.update_work(self.runtime.header, work["id"],
                                                 authority=dict(work["authority"], expires_at=time.time()+1800))
        self.assertEqual(coordination.ready(self.runtime), [updated])

    def test_open_operator_recovery_request_cannot_be_superseded(self):
        self.open()
        work = self.work("paused", pause_requested=True)
        job = self.shift()
        with self.store.db.write() as conn:
            operator = self.store.request_recovery(conn, dict(id=work["id"], revision=work["revision"],
                                                   text="Operator instructions"), "operator", None)
        receipt, = self.settle(job, dict(kind="plan_recovery", work_id=work["id"], reason="Check"))
        self.assertEqual(receipt["state"], "stale")
        self.assertEqual(self.store.get("work", work["id"])["recovery_request"]["job_id"], operator["job_id"])

    def test_defer_expiring_in_flight_is_not_installed(self):
        self.open()
        work = self.work("one")
        job = self.shift()
        with patch.object(coordination.time, "time", return_value=job["input"]["observed_at"] + 120):
            action = dict(self.preference(work), expires_at=job["input"]["observed_at"] + 60)
            receipt, = self.settle(job, action)
            self.assertEqual(receipt["state"], "stale")
        self.assertEqual(coordination.ready(self.runtime), [work])

    def test_diagnosis_runs_through_operations_and_returns_to_the_next_shift(self):
        self.open(automatic=True)
        self.change(self.seed(), state="blocked", error="offline")
        incidents.record(self.manager, self.manager.health_snapshot()["issues"])
        identity = next(iter(self.runtime.store.runtime.items("service_incidents")))
        action = dict(kind="diagnose", incident_id=identity, reason="Inspect the stalled thread")
        self.peer.proposals = [dict(SLEEP, actions=[action]), {"text": "Inspect the source token."}, SLEEP]
        self.manager.observe()
        receipt = self.completed(1)["receipts"][0]
        op = receipt["operation_id"]
        eventually(lambda: self.manager.get(op)["state"] == "completed", 12)
        self.manager.observe()
        current = self.completed(2)
        data = self.store.job_get(current["job_id"])["input"]
        self.assertIn("Inspect the source token.", str(data["facts"]))
        self.assertEqual(data["prior_receipts"][0]["operation_id"], op)
        self.manager.observe()
        self.assertEqual(len(self.peer.models), 3)
        self.assertFalse(self.peer.writes)

    def test_temporary_hold_survives_restart_without_replaying_proposal(self):
        self.open()
        work = self.work("deferred")
        receipt, = self.settle(self.shift(), self.preference(work))
        self.assertEqual(coordination.ready(self.runtime), [])
        self.service.stop()
        self.assertTrue(self.service.wait_closed(8))
        resumed = self.host.services.start(identity=self.service.id)
        self.addCleanup(lambda: (resumed.close(), resumed.wait_closed(8)))
        resumed.runtime.operations.observe()
        self.assertEqual(coordination.ready(resumed.runtime), [])
        self.assertEqual(resumed.supervisor_status()["receipts"], [receipt])
        self.assertEqual(resumed.supervisor_status()["epoch"], 1)
        self.assertFalse(self.peer.models)

    def test_automatic_diagnosis_already_owns_the_incident(self):
        self.open(diagnose_incidents=True)
        self.hold(self.manager, "claim")
        self.change(self.seed(), state="blocked", error="offline")
        job = self.shift()
        issue = next(row for row in job["input"]["facts"] if row.get("incident_id"))
        self.assertIn("diagnosis_operation_id", issue)
        with self.assertRaises(ValueError):
            JobContract(self.store, job).validate(dict(SLEEP, actions=[
                dict(kind="diagnose", incident_id=issue["incident_id"], reason="Check")
            ]))
