"""Drive Supervisor scheduling and consumption deterministically with a real SQLite store."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from homebrew_harness.runtime.limits import limits_scope
from homebrew_harness.services import supervisor
from homebrew_harness.services.maintenance_store import MaintenanceStore
from homebrew_harness.services.store import ServiceStore


class SupervisorQueueTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.options = {"supervisor": True}
        self.header = dict(id="svc_" + "a" * 32, owner="owner", generation=1, state="running",
                           operations_phase="active", spec={"operations": self.options})
        self.store = MaintenanceStore(ServiceStore(Path(root.name)), self.header, {"job_attempts": 1})
        self.db = self.store.db
        self.runtime = SimpleNamespace(header=self.header, spec=SimpleNamespace(operations=self.options),
                                       maintenance=SimpleNamespace(store=self.store))
        self.save_header()

    def save_header(self):
        with self.db.write() as conn:
            self.db._put(conn, "service_meta", self.store.id, self.header)

    def observe(self):
        with patch("homebrew_harness.services.overview._snapshot", return_value=(self.header, {}, time.time())):
            supervisor.observe(self.runtime)
        return supervisor.status(self.runtime)

    def event(self, identity, *, echo=None, text="External comment"):
        with self.db.write() as conn:
            self.store.put(conn, "events", dict(id=identity, echo=echo, content={"body": text}))

    def finish(self, job, expected="completed", memory=None):
        result = self.store.finish(job, {"memory": memory or [], "next_check_at": None})
        self.assertEqual(result["state"], expected)
        return supervisor.status(self.runtime)

    def remove(self, job_id):
        with self.db.write() as conn:
            conn.execute("DELETE FROM records WHERE section='service_jobs_model' AND key=?", (job_id,))

    def test_sampling_hold_does_not_occupy_the_only_ready_slot(self):
        self.event("first")
        first = self.observe()
        self.header["generation"] += 1
        self.save_header()
        with limits_scope({"service_job_batch": 1}):
            self.assertFalse(self.store.has_waiter())
            self.assertIsNone(self.store.claim_job())
            with self.db.write() as conn:
                other = self.store.job(conn, "report", "target", 1, {}, "other")
            self.assertTrue(self.store.has_waiter())
            self.assertEqual(self.store.claim_job()["id"], other["id"])
            self.assertFalse(self.store.has_waiter())
            self.observe()
            self.assertTrue(self.store.has_waiter())
            self.assertEqual(self.store.claim_job()["id"], first["job_id"])

    def test_disabled_service_retires_queued_shift_and_rejects_late_result(self):
        self.event("a")
        first = self.observe()
        self.options["supervisor"] = False
        self.header["generation"] += 1
        self.save_header()
        self.assertFalse(self.store.has_waiter())
        self.assertIsNone(self.store.claim_job())
        self.assertEqual(self.store.job_get(first["job_id"])["state"], "stale")
        self.options["supervisor"] = True
        self.save_header()
        self.observe()
        job = self.store.claim_job()
        self.options["supervisor"] = False
        self.finish(job, "stale")
        with self.db.connection() as conn:
            self.assertEqual(supervisor._state(conn, self.store)["cursor"], 0)

    def test_continuous_appends_leave_each_frozen_shift_finishable(self):
        self.event("e0")
        self.observe()
        for i in range(5):
            job = self.store.claim_job()
            self.assertEqual([e["id"] for e in job["input"]["events"]], [f"e{i}"])
            self.event(f"e{i+1}")
            self.assertEqual(self.observe()["job_id"], job["id"])
            self.assertEqual(self.finish(job)["cursor"], i + 1)
            self.observe()
        last = self.store.claim_job()
        self.assertEqual([e["id"] for e in last["input"]["events"]], ["e5"])
        self.assertEqual(self.finish(last), self.observe())
        self.assertFalse(self.store.has_waiter())

    def test_equal_size_replacement_invalidates_old_shift(self):
        self.event("a")
        self.observe()
        old = self.store.claim_job()
        self.event("a", echo="echo")
        self.event("b")
        self.assertEqual(self.observe()["epoch"], 2)
        self.finish(old, "stale")
        new = self.store.claim_job()
        self.assertEqual([e["id"] for e in new["input"]["events"]], ["b"])
        self.assertEqual(self.finish(new), self.observe())

    def test_byte_and_count_limits_drain_the_entire_backlog_in_order(self):
        for budget, page_size, text in [(32768, 100, "测" * 240), (65536, 7, "short")]:
            with self.subTest(budget=budget), limits_scope({"storage_record_bytes": budget,
                                                            "service_page_rows": page_size}):
                ids = [f"{budget}-{i}" for i in range(180)]
                with self.db.write() as conn:
                    for identity in ids:
                        self.store.put(conn, "events", dict(id=identity, content={"body": text}))
                seen = []
                for _ in range(len(ids)):
                    self.observe()
                    job = self.store.claim_job()
                    if job is None:
                        break
                    events = job["input"]["events"]
                    self.assertLessEqual(len(events), page_size)
                    self.assertLessEqual(len(json.dumps(events, ensure_ascii=False).encode()), budget // 4)
                    seen.extend(e["id"] for e in events)
                    self.finish(job)
                self.assertEqual(seen, ids)
                self.assertFalse(self.store.has_waiter())

    def test_pending_pages_and_late_receipts_do_not_block_or_displace_inputs(self):
        with limits_scope({"service_page_rows": 2}):
            for i in range(4):
                self.event(f"p{i}", echo="pending_echo")
            self.event("fresh")
            self.assertEqual(self.observe()["epoch"], 0)
            self.assertEqual(self.observe()["epoch"], 0)
            self.observe()
            job = self.store.claim_job()
            self.assertEqual([e["id"] for e in job["input"]["events"]], ["fresh"])
            self.event("p1", echo="echo")
            self.event("p2")
            self.assertEqual(self.observe()["job_id"], job["id"])
            accepted = self.finish(job)
            self.header["generation"] += 1
            self.save_header()
            self.observe()
            later = self.store.claim_job()
            self.assertEqual([e["id"] for e in later["input"]["events"]], ["p2"])
            self.assertEqual(self.finish(later)["position"], accepted["position"])
            self.assertEqual(self.observe()["epoch"], 2)
            self.assertFalse(self.store.has_waiter())

    def test_missing_job_preserves_memory_and_only_unfinished_work_is_rebuilt(self):
        self.event("a")
        self.observe()
        note = dict(target="a", evidence="a", reason="Follow up", check_when="New input")
        done = self.finish(self.store.claim_job(), memory=[note])
        self.remove(done["job_id"])
        status = self.observe()
        self.assertEqual(status["job_state"], "unavailable")
        self.assertEqual(status["memory"], [note])
        self.assertFalse(self.store.has_waiter())
        self.event("b")
        self.observe()
        lost = self.store.claim_job()
        self.remove(lost["id"])
        self.assertEqual(supervisor.status(self.runtime)["job_state"], "unavailable")
        rebuilt = self.observe()
        self.assertNotEqual(rebuilt["job_id"], lost["id"])
        self.assertEqual(rebuilt["cursor"], done["cursor"])
        self.assertEqual(self.finish(lost, "stale"), rebuilt)
        current = self.store.claim_job()
        self.assertEqual(current["input"]["memory"], [note])
        self.assertEqual([e["id"] for e in current["input"]["events"]], ["b"])
        self.assertEqual(self.finish(current), self.observe())

    def test_invalid_receipts_cannot_poison_following_inputs(self):
        with self.db.write() as conn:
            for i, result in enumerate([True, {"accepted": True}, {"accepted": True, "id": []}]):
                self.db._put(conn, "service_commands", f"broken{i}", dict(
                    checkpoint="service:" + self.store.id, method="work_pause", result=result))
        self.event("valid")
        self.observe()
        job = self.store.claim_job()
        self.assertEqual([e["id"] for e in job["input"]["events"]], ["valid"])
        status = self.finish(job)
        self.assertEqual(status["last_invalid_event"]["id"], "broken2")
        self.assertEqual(status, self.observe())
        self.assertFalse(self.store.has_waiter())

    def test_earlier_inline_pending_offsets_are_revisited_without_replaying_history(self):
        self.event("pending", echo="pending_echo")
        self.event("accepted")
        with self.db.write() as conn:
            positions = [r[0] for r in conn.execute(
                "SELECT rowid FROM records WHERE section='service_events' ORDER BY rowid")]
            state = supervisor._state(conn, self.store)
            state.update(epoch=1, cursor=1, position=positions[1], pending=[positions[0]], event_count=1)
            self.db._put(conn, "service_supervisor", self.store.id, state)
        self.assertEqual(self.observe()["epoch"], 1)
        self.event("pending")
        self.observe()
        job = self.store.claim_job()
        self.assertEqual([e["id"] for e in job["input"]["events"]], ["pending"])
        self.assertEqual(self.finish(job), self.observe())

    def test_malformed_only_page_is_diagnosed_without_a_model_job(self):
        with self.db.write() as conn:
            self.db._put(conn, "service_commands", "invalid", dict(
                checkpoint="service:" + self.store.id, method="work_retry", result="private data"))
        status = self.observe()
        self.assertEqual(status["last_invalid_event"]["id"], "invalid")
        self.assertNotIn("private data", str(status))
        self.assertEqual(status["epoch"], 0)
        self.assertFalse(self.store.has_waiter())
        self.assertEqual(status, self.observe())

    def test_appending_input_does_not_reset_an_exhausted_retry_budget(self):
        self.store.policy.update(job_seconds=None, job_turns=None)
        self.event("a")
        self.observe()
        job = self.store.claim_job()
        self.store.finish(job, error=ValueError("invalid proposal"))
        failed = supervisor.status(self.runtime)
        self.assertEqual(failed["job_state"], "failed")
        self.event("b")
        self.assertEqual(self.observe(), failed)
        self.assertFalse(self.store.has_waiter())
        self.assertIsNone(self.store.claim_job())

    def test_referenced_job_owned_by_another_service_is_not_exposed_or_modified(self):
        self.event("original")
        status = self.observe()
        with self.db.write() as conn:
            job = self.store.get("jobs", status["job_id"], conn)
            job.update(service_id="other", checkpoint="service:other", state="paused")
            self.db._put(conn, "service_jobs_model", status["job_id"], job)
        self.assertEqual(supervisor.status(self.runtime)["job_state"], "unavailable")
        self.assertNotEqual(self.observe()["job_id"], status["job_id"])
        self.finish(self.store.claim_job())
        with self.db.connection() as conn:
            self.assertEqual(self.db._get(conn, "service_jobs_model", status["job_id"]), job)
