"""Only proven pre-write failures can retain a communication authorization."""

import time
import unittest
from unittest.mock import patch

import httpx

from homebrew_harness.platforms.http import RemoteFailure
from homebrew_harness.services.communication.publication import read_failure
from homebrew_harness.services.communication.runtime import CommunicationRuntime
from tests.runtime.test_interaction import eventually
from tests.services.communication import test_flow as fixture
from tests.services.communication import test_remediation


QUESTION = {"kind": "post_comment", "intent": "clarify", "body": "Which behavior?"}


class PublicationRecovery(unittest.TestCase):
    setUp = fixture.CommunicationFlow.setUp
    start = fixture.CommunicationFlow.start
    discussion = fixture.CommunicationFlow.discussion
    action = test_remediation.Publication.action

    def authorized(self):
        service, did, plan, request = self.action()
        worker = service.runtime.maintenance.communication
        # Drive this worker explicitly while keeping the service and its health checks live.
        paused = patch.object(worker, "rows", return_value=[])
        paused.start()
        self.addCleanup(paused.stop)
        service.decide(request, "approve")
        return service, worker, service.communication(plan["id"])

    def test_three_timeouts_then_restart_sends_once_without_new_approval(self):
        self.peer.issue()
        self.peer.proposals = [{"next_step": "clarify", "reason": "Clarify.", "alignment": "In scope.",
                                "communication": QUESTION}]
        original = CommunicationRuntime.freshness

        def offline(worker, row):
            if row["state"] == "awaiting_publication":
                raise TimeoutError("Offline")
            return original(worker, row)

        with patch.object(CommunicationRuntime, "freshness", offline):
            service = self.start(auto=True, poll_seconds=43200)
            did = self.discussion(service)
            aid = eventually(lambda: service.discussion(did).get("last_action"), 10)
            eventually(lambda: service.communication(aid).get("preflight_failures", 0) >= 3, 15)
            action = service.communication(aid)
            self.assertEqual(action["state"], "queued")
            self.assertEqual(action["authorization"], "host_policy")
            self.assertEqual(action["attempts"], 0)
            self.assertFalse(self.peer.writes)
            health = service.health()
            self.assertFalse(health["waiting_for_operator"])
            self.assertTrue(health["ready"])
            retry = health["communication"]["retrying"]["examples"][0]
            self.assertEqual(retry["action_id"], aid)
            self.assertEqual(retry["occurrences"], 3)
            self.assertGreater(retry["queue_seconds"], 0)
            self.assertEqual(retry["next_attempt"], action["next_attempt"])
            self.assertIn("TimeoutError", retry["message"])
            self.assertTrue(retry["last_progress_at"])
            service.stop()
            self.assertTrue(service.wait_closed(10))
        resumed = self.host.services.start(identity=service.id)
        self.addCleanup(resumed.wait_closed, 10)
        self.addCleanup(resumed.stop)
        eventually(lambda: resumed.communication(aid)["state"] == "confirmed", 15)
        self.assertEqual(len(self.peer.writes), 1)
        self.assertEqual(len(self.peer.models), 1)
        self.assertEqual(resumed.communication(aid)["attempts"], 1)
        progress = resumed.health()["communication"]
        self.assertEqual(progress["retrying"]["count"], 0)
        self.assertEqual(progress["waiting_participant"]["count"], 1)

    def test_new_input_during_backoff_supersedes_the_original_message(self):
        service, worker, action = self.authorized()
        with patch.object(worker, "freshness", side_effect=httpx.ReadTimeout("timeout")):
            worker.execute(action)
        retry = service.communication(action["id"])
        self.assertEqual(retry["authorization"], action["authorization"])
        self.assertFalse(CommunicationRuntime.rows(worker, "communication_actions"))
        self.peer.answer("Already solved.")
        worker.execute(retry)
        self.assertEqual(service.communication(action["id"])["state"], "superseded")
        self.assertFalse(self.peer.writes)

    def test_expired_authority_wakes_during_backoff_and_requires_a_new_decision(self):
        service, worker, action = self.authorized()
        with patch.object(worker, "freshness", side_effect=RemoteFailure(429, {"Retry-After": "120"})):
            worker.execute(action)
        retry = service.communication(action["id"])
        self.assertGreater(retry["next_attempt"], time.time() + 110)
        with worker.store.db.write() as conn:
            worker.store.put(conn, "communication_actions", {**retry, "expires_at": time.time() - 1})
        due, = CommunicationRuntime.rows(worker, "communication_actions")
        with patch.object(worker, "freshness", side_effect=AssertionError("Expired plan read the network")):
            worker.execute(due)
        pending = service.communication(action["id"])
        self.assertEqual(pending["state"], "awaiting_approval")
        self.assertIsNone(pending["authorization"])
        self.assertTrue(service.health()["waiting_for_operator"])
        self.assertEqual(service.health()["communication"]["waiting_operator"]["count"], 1)
        request, = service.requests()
        self.assertEqual(request.arguments["action_id"], action["id"])
        service.decide(request, "approve")
        worker.execute(due)
        self.assertFalse(self.peer.writes)
        fresh, = CommunicationRuntime.rows(worker, "communication_actions")
        self.assertEqual(fresh["preflight_failures"], 0)
        worker.execute(fresh)
        self.assertEqual(len(self.peer.writes), 1)

    def test_reassessment_wins_over_late_errors(self):
        service, worker, action = self.authorized()
        service.control_discussion(action["discussion_id"], "assess")
        worker.store.check_publication(action, TimeoutError())
        self.assertEqual(service.communication(action["id"])["state"], "superseded")
        self.assertFalse(service.requests())
        self.assertFalse(self.peer.writes)

    def test_approval_replaced_during_preflight_is_untouched_by_a_late_failure(self):
        service, worker, action = self.authorized()
        def replace(row):
            service.request_communication_authority(action["id"])
            request, = service.requests()
            service.decide(request, "approve")
            raise TimeoutError()
        with patch.object(worker, "freshness", replace):
            worker.execute(action)
        approved = service.communication(action["id"])
        self.assertNotEqual(action["authorization"], approved["authorization"])
        self.assertEqual(approved["preflight_failures"], 0)
        self.assertFalse(self.peer.writes)

    def test_expired_and_stale_plan_is_retired_without_asking_for_approval(self):
        service, worker, action = self.authorized()
        with worker.store.db.write() as conn:
            row = worker.store.get("discussions", action["discussion_id"], conn)
            row.update(state="awaiting_publication", last_action=action["id"])
            worker.store.put(conn, "discussions", row)
            action = worker.store.put(conn, "communication_actions", {**action, "expires_at": 1})
        with patch.dict(worker.store.ms.policy, job_turns=8):
            worker.execute(action)
        self.assertEqual(service.communication(action["id"])["state"], "superseded")
        self.assertEqual(service.discussion(row["id"])["state"], "ready_to_assess")
        self.assertFalse(service.requests())
        self.assertFalse(self.peer.writes)

    def test_recovery_retires_an_approval_bound_to_an_old_policy(self):
        service, did, action, request = self.action()
        store = service.runtime.maintenance.communication.store
        with patch.dict(store.ms.policy, job_turns=8):
            store.recover()
        self.assertEqual(service.communication(action["id"])["state"], "superseded")
        self.assertEqual(store.ms.get("decisions", request.ref.id)["state"], "stale")
        self.assertFalse(service.health()["waiting_for_operator"])
        self.assertFalse(self.peer.writes)

    def test_expiration_during_refresh_requires_approval_before_dispatch(self):
        service, worker, action = self.authorized()
        def expire(row):
            with worker.store.db.write() as conn:
                worker.store.put(conn, "communication_actions", {**action, "expires_at": 1})
        with patch.object(worker, "freshness", expire):
            worker.execute(action)
        self.assertEqual(service.communication(action["id"])["state"], "awaiting_approval")
        self.assertTrue(service.requests())
        self.assertFalse(self.peer.writes)

    def test_failure_on_a_superseded_plan_does_not_remain_an_operator_blocker(self):
        service, worker, action = self.authorized()
        worker.store.check_publication(action, RemoteFailure(401))
        self.assertTrue(service.health()["waiting_for_operator"])
        service.control_discussion(action["discussion_id"], "assess")
        self.assertFalse(service.health()["waiting_for_operator"])
        self.assertEqual(service.communication(action["id"])["state"], "failed")

    def test_permanent_preflight_failure_is_visible_until_renewed(self):
        service, worker, action = self.authorized()
        with patch.object(worker, "freshness", side_effect=RemoteFailure(403)):
            worker.execute(action)
        failed = service.communication(action["id"])
        self.assertEqual(failed["state"], "failed")
        self.assertIsNone(failed["authorization"])
        health = service.health()
        self.assertFalse(health["ready"])
        self.assertTrue(health["waiting_for_operator"])
        issue, = health["issues"]
        self.assertEqual(issue["target"], action["id"])
        self.assertEqual(issue["discussion_id"], action["discussion_id"])
        self.assertEqual(issue["operation"], "request_communication_authority")
        self.assertIn("403", issue["message"])
        self.assertFalse(self.peer.writes)
        service.request_communication_authority(action["id"])
        self.assertEqual(service.health()["communication"]["blocked"]["count"], 0)
        request, = service.requests()
        service.decide(request, "approve")
        worker.execute(service.communication(action["id"]))
        self.assertEqual(len(self.peer.writes), 1)
        self.assertFalse(service.health()["issues"])

    def test_adapter_read_before_post_retries_only_with_proof_of_non_execution(self):
        service, worker, action = self.authorized()
        adapter = worker.adapter(action["plan"]["subject"])
        with patch.object(worker, "freshness"), patch.object(adapter, "pages", side_effect=httpx.ReadTimeout("timeout")):
            worker.execute(action)
        retry = service.communication(action["id"])
        self.assertEqual(retry["state"], "queued")
        self.assertEqual(retry["authorization"], action["authorization"])
        self.assertFalse(self.peer.writes)
        self.peer.drop = "comment"
        worker.execute(retry)
        unknown = service.communication(action["id"])
        self.assertEqual(unknown["state"], "unknown")
        self.assertEqual(len(self.peer.writes), 1)
        self.assertFalse(CommunicationRuntime.rows(worker, "communication_actions"))
        health = service.health()
        self.assertTrue(health["waiting_for_operator"])
        self.assertEqual(health["issues"][0]["operation"], "inspect_communication")
        self.peer.drop = None
        service.inspect_communication(action["id"])
        self.assertEqual(len(self.peer.writes), 1)
        self.assertFalse(service.health()["waiting_for_operator"])

    def test_read_backoff_is_bounded_and_keeps_permission_failures_distinct(self):
        action = {"id": "action", "revision": 0, "state": "queued", "authorization": "host_policy"}
        for error in (ConnectionError(), TimeoutError(), RemoteFailure(503), RemoteFailure(408),
                      RemoteFailure(403, {"X-RateLimit-Remaining": "0"}), httpx.RemoteProtocolError("closed")):
            retry = read_failure({**action, "preflight_failures": 1000}, error)
            self.assertEqual(retry["authorization"], action["authorization"])
            self.assertEqual(retry["state"], "queued")
            self.assertAlmostEqual(retry["next_attempt"] - time.time(), 60, delta=1)
        for error in (RemoteFailure(401), RemoteFailure(403), ValueError("Snapshot changed")):
            self.assertEqual(read_failure(action, error)["state"], "failed")
