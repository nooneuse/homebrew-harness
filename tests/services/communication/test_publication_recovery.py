"""Only proven pre-write failures can retain a communication authorization."""

import os
import threading
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import httpx

from homebrew_harness.platforms.effects import EffectFailure
from homebrew_harness.platforms.http import RemoteFailure
from homebrew_harness.services.communication.publication import read_failure, retry_at
from homebrew_harness.services.communication.runtime import CommunicationRuntime
from tests.runtime.test_interaction import eventually
from tests.services.communication import test_flow as fixture
from tests.services.communication import test_remediation


QUESTION = {"kind": "post_comment", "intent": "clarify", "body": "Which behavior?"}


class RetryHeaders(unittest.TestCase):
    def test_non_finite_reset_preserves_other_retry_hints(self):
        for reset in ("inf", "-inf", "NaN", "1e999"):
            with self.subTest(reset=reset):
                error = RemoteFailure(429, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": reset,
                                            "Retry-After": "120"})
                self.assertEqual(retry_at(error, 1000), 1120)

    @unittest.skipUnless(hasattr(time, "tzset"), "requires a configurable local timezone")
    def test_http_dates_without_a_zone_use_utc_even_on_a_non_utc_host(self):
        now = datetime(2026, 12, 17, tzinfo=timezone.utc).timestamp()
        try:
            with patch.dict(os.environ, TZ="UTC-8"):
                time.tzset()
                for date in ("Thu Dec 17 00:02:00 2026", "Thu, 17 Dec 2026 00:02:00 GMT",
                             "Thu, 17 Dec 2026 08:02:00 +0800"):
                    with self.subTest(date=date):
                        self.assertEqual(retry_at(RemoteFailure(503, {"Retry-After": date}), now), now + 120)
        finally:
            time.tzset()


