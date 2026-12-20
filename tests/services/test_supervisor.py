"""Supervisor wake gating and durable shift handoff over real service jobs."""

import io
import json
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from homebrew_harness import RemoteService, ServiceSpec
from homebrew_harness.cli import main
from homebrew_harness.platforms.contracts import ObjectRef
from homebrew_harness.services import supervisor
from homebrew_harness.services.job_contracts import JobContract
from tests.runtime.test_interaction import eventually
from tests.services.communication import test_flow as fixture

SLEEP = {"memory": [], "next_check_at": None}


class SupervisorTests(unittest.TestCase):
    setUp = fixture.CommunicationFlow.setUp
    start = fixture.CommunicationFlow.start

    def begin(self, **options):
        self.service = self.start(operations={"supervisor": True, "health_seconds": 60, **options},
                                  maintenance={"job_attempts": 1, "job_turns": 3}, poll_seconds=43200)
        self.runtime = self.service.runtime
        self.store = self.runtime.maintenance.store
        self.manager = self.runtime.operations
        self.manager.observe()
        return self.service

    def seed(self, count=1):
        store = self.store.communication
        with store.db.write() as conn:
            for number in range(1, count + 1):
                ref = ObjectRef("github", "primary", "example/project", "issue", str(number), number)
                row = store.new_discussion(ref.data(), "project")
                row.update(state="waiting_participant", next_poll=time.time() + 86400)
                store.put(conn, "discussions", row)
        return row

    def change(self, row, **updates):
        with self.store.db.write() as conn:
            self.store.communication.put(conn, "discussions", dict(row, **updates))

    def completed(self, epoch):
        def done():
            status = self.service.supervisor_status()
            if status["job_state"] == "failed":
                self.fail(self.store.job_get(status["job_id"]).get("error_detail"))
            return status if status["cursor"] == epoch else None
        return eventually(done, 12)

    def test_disabled_and_invalid_policies(self):
        service = self.start()
        self.assertEqual(service.supervisor_status(), {"enabled": False})
        with self.assertRaises(ValueError):
            ServiceSpec(str(self.project), operations={"supervisor": True})
        with self.assertRaises(ValueError):
            ServiceSpec(str(self.project), operations={"supervisor_model": "candidate"})
        for options in ({"supervisor": 1}, {"supervisor_model": "  "}, {"supervisor_model": False}):
            with self.assertRaises(ValueError):
                ServiceSpec(str(self.project), profile="repository_maintenance", operations=options)

    def test_poll_runs_one_read_only_shift_and_exposes_memory(self):
        service = self.begin(health_seconds=0.2)
        with self.manager.observation_lock:
            row = self.seed()
            note = {"target": row["id"], "reason": "Question pending", "evidence": row["id"],
                    "check_when": "A participant replies"}
            self.peer.proposals = [{"memory": [note], "next_check_at": None}]
        status = self.completed(1)
        self.assertEqual(status["memory"], [note])
        self.assertEqual(status["trigger"], "change")
        self.assertEqual(len(self.peer.models), 1)
        names = {tool["function"]["name"] for tool in self.peer.models[0]["tools"]}
        self.assertTrue({"service_read", "service_propose"} <= names)
        self.assertFalse(names - {"service_read", "service_propose", "compact", "load_skill"})
        self.assertFalse(self.peer.writes)
        with RemoteService.from_root(self.control) as remote:
            self.assertEqual(remote.supervisor_status(), status)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["service", "--cwd", str(self.control), "supervisor", service.id]), 0)
        self.assertEqual(json.loads(output.getvalue()), status)

    def test_full_evidence_and_invalid_proposals(self):
        self.begin()
        self.peer.proposals = [SLEEP]
        self.seed(105)
        self.manager.observe()
        status = self.completed(1)
        job = self.store.job_get(status["job_id"])
        contract = JobContract(self.store, job)
        self.assertEqual(contract.input()["sections"]["changed"], 105)
        self.assertEqual(len(contract.input()["overview_preview"]), 10)
        self.assertEqual(len(contract.override("overview", "changed")), 105)
        agent = self.runtime.maintenance.agent
        with patch.object(agent, "job", job):
            first = json.loads(agent.read("overview", "changed", limit=40))
            page = json.loads(agent.read("overview", "changed", offset=first["next_offset"],
                                         expected_version=first["version"], limit=40))
            self.assertEqual(first["text"] + page["text"], json.dumps(contract.override("overview", "changed"))[:80])
            with self.assertRaises(ValueError):
                agent.read("overview", "memory")
            with self.assertRaises(ValueError):
                agent.read("job", job["id"])
        for kind in ("work", "job", "messages", "project_context", "policy"):
            with self.assertRaises(ValueError):
                contract.authorize(kind, job["id"])
        for proposal in [dict(SLEEP, action="resume"), dict(SLEEP, next_check_at=True),
                         dict(SLEEP, next_check_at=job["input"]["observed_at"]),
                         dict(SLEEP, memory=[dict(target="fake", evidence="fake", reason="x", check_when="y")])]:
            with self.assertRaises(ValueError):
                contract.validate(proposal)

    def test_day_of_quiet_and_telemetry_do_not_wake_or_move_cursor(self):
        service = self.begin()
        now = time.time()
        for hour in range(25):
            supervisor.observe(self.runtime, now=now + 3600 * hour)
        self.assertEqual(service.supervisor_status()["epoch"], 0)
        self.assertEqual(self.peer.models, [])
        self.peer.proposals = [SLEEP]
        row = self.seed()
        self.manager.observe()
        before = self.completed(1)
        self.change(row, revision=101, seq=101, next_poll=now + 172800)
        with self.store.db.write() as conn:
            for _ in range(101):
                self.store.changed(conn, detail={"service_state": "running"})
        for hour in range(25):
            supervisor.observe(self.runtime, now=now + 3600 * hour)
        self.assertEqual(service.supervisor_status(), before)
        self.assertEqual(len(self.peer.models), 1)

    def resume_service(self, service):
        service.stop()
        self.assertTrue(service.wait_closed(8))
        self.service = resumed = self.host.services.start(identity=service.id)
        self.addCleanup(lambda: (resumed.close(), resumed.wait_closed(8)))
        self.runtime = resumed.runtime
        self.store = self.runtime.maintenance.store
        self.manager = self.runtime.operations
        return resumed

    def test_due_once_memory_and_cursor_survive_restart(self):
        service = self.begin()
        row = self.seed()
        due = time.time() + 86400
        note = dict(target=row["id"], reason="Check reply", evidence=row["id"], check_when="Tomorrow")
        self.peer.proposals = [dict(memory=[note], next_check_at=due), SLEEP]
        self.manager.observe()
        before = self.completed(1)
        resumed = self.resume_service(service)
        supervisor.observe(self.runtime, now=due - 1)
        self.assertEqual(resumed.supervisor_status(), before)
        for _ in range(3):
            supervisor.observe(self.runtime, now=due)
        status = self.completed(2)
        self.assertEqual(status["trigger"], "scheduled")
        self.assertEqual(status["memory"], [])
        self.assertIsNone(status["next_check_at"])
        job = self.store.job_get(status["job_id"])
        self.assertEqual(job["input"]["memory"], [note])
        supervisor.observe(self.runtime, now=due + 86400)
        self.assertEqual(len(self.peer.models), 2)

    def test_late_result_cannot_overwrite_new_observation_even_after_a_b_a(self):
        service = self.begin()
        row = self.seed()
        self.peer.hold = threading.Event()
        self.addCleanup(self.peer.hold.set)
        note = dict(target=row["id"], reason="Stale", evidence=row["id"], check_when="Later")
        self.peer.proposals = [dict(memory=[note], next_check_at=None), SLEEP]
        self.manager.observe()
        eventually(lambda: len(self.peer.models) == 1, 10)
        first = service.supervisor_status()["job_id"]
        self.change(row, state="waiting_operator")
        self.manager.observe()
        second = service.supervisor_status()["job_id"]
        self.change(row, state="waiting_participant")
        self.manager.observe()
        self.assertEqual(service.supervisor_status()["cursor"], 0)
        self.peer.hold.set()
        after = self.completed(3)
        self.assertEqual(self.store.job_get(first)["state"], "stale")
        self.assertEqual(self.store.job_get(second)["state"], "stale")
        self.assertEqual(after["memory"], [])
        self.assertEqual(len(self.peer.models), 2)

    def test_pause_and_missed_event_outside_the_recent_window(self):
        service = self.begin()
        self.peer.proposals = [SLEEP]
        service.pause("all")
        store = self.store
        with store.db.write() as conn:
            store.put(conn, "messages", {"id": "message_a", "state": "completed",
                                        "text": "Inspect password=abcdefghijklmnop"})
            for _ in range(105):
                store.changed(conn, detail={"service_state": "paused"})
        self.manager.observe()
        self.assertEqual(service.supervisor_status()["epoch"], 0)
        service.resume()
        self.manager.observe()
        result = self.completed(1)
        data = store.job_get(result["job_id"])["input"]
        self.assertNotIn("abcdefghijklmnop", str(data))
        self.assertEqual(data["events"][0]["kind"], "maintainer_message")
        self.assertEqual(result["position"], data["events"][0]["position"])
        self.manager.observe()
        self.assertEqual(service.supervisor_status(), result)

    def test_failure_leaves_shift_unconsumed_and_operator_can_retry(self):
        service = self.begin()
        self.seed()
        self.peer.proposals = [SLEEP]
        with patch.object(self.runtime.maintenance.agent, "run", side_effect=ValueError("bad model output")):
            self.manager.observe()
            eventually(lambda: service.supervisor_status()["job_state"] == "failed", 10)
        failed = service.supervisor_status()
        self.assertEqual(failed["cursor"], 0)
        self.manager.observe()
        self.assertEqual(service.supervisor_status(), failed)
        service.retry_job(failed["job_id"])
        self.assertEqual(self.completed(1)["job_id"], failed["job_id"])
        self.assertEqual(len(self.peer.models), 1)

    def test_restart_resamples_before_dispatching_queued_shift(self):
        service = self.begin()
        self.peer.proposals = [SLEEP]
        with patch.object(self.store, "claim_job", return_value=None):
            row = self.seed()
            self.manager.observe()
            first = service.supervisor_status()["job_id"]
            self.change(row, state="waiting_operator")
            self.resume_service(service)
        self.manager.observe()
        status = self.completed(2)
        self.assertEqual(self.store.job_get(first)["state"], "stale")
        current = self.store.job_get(status["job_id"])["input"]["facts"]
        self.assertEqual(current[0]["waiting_on"], "maintainer")
        self.assertEqual(len(self.peer.models), 1)

    def test_resolution_drops_obsolete_evidence_and_prioritizes_watched_facts(self):
        self.begin()
        row = self.seed(15)
        note = dict(target=row["id"], evidence=row["id"], reason="Check password=abcdefghijklmnop",
                    check_when="A reply arrives")
        self.peer.proposals = [dict(SLEEP, memory=[note]), SLEEP, SLEEP]
        self.manager.observe()
        first = self.completed(1)
        self.assertNotIn("abcdefghijklmnop", str(first["memory"]))
        self.change(row, state="waiting_operator")
        self.manager.observe()
        second = self.completed(2)
        data = self.store.job_get(second["job_id"])["input"]
        self.assertFalse(data["removed"])
        self.assertEqual(supervisor.preview(data)["overview_preview"][0]["id"], row["id"])
        self.change(row, state="resolved")
        self.manager.observe()
        job = self.store.job_get(self.completed(3)["job_id"])
        self.assertEqual(job["input"]["removed"], [{"section": "discussions", "id": row["id"]}])
        with self.assertRaises(ValueError):
            JobContract(self.store, job).validate(dict(SLEEP, memory=[note]))

    def test_late_control_receipt_below_consumed_position_is_observed_once(self):
        self.begin()
        self.peer.proposals = [SLEEP, SLEEP]
        command = dict(checkpoint="service:" + self.store.id, method="work_context",
                       arguments={"text": "Recheck CI"}, result=None)
        # Keep the daemon from independently recovering the in-flight command.
        with patch.object(self.runtime, "recover_commands"):
            with self.store.db.write() as conn:
                self.store.db._put(conn, "service_commands", "late", command)
                self.store.put(conn, "messages", dict(id="newer", text="Check status", state="completed"))
            self.manager.observe()
            first = self.completed(1)
            with self.store.db.write() as conn:
                command["result"] = {"accepted": True, "id": "work_1"}
                self.store.db._put(conn, "service_commands", "late", command)
        self.manager.observe()
        second = self.completed(2)
        self.assertEqual(second["position"], first["position"])
        events = self.store.job_get(second["job_id"])["input"]["events"]
        self.assertEqual([event["id"] for event in events], ["late"])
        self.assertEqual(events[0]["preview"], "Recheck CI")
        self.manager.observe()
        self.assertEqual(self.service.supervisor_status(), second)

    def test_local_observer_failure_is_visible_and_cannot_wake_itself(self):
        service = self.begin()
        with patch.object(supervisor, "observe", side_effect=ValueError("observation failed")):
            self.manager.observe()
        self.assertIn("service:supervisor", str(service.overview()))
        self.manager.observe()
        self.manager.observe()
        self.assertNotIn("service:supervisor", str(service.overview()))
        self.assertEqual(service.supervisor_status()["epoch"], 0)
        self.assertEqual(self.peer.models, [])

    def test_source_echo_stays_quiet_and_external_input_is_redacted(self):
        service = self.begin()
        self.peer.proposals = [SLEEP]
        event = dict(id="own", discussion_id="d1", echo="echo", content={"body": "Our own reply"})
        with self.store.db.write() as conn:
            self.store.put(conn, "events", event)
        self.manager.observe()
        self.assertEqual(service.supervisor_status()["epoch"], 0)
        with self.store.db.write() as conn:
            self.store.put(conn, "events", dict(event, id="external", echo=None,
                                                content={"body": "Please retry password=abcdefghijklmnop"}))
        self.manager.observe()
        status = self.completed(1)
        events = self.store.job_get(status["job_id"])["input"]["events"]
        self.assertEqual([e["id"] for e in events], ["external"])
        self.assertIn("Please retry", events[0]["preview"])
        self.assertNotIn("abcdefghijklmnop", events[0]["preview"])
        self.manager.observe()
        self.assertEqual(service.supervisor_status(), status)

    def test_new_message_during_model_call_is_delivered_on_the_next_shift(self):
        service = self.begin()
        self.peer.hold = threading.Event()
        self.addCleanup(self.peer.hold.set)
        self.peer.proposals = [SLEEP, SLEEP]
        for name in ("first", "second"):
            with self.store.db.write() as conn:
                self.store.put(conn, "messages", dict(id=name, text=name, state="completed"))
            self.manager.observe()
            eventually(lambda: len(self.peer.models) == 1, 10)
            self.assertEqual(service.supervisor_status()["epoch"], 1)
        self.peer.hold.set()
        first = self.completed(1)
        self.manager.observe()
        second = self.completed(2)
        for status, name in ((first, "first"), (second, "second")):
            data = self.store.job_get(status["job_id"])["input"]
            self.assertEqual([e["id"] for e in data["events"]], [name])
        self.manager.observe()
        self.assertEqual(service.supervisor_status(), second)
        self.assertEqual(len(self.peer.models), 2)
