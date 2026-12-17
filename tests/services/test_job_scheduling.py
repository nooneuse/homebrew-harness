"""Exercise cooperative scheduling through real service executions and model HTTP."""

import json
import threading
import time
import unittest
from unittest.mock import patch

from homebrew_harness.services.agent import ServiceAgent
from homebrew_harness.services.job_contracts import JobContract
from tests.runtime.test_interaction import eventually
from tests.services import test_maintenance as fixture
from tests.services.p2_fixture import completion


class JobScheduling(unittest.TestCase):
    setUp = fixture.MaintenanceTests.setUp
    start = fixture.MaintenanceTests.start

    def queue(self, *, reads=5, other_reads=0, context="B", batch=False, **options):
        self.calls = []
        self.entered = threading.Event()
        self.release = threading.Event()

        def respond(messages):
            job = next(json.loads(m["content"])["job"] for m in messages
                       if m["role"] == "user" and m["content"].startswith('{"job":'))
            self.calls.append(job["id"])
            if len(self.calls) == 1:
                self.entered.set()
                self.release.wait(10)
            count = self.calls.count(job["id"])
            if count <= (reads if job["id"] == self.calls[0] else other_reads):
                result = completion(tool="service_read", arguments={"kind": "history", "offset": 0})
                if batch:
                    tools = result["choices"][0]["message"]["tool_calls"]
                    tools.append({**tools[0], "id": "directory", "function": {
                        "name": "service_read", "arguments": json.dumps({"kind": "work_list"}),
                    }})
                return result
            return completion(tool="service_propose", arguments={"proposal": json.dumps({"text": "Done."})})

        self.peer.model_response = respond
        service = self.start(job_attempts=1, **options)
        self.addCleanup(self.release.set)
        a = service.converse("Read the history.", context="A")["job_id"]
        self.assertTrue(self.entered.wait(10))
        b = service.converse("Quick question.", context=context)["job_id"] if context else None
        return service, a, b

    def test_short_job_finishes_between_reads_without_retry_or_lost_input(self):
        service, a, b = self.queue(job_turns=6)
        service.control_job(a, "input", text="Keep the old API.", request_id="steer")
        self.release.set()
        eventually(lambda: service.job(a)["state"] == "completed", 15)
        eventually(lambda: service.job(b)["state"] == "completed", 10)
        self.assertEqual(self.calls, [a, b] + [a] * 5)
        self.assertEqual(service.job(a)["attempts"], 1)
        self.assertLess(service.job(b)["completed_at"], service.job(a)["completed_at"])
        resumed = self.peer.model_requests[2]["messages"]
        self.assertEqual(sum(m["role"] == "tool" for m in resumed), 1)
        self.assertEqual(sum(m.get("content") == "Keep the old API." for m in resumed), 1)
        self.assertNotIn("retry_attempt", json.dumps(resumed))
        self.assertNotIn("Keep the old API.", json.dumps(self.peer.model_requests[1]))

    def test_input_accepted_between_checkpoint_and_yield_is_saved_once(self):
        service, a, b = self.queue(reads=1)
        agent = service.runtime.maintenance.agent
        at_checkpoint, proceed = threading.Event(), threading.Event()
        has_waiter = agent.yield_requested

        def hold():
            at_checkpoint.set()
            proceed.wait(10)
            return has_waiter()

        with patch.object(agent, "yield_requested", hold):
            self.release.set()
            try:
                self.assertTrue(at_checkpoint.wait(10))
                service.control_job(a, "input", text="Late input.", request_id="late")
            finally:
                proceed.set()
            eventually(lambda: service.job(a)["state"] == "completed", 10)
        self.assertEqual(self.calls, [a, b, a])
        messages = self.peer.model_requests[-1]["messages"]
        self.assertEqual(sum(m.get("content") == "Late input." for m in messages), 1)

    def test_restart_after_yield_preserves_whole_batch_and_queue_position(self):
        observed = []
        original = ServiceAgent.read

        def read(agent, kind, **kwargs):
            observed.append(kind)
            return original(agent, kind, **kwargs)

        with patch.object(ServiceAgent, "read", read):
            service, a, b = self.queue(reads=1, batch=True, job_turns=2)
            store = service.runtime.maintenance.store
            with patch.object(store, "claim_job", return_value=None):
                self.release.set()
                eventually(lambda: service.job(a)["state"] == "queued", 10)
                parked = service.job(a)
                self.assertGreater(parked["active_seconds"], 0)
                self.assertEqual(observed, ["history", "work_list"])
                service.stop()
                self.assertTrue(service.wait_closed(10))
            resumed = self.host.services.start(identity=service.id)
            self.addCleanup(resumed.wait_closed, 10)
            self.addCleanup(resumed.stop)
            eventually(lambda: resumed.job(a)["state"] == "completed", 15)
            self.assertEqual(self.calls, [a, b, a])
            self.assertEqual(observed, ["history", "work_list"])
            self.assertEqual(resumed.job(a)["attempts"], 1)
            self.assertNotEqual(resumed.job(a)["execution_id"], parked["execution_id"])
            messages = self.peer.model_requests[-1]["messages"]
            self.assertEqual([m["tool_call_id"] for m in messages if m["role"] == "tool"],
                             ["proposal", "directory"])

    def test_yield_cannot_refresh_the_call_budget(self):
        service, a, b = self.queue(reads=2, job_turns=2)
        self.release.set()
        eventually(lambda: service.job(a)["state"] == "failed", 10)
        self.assertEqual(self.calls, [a, b, a])
        self.assertEqual(service.job(a)["error_code"], "model_turn_limit")
        self.assertEqual(service.job(a)["attempts"], 1)

    def test_waiting_time_is_free_but_active_time_is_charged(self):
        service = self.start(job_seconds=60, job_attempts=1)
        service.pause("all")
        store = service.runtime.maintenance.store
        a = service.converse("Resume with the remaining time.")["job_id"]
        store.finish(store.claim_job(), yielded_seconds=40)
        with store.db.write() as conn:
            job = store.get("jobs", a, conn)
            job["yielded_at"] = time.time() - 600
            store.put(conn, "jobs", job)
        agent = service.runtime.maintenance.agent
        execute = agent._execute
        remaining = []

        def capture(*args, **kwargs):
            remaining.append(kwargs["deadline"].remaining())
            return execute(*args, **kwargs)

        with patch.object(agent, "_execute", capture):
            service.resume()
            eventually(lambda: service.job(a)["state"] == "completed", 10)
        self.assertTrue(0 < remaining[0] <= 20)

    def test_already_waiting_job_precedes_new_arrivals_and_skips_backoff(self):
        service = self.start(job_attempts=1)
        service.pause("all")
        store = service.runtime.maintenance.store
        a = service.converse("A", context="a")["job_id"]
        first = store.claim_job()
        b = service.converse("B", context="b")["job_id"]
        with store.db.write() as conn:
            delayed = store.get("jobs", b, conn)
            delayed["next_attempt"] = time.time() + 600
            store.put(conn, "jobs", delayed)
        self.assertFalse(store.has_waiter())
        c = service.converse("C", context="c")["job_id"]
        self.assertTrue(store.has_waiter())
        store.finish(first, yielded_seconds=1)
        second = store.claim_job()
        self.assertEqual(second["id"], c)
        service.converse("D", context="d")
        store.finish(second, yielded_seconds=1)
        self.assertEqual(store.claim_job()["id"], a)

    def test_same_context_waits_for_prior_response(self):
        service, a, b = self.queue(reads=2, context="A")
        self.release.set()
        eventually(lambda: service.job(b)["state"] == "completed", 15)
        self.assertEqual(self.calls, [a, a, a, b])

    def test_backoff_holds_only_its_context_and_success_retires_the_error(self):
        service = self.start()
        service.pause("all")
        store = service.runtime.maintenance.store
        first = service.converse("Recommend an option.")
        job = store.claim_job()
        second = service.converse("Use that option.")
        with patch("homebrew_harness.services.maintenance_store.backoff", return_value=600):
            store.finish(job, error=ValueError("Temporary failure"))
        self.assertFalse(store.has_waiter())
        other = service.converse("Unrelated.", context="other")
        free = store.claim_job()
        self.assertEqual(free["id"], other["job_id"])
        store.finish(free, {"text": "Independent."})
        self.assertIsNone(store.claim_job())
        with patch("homebrew_harness.services.maintenance_store.time", wraps=time) as clock:
            clock.time.return_value = service.job(first["job_id"])["next_attempt"]
            self.assertTrue(store.has_waiter())
            retry = store.claim_job()
        self.assertEqual(retry["id"], first["job_id"])
        self.assertEqual(retry["last_failure"]["error_detail"], "Temporary failure")
        self.assertFalse(service.conversation(first["id"]).get("error_detail"))
        store.finish(retry, {"text": "Option A."})
        self.assertFalse(service.job(retry["id"]).get("error_detail"))
        self.assertFalse(service.conversation(first["id"]).get("error_detail"))
        followup = store.claim_job()
        self.assertEqual(followup["id"], second["job_id"])
        history = JobContract(store, followup).history(0)["items"]
        self.assertEqual(history[0]["result_preview"], "Option A.")

    def test_pause_preserves_position_and_stop_releases_it_with_history(self):
        service = self.start()
        service.pause("all")
        store = service.runtime.maintenance.store
        first = service.converse("Pause me.")["job_id"]
        second = service.converse("Next.")["job_id"]
        service.control_job(first, "pause")
        self.assertIsNone(store.claim_job())
        service.control_job(first, "resume")
        running = store.claim_job()
        self.assertEqual(running["id"], first)
        service.control_job(first, "pause")
        store.finish(running, error=ValueError("Paused"))
        self.assertFalse(store.has_waiter())
        service.control_job(first, "stop")
        followup = store.claim_job()
        self.assertEqual(followup["id"], second)
        self.assertEqual(JobContract(store, followup).history(0)["items"][0]["state"], "stopped")

    def test_replaying_a_pause_does_not_stop_a_new_execution(self):
        service = self.start()
        service.pause("all")
        store = service.runtime.maintenance.store
        first = service.converse("Hold this message.")["job_id"]
        service.control_job(first, "pause", request_id="pause-once")
        service.control_job(first, "resume")
        running = store.claim_job()
        store.prepare_job(running, execution_id="next-execution")
        with patch.object(service.runtime.work_executions, "manager") as manager:
            service.control_job(first, "pause", request_id="pause-once")
            manager.assert_not_called()
        self.assertFalse(service.job(first)["pause_requested"])

    def test_stopping_active_conversation_discards_late_result(self):
        service, a, b = self.queue(reads=0, context="A")
        service.control_job(a, "stop", request_id="end-first")
        self.release.set()
        eventually(lambda: service.job(b)["state"] == "completed", 10)
        self.assertEqual(service.job(a)["state"], "stopped")
        first = service.conversation(service.job(a)["target"])
        self.assertEqual(first["state"], "stopped")
        self.assertNotIn("result", first)

    def test_two_long_jobs_rotate_repeatedly_on_one_attempt_each(self):
        service, a, b = self.queue(reads=3, other_reads=3, job_turns=4)
        self.release.set()
        eventually(lambda: service.job(b)["state"] == "completed", 15)
        self.assertEqual(self.calls, [a, b] * 4)
        for identity in (a, b):
            job = service.job(identity)
            self.assertEqual(job["attempts"], 1)
            self.assertEqual(job["yield_count"], 3)
            self.assertEqual(job["phase_outputs"]["conversation"]["calls"], 4)

    def test_lone_job_does_not_yield(self):
        service, a, _ = self.queue(reads=2, context=None)
        original = service.job(a)["execution_id"]
        self.release.set()
        eventually(lambda: service.job(a)["state"] == "completed", 10)
        self.assertEqual(self.calls, [a, a, a])
        self.assertEqual(service.job(a)["execution_id"], original)