class PublicationRecovery(unittest.TestCase):
    setUp = fixture.CommunicationFlow.setUp
    start = fixture.CommunicationFlow.start
    discussion = fixture.CommunicationFlow.discussion
    action = test_remediation.Publication.action

    def test_slow_pr_observation_cannot_block_independent_issue_preflight(self):
        from homebrew_harness.platforms.github.communication import GithubCommunication

        service, _, plan, request = self.action()
        entered, release = threading.Event(), threading.Event()
        details = GithubCommunication.details

        def slow(adapter, subject):
            if subject["number"] == 2 and not entered.is_set():
                # Hold the real adapter lock inside observe(), before snapshot capture.
                entered.set()
                release.wait(10)
            return details(adapter, subject)

        with patch.object(GithubCommunication, "details", slow):
            try:
                self.peer.issues.append({**self.peer.issues[0], "id": 2, "number": 2,
                                         "title": "Independent PR", "pull_request": {},
                                         "updated_at": "2026-11-11T00:00:10Z"})
                self.assertTrue(entered.wait(10))
                service.decide(request, "approve")
                eventually(lambda: service.communication(plan["id"])["state"] == "confirmed", 4)
                self.assertEqual(service.communication(plan["id"]).get("preflight_failures", 0), 0)
                self.assertEqual(len(self.peer.writes), 1)
                self.assertEqual(self.peer.writes[0][1]["number"], 1)
            finally:
                release.set()

    def test_send_waits_for_its_own_discussion_and_checks_new_evidence(self):
        service, did, plan, request = self.action()
        worker = service.runtime.maintenance.communication
        entered, release = threading.Event(), threading.Event()
        poll = worker.poll

        def slow(row):
            if row["id"] == did:
                entered.set()
                release.wait(10)
            return poll(row)

        with patch.object(worker, "poll", slow), patch.object(worker, "execute", wraps=worker.execute) as send:
            try:
                self.assertTrue(entered.wait(10))
                service.decide(request, "approve")
                # Observe two passes of the outbox while the poll owns this discussion.
                rows = worker.rows
                with patch.object(worker, "rows", wraps=rows) as reads:
                    eventually(lambda: sum(c.args == ("communication_actions",)
                                           for c in reads.call_args_list) >= 2, 5)
                send.assert_not_called()
                self.peer.answer("No longer needed.")
            finally:
                release.set()
            eventually(lambda: service.communication(plan["id"])["state"] == "superseded", 10)
        self.assertFalse(self.peer.writes)

    def test_issue_comment_is_confirmed_while_same_project_pr_snapshot_is_locked(self):
        from homebrew_harness.platforms.github.communication import GithubCommunication

        service, did, plan, request = self.action()
        entered, release = threading.Event(), threading.Event()
        original = GithubCommunication.request

        def slow(adapter, method, path, *args, **kwargs):
            if "/git/commits/" in path:
                # Inside the serialized snapshot, before materialization or tests.
                entered.set()
                release.wait(10)
            return original(adapter, method, path, *args, **kwargs)

        with patch.object(GithubCommunication, "request", slow):
            try:
                self.peer.issues.append({**self.peer.issues[0], "id": 2, "number": 2,
                                         "title": "Independent PR", "pull_request": {},
                                         "updated_at": "2026-11-11T00:00:10Z"})
                self.assertTrue(entered.wait(10))
                service.decide(request, "approve")
                eventually(lambda: service.communication(plan["id"])["state"] == "confirmed", 4)
                self.assertEqual(len(self.peer.writes), 1)
                self.assertEqual(self.peer.writes[0][0], "comment")
                self.assertEqual(self.peer.writes[0][1]["number"], 1)
            finally:
                release.set()

    def authorized(self):
        service, did, plan, request = self.action()
        worker = service.runtime.maintenance.communication
        # Drive this worker explicitly while keeping the service and its health checks live.
        paused = patch.object(worker, "rows", return_value=[])
        paused.start()
        self.addCleanup(paused.stop)
        service.decide(request, "approve")
        return service, worker, service.communication(plan["id"])

    def test_answer_retires_old_approval_and_allows_a_replacement_message(self):
        self.peer.issue()
        self.peer.proposals = [
            {"next_step": "operator", "reason": "Which runner?", "alignment": "In scope.",
             "questions": [{"id": "ci", "text": "Which runner?", "recipient": "maintainer",
                            "status": "open", "sources": []}],
             "communication": {**QUESTION, "intent": "followup", "body": "Looking into this."}},
            {"next_step": "wait", "reason": "Runner identified.", "alignment": "In scope.",
             "questions": [], "communication": {**QUESTION, "intent": "followup", "body": "Using the existing runner."}},
        ]
        service = self.start(maintenance={"job_attempts": 1})
        did = self.discussion(service)
        eventually(lambda: len(service.requests()) == 2, 10)
        requests = {r.kind: r for r in service.requests()}
        info = requests["discussion_information"]
        old = requests["communication_authority"]
        service.decide(info, "answer", text="Use the existing runner.")
        store = service.runtime.maintenance.store
        self.assertEqual(store.get("decisions", info.ref.id)["state"], "answered")
        self.assertEqual(store.get("decisions", old.ref.id)["state"], "stale")
        self.assertEqual(service.communication(old.arguments["action_id"])["state"], "superseded")
        replacement, = eventually(lambda: service.requests(), 10)
        self.assertEqual(replacement.kind, "communication_authority")
        self.assertNotEqual(replacement.ref.id, old.ref.id)
        self.assertEqual(replacement.arguments["candidate"]["body"], "Using the existing runner.")
        self.assertEqual(service.health()["decisions"]["unavailable"], 0)
        self.assertEqual(len(self.peer.models), 2)
        self.assertFalse(self.peer.writes)
        service.decide(replacement, "approve")
        eventually(lambda: service.discussion(did)["state"] == "waiting_participant", 10)
        self.assertEqual(len(self.peer.writes), 1)

    def test_three_timeouts_then_restart_sends_once_without_new_approval(self):
        self.peer.issue()
        self.peer.proposals = [{"next_step": "clarify", "reason": "Clarify.", "alignment": "In scope.",
                                "communication": QUESTION}]
        original = CommunicationRuntime.freshness

        def offline(worker, row, **options):
            if row["state"] == "awaiting_publication":
                raise TimeoutError("Offline")
            return original(worker, row, **options)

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
        self.assertEqual(retry["attempts"], 1)
        self.assertIsNone(retry.get("finished_at"))
        self.assertEqual(retry["authorization"], action["authorization"])
        self.assertFalse(self.peer.writes)
        self.peer.drop = "comment"
        worker.execute(retry)
        unknown = service.communication(action["id"])
        self.assertEqual(unknown["state"], "unknown")
        self.assertEqual(unknown["attempts"], 2)
        self.assertEqual(len(self.peer.writes), 1)
        self.assertFalse(CommunicationRuntime.rows(worker, "communication_actions"))
        health = service.health()
        self.assertTrue(health["waiting_for_operator"])
        self.assertEqual(health["issues"][0]["operation"], "inspect_communication")
        self.peer.drop = None
        service.inspect_communication(action["id"])
        self.assertEqual(len(self.peer.writes), 1)
        self.assertFalse(service.health()["waiting_for_operator"])

    def test_old_receipt_cannot_settle_a_new_attempt_after_adapter_timeout(self):
        service, worker, action = self.authorized()
        store = worker.store
        first = store.check_publication(action, dispatch=True)
        error = EffectFailure("not_executed")
        error.__cause__ = httpx.ReadTimeout("timeout")
        retry = store.finish_action(first, "failed", error=error)
        second = store.check_publication(retry, dispatch=True)
        self.assertEqual(second["attempts"], first["attempts"] + 1)
        self.assertEqual(second["generation"], first["generation"])
        with self.assertRaisesRegex(ValueError, "attempt changed"):
            store.finish_action(first, "confirmed", {"confirmed": True})
        self.assertEqual(service.communication(action["id"])["state"], "started")
        self.assertIsNone(second.get("finished_at"))
        failed = store.finish_action(second, "failed", error=EffectFailure("rejected", status=422))
        self.assertIsNone(failed["authorization"])
        self.assertTrue(failed["finished_at"])
        service.request_communication_authority(action["id"])
        self.assertIsNone(service.communication(action["id"]).get("finished_at"))

    def test_adapter_timeout_after_expiry_returns_to_approval_without_a_finish_time(self):
        service, worker, action = self.authorized()
        accepted = worker.store.check_publication(action, dispatch=True)
        with worker.store.db.write() as conn:
            worker.store.put(conn, "communication_actions", {**accepted, "expires_at": 1})
        error = EffectFailure("not_executed")
        error.__cause__ = TimeoutError()
        pending = worker.store.finish_action(accepted, "failed", error=error)
        self.assertEqual(pending["state"], "awaiting_approval")
        self.assertIsNone(pending["authorization"])
        self.assertIsNone(pending.get("finished_at"))
        self.assertEqual(pending["attempts"], 1)
        self.assertEqual(service.communication(action["id"]), pending)
        self.assertFalse(self.peer.writes)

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
