"""Exercise the Supervisor model and settlement boundary without live coordination."""

import io
import json
import subprocess
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from homebrew_harness import RemoteService
from homebrew_harness.cli import main
from homebrew_harness.contracts import SDKError
from homebrew_harness.runtime.limits import limits_scope
from homebrew_harness.services import supervisor, supervisor_coordination as coordination
from homebrew_harness.services.job_contracts import JobContract
from homebrew_harness.services.protocol import response_size
from tests.runtime.test_interaction import eventually
from tests.services import test_supervisor_coordination as fixture

SLEEP = fixture.SLEEP


class DryRunTests(fixture.CoordinationFixture, unittest.TestCase):
    def preview(self, request_id="test"):
        receipt = self.service.supervisor_dry_run(request_id=request_id)
        job = self.claim()
        self.assertEqual(job["id"], receipt["job_id"])
        self.assertEqual(job["kind"], "supervisor_dry_run")
        return job

    def run_cli(self, *args):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["service", "--cwd", str(self.control), "supervisor", self.service.id, *args]), 0)
            return json.loads(output.getvalue())

    def protected(self):
        return {key: self.runtime.store.runtime.items(key) for key in (
            "service_supervisor", "service_supervisor_directives", "service_supervisor_pending",
            "service_work", "service_decisions", "service_incidents", "service_operations",
            "service_activity", "service_actions", "service_communication_actions", "service_notifications",
        )}

    def test_cli_replays_conflicting_and_independent_edits_with_coordination_off(self):
        self.open(automatic=True, supervisor=False, supervisor_coordination=False)
        first, second = [self.work(name, run_spec={"write_paths": ["src/config.py"]})
                         for name in ("Change the default port to 80", "Change the default port to 81")]
        before = self.protected()
        base = "port = 0\n" + "# context\n" * 10 + "retries = 0\n"
        paths = [self.root / name for name in ("ours", "base", "theirs")]
        paths[0].write_text(base.replace("port = 0", "port = 80"))
        paths[1].write_text(base)
        for case, edit, conflict in (("conflict", "port = 81", True), ("independent", "retries = 3", False)):
            # Establish the expected Git result independently of the scripted model decision.
            paths[2].write_text(base.replace("port = 0" if conflict else "retries = 0", edit))
            merge = subprocess.run(["git", "merge-file", "-p", *paths], capture_output=True)
            self.assertEqual(merge.returncode, int(conflict))
            if not conflict:
                self.runtime.store.update_work(self.runtime.header, second["id"], prompt="Change retries to 3")
                before = self.protected()
            action = dict(self.preference(second), reason="Both edits replace the port assignment.")
            self.peer.proposals = [dict(SLEEP, actions=[action] if conflict else [])]
            report = self.run_cli("--dry-run", "--request-id", case)
            self.assertTrue(report["dry_run"])
            self.assertEqual(report["state"], "completed", report)
            proposed = report["result"]["actions"]
            self.assertEqual(proposed, [dict(action, state="would_apply")] if conflict else [])
            if conflict:
                self.assertIn(second["id"], [r.get("id") for r in report["evidence"]])
            self.assertEqual(self.run_cli("--preview", report["job_id"]), report)
            self.assertEqual(self.run_cli("--dry-run", "--request-id", case), report)
            self.assertEqual(self.protected(), before)
            self.assertEqual(self.service.supervisor_status(), {"enabled": False})
            self.assertEqual([w["id"] for w in coordination.ready(self.runtime)], [first["id"], second["id"]])
            request = self.peer.models[-1]
            self.assertIn("src/config.py", str(request["messages"]))
            tools = {t["function"]["name"] for t in request["tools"]}
            self.assertTrue({"service_read", "service_propose"} <= tools)
            self.assertFalse(tools - {"service_read", "service_propose", "compact", "load_skill"})
        self.assertEqual(len(self.peer.models), 2)
        self.assertFalse(self.peer.writes)

    def test_all_six_actions_leave_live_records_and_the_next_batch_intact(self):
        self.open()
        self.hold(self.manager, "claim")
        held = self.work("held")
        directive, = self.settle(self.shift(), self.preference(held))
        a, b = self.work("one"), self.work("two")
        paused = self.work("paused", pause_requested=True)
        ids = [self.question("Pick an interface"), self.question("Pick a name")]
        self.change(self.seed(), state="blocked", error="offline")
        with self.store.db.write() as conn:
            self.store.put(conn, "events", dict(id="external", content={"body": "New information"}))
        self.manager.observe()
        live = self.claim()
        with self.assertRaises(ValueError):
            self.service.supervisor_preview(live["id"])
        before = self.protected()
        job = self.preview()
        incident = next(r["incident_id"] for r in job["input"]["facts"] if r.get("incident_id"))
        self.assertEqual(job["input"]["events"], live["input"]["events"])
        self.assertTrue(job["input"]["prior_receipts"])
        actions = [
            dict(kind="release", work_id=held["id"], directive_id=directive["directive_id"], reason="Clear"),
            self.preference(a, "prefer"), self.preference(b), self.plan(paused),
            dict(kind="diagnose", incident_id=incident, reason="Check failure"),
            dict(kind="brief", decision_ids=ids, summary="Two related decisions"),
        ]
        note = dict(target=a["id"], evidence=b["id"], reason="Related", check_when="After migration")
        with patch.object(coordination, "_execute", side_effect=AssertionError("dispatched")):
            settled = self.store.finish(job, dict(memory=[note], next_check_at=time.time()+500, actions=actions))
        self.assertEqual(settled["state"], "completed")
        result = self.service.supervisor_preview(job["id"])["result"]
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["memory"], [note])
        self.assertEqual([r["state"] for r in result["actions"]], ["would_apply"] * 6)
        self.assertEqual([r["id"] for r in result["actions"][-1]["refs"]], ids)
        self.assertEqual(self.protected(), before)
        self.assertEqual(self.store.job_get(live["id"])["state"], "running")
        self.assertIsNone(self.claim())
        self.assertEqual(self.store.finish(live, SLEEP)["state"], "completed")
        self.assertFalse(self.service.supervisor_status()["memory"])
        self.assertIsNone(self.service.supervisor_status()["next_check_at"])

    def test_frozen_evidence_and_late_authority_change_over_real_http(self):
        self.open(automatic=True, supervisor_coordination=False)
        work = self.work("before")
        self.peer.hold = threading.Event()
        self.addCleanup(self.peer.hold.set)
        self.peer.proposals = [dict(SLEEP, actions=[self.preference(work)])]
        with RemoteService.from_root(self.control) as reader:
            with self.assertRaises(SDKError):
                reader.supervisor_dry_run()
            with RemoteService.from_root(self.control, control=True) as remote:
                job_id = remote.supervisor_dry_run()["job_id"]
            eventually(lambda: self.peer.models, 10)
            self.runtime.store.update_work(self.runtime.header, work["id"],
                                           authority=dict(work["authority"], revoked=True))
            self.peer.hold.set()
            eventually(lambda: reader.supervisor_preview(job_id)["state"] == "completed", 12)
            report = reader.supervisor_preview(job_id)
        self.assertTrue(report["evidence"][0]["start_eligible"])
        self.assertEqual(report["result"]["actions"][0]["state"], "stale")
        self.assertFalse(self.runtime.store.runtime.items("service_supervisor_directives"))
        self.assertEqual(self.service.supervisor_status()["cursor"], 0)

    def test_preview_uses_frozen_pages_and_rejects_out_of_scope_actions(self):
        self.open()
        for i in range(14):
            self.work(str(i), pause_requested=True)
        job = self.preview()
        contract = JobContract(self.store, job)
        self.assertEqual(len(contract.input()["overview_preview"]), 10)
        self.assertEqual(len(contract.override("overview", "facts")), 28)
        agent = self.runtime.maintenance.agent
        with patch.object(agent, "job", job):
            page = json.loads(agent.read("overview", "facts", limit=100))
            with self.assertRaises(ValueError):
                agent.read("overview", "facts", offset=page["next_offset"], expected_version="older")
            following = json.loads(agent.read("overview", "facts", offset=page["next_offset"],
                                             expected_version=page["version"]))
            self.assertEqual(following["version"], page["version"])
        with self.assertRaises(ValueError):
            contract.authorize("work", job["target"])
        action = self.plan(self.work("later", pause_requested=True))
        for invalid in (action, dict(action, kind="publish"), dict(action, execute=True)):
            with self.assertRaises(ValueError):
                contract.validate(dict(SLEEP, actions=[invalid]))
        with self.store.db.write() as conn, self.assertRaises(ValueError):
            coordination.apply(self.store, conn, job, [])
        self.store.finish(job, error=ValueError("invalid proposal"))
        self.assertEqual(self.service.supervisor_preview(job["id"])["state"], "failed")
        self.assertFalse(self.store.has_waiter())
        self.assertEqual(self.service.supervisor_status()["epoch"], 0)

    def test_manual_attempts_are_bounded_even_with_unlimited_live_retries(self):
        self.open()
        with patch.dict(self.store.policy, job_attempts=None):
            job = self.preview()
            for attempt in (1, 2):
                self.assertEqual(job["attempts"], attempt)
                failed = self.store.finish(job, error=ValueError("invalid proposal"))
                self.assertEqual(failed["state"], "failed")
                if attempt == 1:
                    self.service.retry_job(job["id"])
                    job = self.claim()
        self.assertFalse(self.store.has_waiter())
        self.assertEqual(self.service.supervisor_status()["epoch"], 0)

    def test_large_preview_keeps_frozen_evidence_and_full_result_pageable(self):
        self.open()
        works = [self.work(str(i)) for i in range(12)]
        job = self.preview()
        notes = [dict(target=w["id"], evidence=w["id"], reason="证" * 240, check_when="查" * 240)
                 for w in works]
        self.store.finish(job, dict(SLEEP, memory=notes))
        with limits_scope({"control_frame_bytes": 16384}):
            # Enter below the SDK wrapper, which restores the host's configured limits.
            report = self.runtime.dispatch(self.service.id, "supervisor_preview", {"id": job["id"]})
            self.assertLessEqual(response_size(self.service.id, report), 16384)
            self.assertIn("read_full", report)
            self.assertNotIn("result", report)
            raw, offset, version = "", 0, None
            while offset is not None:
                page = self.service.record("jobs", job["id"], offset=offset, limit=2000, expected_version=version)
                raw += page["text"]
                offset, version = page["next_offset"], page["version"]
            self.assertEqual(json.loads(raw)["result"]["memory"], notes)
            self.assertEqual(json.loads(raw)["input"]["facts"], job["input"]["facts"])
        self.assertFalse(self.service.supervisor_status()["memory"])

    def test_expiry_and_pause_while_in_flight_only_change_preview(self):
        self.open()
        work = self.work("ready")
        job = self.preview()
        action = self.preference(work)
        with patch.object(coordination.time, "time", return_value=action["expires_at"] + 1):
            self.store.finish(job, dict(SLEEP, actions=[action]))
        self.assertEqual(self.service.supervisor_preview(job["id"])["result"]["actions"][0]["state"], "stale")
        job = self.preview("second")
        self.service.pause("execution")
        self.store.finish(job, dict(SLEEP, actions=[self.preference(work)]))
        self.assertEqual(self.service.supervisor_preview(job["id"])["result"]["actions"][0]["state"], "stale")
        with self.assertRaises(ValueError):
            self.service.supervisor_dry_run()
        self.assertEqual(coordination.ready(self.runtime), [work])

    def test_restart_preserves_queued_preview_without_live_coordination(self):
        self.open(supervisor=False, supervisor_coordination=False)
        self.seed()
        queued = self.run_cli("--dry-run", "--wait", "0", "--request-id", "resume")
        self.assertEqual(queued["state"], "queued")
        receipt = self.service.supervisor_dry_run(request_id="resume")
        self.assertEqual(queued["job_id"], receipt["job_id"])
        self.service.stop()
        self.assertTrue(self.service.wait_closed(8))
        self.peer.proposals = [SLEEP]
        resumed = self.host.services.start(identity=self.service.id)
        self.addCleanup(lambda: (resumed.close(), resumed.wait_closed(8)))
        self.assertEqual(resumed.supervisor_dry_run(request_id="resume"), receipt)
        eventually(lambda: resumed.supervisor_preview(receipt["job_id"])["state"] == "completed", 12)
        self.assertEqual(resumed.supervisor_status(), {"enabled": False})
        self.assertEqual(len(self.peer.models), 1)

    def test_resolution_followed_by_a_quiet_day_never_replays_preview(self):
        self.open()
        discussion = self.seed()
        self.change(discussion, state="blocked", error="offline")
        job = self.shift()
        note = dict(target=discussion["id"], evidence=discussion["id"], reason="Observe", check_when="Resolved")
        self.store.finish(job, dict(SLEEP, memory=[note]))
        trial = self.preview()
        self.assertEqual(trial["input"]["memory"], [note])
        self.store.finish(trial, SLEEP)
        self.assertEqual(self.service.supervisor_status()["memory"], [note])
        self.change(discussion, state="resolved")
        self.store.finish(self.shift(), SLEEP)
        status = self.service.supervisor_status()
        self.assertFalse(status["memory"])
        for hour in range(25):
            supervisor.observe(self.runtime, now=time.time()+3600*hour)
        self.assertEqual(self.service.supervisor_status(), status)
        self.assertIsNone(self.claim())
        self.assertFalse(self.peer.models)
