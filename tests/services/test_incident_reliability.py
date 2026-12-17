"""Complete observations, durable dispatch and per-occurrence diagnoses."""

import threading
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from homebrew_harness.platforms.contracts import ObjectRef
from homebrew_harness.services.operations import runtime as operations
from homebrew_harness.services.protocol import fingerprint
from tests.runtime.test_interaction import eventually
from tests.services.communication import test_flow as fixture


class IncidentTests(unittest.TestCase):
    setUp = fixture.CommunicationFlow.setUp
    start = fixture.CommunicationFlow.start

    def open_service(self, diagnose=False):
        # Skip the initial background sample. Drive subsequent observations
        # explicitly while the real operation worker processes its queue.
        started = threading.Event()
        with patch.object(operations.Operations, "observe", side_effect=started.set):
            self.service = self.start(
                operations={"health_seconds": 60, "diagnose_incidents": diagnose},
                poll_seconds=43200,
            )
            self.assertTrue(started.wait(5))
        self.manager = self.service.runtime.operations
        self.store = self.service.runtime.maintenance.store
        self.issue = {"code": "storage_space_low", "target": self.service.id}

    def observe(self, *issues):
        with patch.object(operations, "snapshot", return_value={"issues": issues}):
            self.manager.observe()

    def records(self, section):
        return list(self.service.store.runtime.items("service_" + section).values())

    def incidents(self):
        return [r for r in self.records("incidents") if r["state"] == "open"]

    def diagnoses(self):
        return [r for r in self.records("operations") if r["kind"] == "diagnose"]

    @contextmanager
    def hold_claims(self):
        # A claim that started before patching can still win the next write.
        # Wait for the worker to reach the gate before creating any operations.
        reached = threading.Event()
        with patch.object(self.manager, "claim", side_effect=reached.set):
            self.assertTrue(reached.wait(5))
            yield

    def wait_diagnoses(self, count):
        def finished():
            rows = self.diagnoses()
            self.assertLessEqual(len(rows), count)
            self.assertFalse([r for r in rows if r["state"] == "blocked"])
            if len(rows) == count and all(r["state"] == "completed" for r in rows):
                return rows
        return eventually(finished, 10)

    def test_changing_display_sample_never_resolves_an_unlisted_blocker(self):
        self.open_service()
        self.service.pause("all")
        store = self.store.communication
        rows = []
        with store.db.write() as conn:
            for number in range(1, 13):
                subject = ObjectRef("github", "primary", "example/project", "issue", str(number), number)
                row = store.new_discussion(subject.data(), "project")
                row.update(state="paused" if number <= 2 else "blocked", error="fixture")
                rows.append(store.put(conn, "discussions", row))
        self.manager.observe()
        old = {r["id"] for r in self.incidents()}
        self.assertEqual(len(old), 10)
        with store.db.write() as conn:
            for row in rows[:2]:
                store.put(conn, "discussions", {**row, "state": "blocked"})
        self.manager.observe()
        health = self.service.health()
        blocked = health["communication"]["blocked"]
        self.assertEqual((blocked["count"], len(blocked["examples"])), (12, 10))
        self.assertTrue(old <= {r["id"] for r in self.incidents()})
        self.assertEqual({r["issue"]["target"] for r in self.incidents()}, {r["id"] for r in rows})
        self.assertEqual(sum(i["code"] == "discussion_blocked" for i in health["issues"]), 12)
        with store.db.write() as conn:
            store.put(conn, "discussions", {**rows[-1], "state": "paused"})
        self.manager.observe()
        resolved = [r for r in self.records("incidents") if r["state"] == "resolved"]
        self.assertEqual([r["issue"]["target"] for r in resolved], [rows[-1]["id"]])
        self.assertFalse(self.peer.models)

    def test_all_unavailable_native_requests_are_observed(self):
        self.open_service()
        targets = [f"work_{i}" for i in range(12)]

        def unavailable_requests(*, unavailable):
            unavailable.extend(targets)
            return [], {}

        with patch.object(self.service.runtime, "native_requests", unavailable_requests):
            self.manager.observe()
        self.assertCountEqual([r["issue"]["target"] for r in self.incidents()], targets)

    def test_recurrence_gets_a_new_diagnosis_and_keeps_the_previous_receipt(self):
        self.open_service(True)
        self.peer.proposals = [{"text": "First."}, {"text": "Second."}]
        self.observe(self.issue)
        first, = self.wait_diagnoses(1)
        self.observe(self.issue)
        self.observe()
        self.observe(self.issue)
        self.observe(self.issue)
        self.assertEqual(len(self.diagnoses()), 2)
        self.wait_diagnoses(2)
        old = self.store.get("incidents", first["payload"]["id"])
        current, = self.incidents()
        self.assertNotEqual(old["id"], current["id"])
        self.assertEqual((old["state"], old["assessment"]["text"]), ("resolved", "First."))
        self.assertEqual(current["assessment"], {"text": "Second."})
        self.assertEqual(len(self.peer.models), 2)

    def test_late_assessment_cannot_cross_recovery(self):
        self.open_service(True)
        self.peer.hold = threading.Event()
        self.peer.proposals = [{"text": "Late."}, {"text": "Current."}]
        try:
            self.observe(self.issue)
            eventually(lambda: self.peer.models, 10)
            first, = self.diagnoses()
            self.observe()
            self.observe({**self.issue, "message": "New occurrence"})
        finally:
            self.peer.hold.set()
        eventually(lambda: self.manager.get(first["id"])["state"] == "completed", 10)
        self.assertNotIn("assessment", self.manager.get(first["id"])["result"])
        self.wait_diagnoses(2)
        self.assertEqual(self.incidents()[0]["assessment"], {"text": "Current."})
        self.assertNotIn("assessment", self.store.get("incidents", first["payload"]["id"]))

    def test_interruption_rolls_back_both_incident_and_automatic_dispatch(self):
        self.open_service(True)
        self.peer.proposals = [{"text": "Recovered."}]
        original = self.manager.put

        def interrupted(conn, row):
            result = original(conn, row)
            if row["kind"] == "diagnose" and row["state"] == "queued":
                raise OSError("interrupted before commit")
            return result

        with patch.object(self.manager, "put", interrupted):
            with self.assertRaisesRegex(OSError, "before commit"):
                self.observe(self.issue)
        self.assertEqual(self.incidents(), [])
        self.assertEqual(self.diagnoses(), [])
        self.observe(self.issue)
        self.observe(self.issue)
        self.wait_diagnoses(1)
        self.assertEqual(len(self.peer.models), 1)

    def legacy_incident(self):
        identity = "incident_" + fingerprint([self.issue["code"], self.issue["target"]])[:32]
        with self.store.db.write() as conn:
            self.store.put(conn, "incidents", {
                "id": identity, "issue": self.issue, "state": "open", "revision": 0, "created_at": 1,
            })
        return identity

    def test_legacy_open_incident_missing_dispatch_is_repaired_once(self):
        self.open_service(True)
        self.peer.proposals = [{"text": "Restored."}]
        identity = self.legacy_incident()
        self.observe(self.issue)
        self.observe(self.issue)
        self.assertEqual(len(self.diagnoses()), 1)
        self.wait_diagnoses(1)
        self.assertEqual(self.store.get("incidents", identity)["assessment"]["text"], "Restored.")

    def test_legacy_pending_diagnosis_is_not_dispatched_twice(self):
        self.open_service(True)
        self.peer.proposals = [{"text": "Already queued."}]
        identity = self.legacy_incident()
        with self.hold_claims():
            accepted = self.service.diagnose(identity, request_id="diagnose:" + identity)
            self.observe(self.issue)
            self.assertEqual([r["id"] for r in self.diagnoses()], [accepted["id"]])
        self.wait_diagnoses(1)
        self.assertEqual(len(self.peer.models), 1)

    def test_pre_upgrade_reused_id_skips_previous_operation_and_repairs_recurrence(self):
        self.open_service(True)
        self.peer.proposals = [{"text": "New occurrence."}]
        identity = self.legacy_incident()
        with self.hold_claims():
            old = self.service.diagnose(identity, request_id="diagnose:" + identity)
            with self.store.db.write() as conn:
                # The previous version reopened the same ID at revision zero.
                self.manager.put(conn, {**old, "created_at": 0})
            self.observe(self.issue)
        self.wait_diagnoses(2)
        self.assertEqual(self.manager.get(old["id"])["result"]["state"], "stale")
        self.assertEqual(self.incidents()[0]["assessment"]["text"], "New occurrence.")
        self.assertEqual(len(self.peer.models), 1)

    def test_operation_does_not_steal_a_reclaimed_diagnosis_job(self):
        self.open_service(True)
        self.service.pause("all")
        with self.hold_claims():
            self.observe(self.issue)
            queued, = self.diagnoses()
            target, = self.incidents()
            with self.store.db.write() as conn:
                self.store.job(conn, "incident", target["id"], target["revision"], {},
                               queued["id"] + ":incident")
            claimed = self.store.claim_job()
        operation, = self.wait_diagnoses(1)
        self.assertEqual(operation["result"], {"job_id": claimed["id"], "state": "running"})
        self.assertEqual(self.store.job_get(claimed["id"]), claimed)
        self.assertFalse(self.peer.models)
        self.store.finish(claimed, {"text": "Reclaimed."})
        self.assertEqual(self.incidents()[0]["assessment"]["text"], "Reclaimed.")

    def test_queued_diagnosis_survives_service_restart(self):
        self.open_service(True)
        self.peer.proposals = [{"text": "After restart."}]
        with self.hold_claims():
            self.observe(self.issue)
            queued, = self.diagnoses()
            self.service.stop()
            self.assertTrue(self.service.wait_closed(10))
        self.assertFalse(self.peer.models)
        with patch.object(operations, "snapshot", return_value={"issues": [self.issue]}):
            self.service = self.host.services.start(identity=self.service.id)
            self.addCleanup(self.service.wait_closed, 10)
            self.addCleanup(self.service.stop)
            completed, = self.wait_diagnoses(1)
        self.assertEqual(queued["id"], completed["id"])
        self.assertEqual(self.incidents()[0]["assessment"], {"text": "After restart."})
        self.assertEqual(len(self.peer.models), 1)

    def test_resolved_queued_diagnosis_is_skipped_before_model_call(self):
        self.open_service(True)
        with self.hold_claims():
            self.observe(self.issue)
            self.observe()
        skipped, = self.wait_diagnoses(1)
        self.assertEqual(skipped["result"]["state"], "stale")
        self.assertFalse(self.peer.models)

    def test_old_retry_and_late_failure_do_not_touch_a_new_occurrence(self):
        self.open_service()
        self.service.pause("all")
        self.observe(self.issue)
        old, = self.incidents()
        with self.store.db.write() as conn:
            for key in ("running", "queued"):
                self.store.job(conn, "incident", old["id"], old["revision"], {}, key)
        running = self.store.claim_job()
        self.observe()
        self.observe(self.issue)
        self.assertIsNone(self.store.claim_job())
        finished = self.store.finish(running, error=TimeoutError())
        self.assertEqual(finished["state"], "stale")
        self.assertEqual([r["state"] for r in self.records("jobs_model")], ["stale", "stale"])
        self.assertNotIn("error", self.incidents()[0])
        self.assertFalse(self.peer.models)
