"""One read-only overview across local, remote and operator controls."""

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from homebrew_harness import RemoteService
from homebrew_harness.cli import main
from homebrew_harness.contracts import SDKError
from homebrew_harness.platforms.contracts import ObjectRef
from homebrew_harness.runtime.runtime_state import RecoveryRequired
from homebrew_harness.security.approval_review import ReviewConfig
from homebrew_harness.services import overview
from homebrew_harness.services.protocol import response_size
from tests.services import test_inbox, test_incident_reliability, test_isolated_workspaces as isolated
from tests.services.delivery import test_flow as delivery


class OverviewTests(unittest.TestCase):
    setUp = test_inbox.InboxTests.setUp
    start = test_inbox.InboxTests.start
    seed = test_inbox.InboxTests.seed
    set_frame_limit = test_inbox.InboxTests.set_frame_limit

    def test_service_decisions_cli_and_remote_share_one_version(self):
        service = self.start(auto=False)
        service.pause("all")
        first = self.seed(service, "Check password=abcdefghijklmnop \x1b[31m", disposition="needs_info")
        self.seed(service, "old plan", elapsed=30)
        stale = self.seed(service, "outdated")
        store = service.runtime.maintenance.store
        with store.db.write() as conn:
            work = store.get("work", stale["work_id"], conn)
            store.put(conn, "work", dict(work, requirements_revision=work["requirements_revision"] + 1))
        page = service.overview(section="decisions")
        self.assertEqual([r["state"] for r in page["items"]], ["pending", "expired", "unavailable"])
        self.assertEqual(page["items"][0]["id"], first["id"])
        self.assertEqual(page["items"][2]["reason"], "requirements_changed")
        self.assertNotIn("abcdefghijklmnop", str(page))
        self.assertNotIn("\x1b", page["items"][0]["preview"])
        self.assertNotIn("outdated", str(page))
        with RemoteService.from_root(self.control) as remote:
            work = remote.overview(section="work", expected_version=page["version"])
            self.assertEqual([w["waiting_on"] for w in work["items"]], ["maintainer", "unknown", "unknown"])
        args = ["service", "--cwd", str(self.control), "overview", service.id, "--section", "decisions"]
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(args + ["--json"]), 0)
        self.assertEqual(json.loads(output.getvalue())["items"], page["items"])
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(args + ["--limit", "1"]), 0)
        self.assertIn("waiting on maintainer", output.getvalue())
        self.assertIn("--cursor 1 --expected-version " + page["version"], output.getvalue())

    def test_requirements_change_during_read_cannot_split_work_and_decision(self):
        service = self.start(auto=False)
        service.pause("all")
        request = self.seed(service, "Check current requirements")
        store = service.runtime.maintenance.store
        sample = service.runtime.native_requests

        def change_during_read(*args, **kwargs):
            # Commit on a separate connection after the Service snapshot is open.
            if "active_works" in kwargs:
                with store.db.write() as conn:
                    work = store.get("work", request["work_id"], conn)
                    store.put(conn, "work", dict(work, requirements_revision=work["requirements_revision"] + 1))
            return sample(*args, **kwargs)

        with patch.object(service.runtime, "native_requests", side_effect=change_during_read):
            before = service.overview()
        after = service.overview()
        self.assertNotEqual(before["version"], after["version"])
        for page, state, revision in ((before, "pending", 0), (after, "unavailable", 1)):
            rows = {item["section"]: item for item in page["items"]}
            self.assertEqual(rows["decisions"]["state"], state)
            self.assertEqual(rows["work"]["requirements_revision"], revision)

    def test_small_frames_and_controls_between_pages(self):
        self.set_frame_limit(1024)
        service = self.start(auto=False)
        service.pause("all")
        requests = [self.seed(service, "界" * 200) for _ in range(4)]
        ids, cursor, version = [], 0, None
        with RemoteService.from_root(self.control) as remote:
            while cursor is not None:
                page = remote.overview(section="decisions", cursor=cursor, expected_version=version)
                self.assertLessEqual(response_size(service.id, page), 1024)
                self.assertTrue(page["items"][0]["details_omitted"])
                ids.extend(r["id"] for r in page["items"])
                version, cursor = page["version"], page["next_cursor"]
        self.assertEqual(ids, [r["id"] for r in requests])
        work = service.work.get(requests[0]["work_id"])
        work.pause()
        with self.assertRaisesRegex(SDKError, "changed between pages"):
            service.overview(section="decisions", cursor=1, expected_version=version)
        work.resume()
        work.cancel()
        changes = service.overview(section="changes", limit=3)["items"]
        self.assertEqual([c["kind"] for c in changes], ["work_cancel", "work_resume", "work_pause"])
        self.assertTrue(all(c["work_id"] == work.id for c in changes))
        self.assertEqual(service.overview()["counts"]["work"], 3)

    def test_pause_and_recovery_have_their_own_wait_independent_of_approvals(self):
        service = self.start(auto=False)
        service.pause("all")
        work = service.work.get(self.seed(service, "Review this")["work_id"])
        review = service.runtime.approval_review
        review.config = ReviewConfig(mode="auto_review", kinds=("work_authority",))
        work.pause()

        def check(work_wait, decision_wait):
            rows = {r["section"]: r for r in service.overview()["items"]}
            self.assertEqual(rows["work"]["waiting_on"], work_wait)
            self.assertEqual(rows["blockers"]["code"], "work_paused")
            self.assertEqual(rows["blockers"]["waiting_on"], work_wait)
            self.assertEqual(rows["decisions"]["waiting_on"], decision_wait)

        check("maintainer", "runtime")
        review.config = ReviewConfig(mode="manual")
        work.plan_recovery("Inspect current evidence")
        check("runtime", "maintainer")

    def test_unavailable_workspace_does_not_inherit_a_delegated_wait(self):
        service = self.start(auto=False)
        service.pause("all")
        request = self.seed(service, "Renew authority")
        runtime = service.runtime
        runtime.approval_review.config = ReviewConfig(mode="auto_review", kinds=("work_authority",))
        # The active Run cannot supply native requests. Its service decision is still visible.
        work = service.store.work(request["work_id"])
        active = dict(work, state="in_progress", run_id="run_" + "a" * 32)
        with patch.object(runtime.store, "active_works", return_value=[active]), patch.object(
            runtime, "child_for", side_effect=OSError("unavailable")
        ):
            rows = {r["section"]: r for r in service.overview()["items"]}
        self.assertEqual(rows["blockers"]["code"], "native_requests_unavailable")
        self.assertEqual(rows["work"]["waiting_on"], "unknown")
        self.assertEqual(rows["decisions"]["waiting_on"], "runtime")

    def test_missing_recovery_and_progress_only_affect_their_work(self):
        service = self.start(auto=False)
        service.pause("all")
        work = service.work.submit("Recover")
        work.pause()
        work.plan_recovery()
        healthy = self.seed(service, "Still available")
        store = service.runtime.maintenance.store
        with store.db.write() as conn:
            original = store.get("work", work.id, conn)
            store.put(conn, "work_progress", {"id": "another_progress", "work_id": healthy["work_id"]})
            store.put(conn, "jobs", {"id": "other_job", "kind": "recovery_plan",
                                     "target": healthy["work_id"], "state": "completed"})
        for broken, flag in [
            ({"recovery_request": {"job_id": "other_job"}}, "recovery_unavailable"),
            ({"progress_ref": "another_progress"}, "progress_unavailable"),
            ({"recovery_request": {"job_id": "job_" + "0" * 32}}, "recovery_unavailable"),
            ({"progress_ref": "progress_missing"}, "progress_unavailable"),
            ({"requirements_id": "requirements_missing"}, "recovery_unavailable"),
        ]:
            with self.subTest(flag=flag, reference=list(broken)):
                with store.db.write() as conn:
                    store.put(conn, "work", {**original, **broken})
                page = service.overview(section="work")
                items = {item["id"]: item for item in page["items"]}
                self.assertTrue(items[work.id][flag])
                self.assertEqual(items[work.id]["waiting_on"], "unknown")
                self.assertNotIn("recovery_job_id", items[work.id])
                self.assertEqual(items[healthy["work_id"]]["waiting_on"], "maintainer")
                blocker, = service.overview(section="blockers")["items"]
                self.assertTrue(blocker[flag])
                self.assertEqual(blocker["waiting_on"], "unknown")
                self.assertTrue(service.overview(section="changes")["items"])
                self.assertIn(flag, overview.render_text(page))
        with store.db.write() as conn:
            store.put(conn, "work", original)
        self.assertNotEqual(service.overview()["version"], page["version"])
        self.assertEqual(service.overview(section="blockers")["items"][0]["waiting_on"], "runtime")
        # Database-wide failures must never masquerade as an unreadable job.
        get = store.get

        def fail_read(kind, *args):
            if kind == "jobs":
                raise RecoveryRequired("shared storage needs recovery")
            return get(kind, *args)

        with patch.object(store, "get", side_effect=fail_read):
            with self.assertRaisesRegex(RecoveryRequired, "shared storage"):
                overview.page(service.runtime)

    def test_unreadable_decision_link_does_not_hide_other_pending_requests(self):
        service = self.start(auto=False)
        service.pause("all")
        broken = self.seed(service, "Unavailable")
        good = self.seed(service, "Available")
        store = service.runtime.maintenance.store
        with store.db.write() as conn:
            store.put(conn, "decisions", dict(broken, work_id="work_" + "b" * 32))
        bad, pending = service.overview(section="decisions")["items"]
        self.assertEqual((bad["state"], bad["reason"]), ("unavailable", "reference_unavailable"))
        self.assertEqual((pending["id"], pending["state"]), (good["id"], "pending"))
        self.assertEqual(service.health()["decisions"]["actionable"], 1)

    def test_recovery_job_only_applies_to_current_paused_work(self):
        service = self.start(auto=False)
        service.pause("all")
        work = service.work.submit("Recover")
        work.pause()
        job = work.plan_recovery("Private recovery guidance")["job_id"]
        page = service.overview(section="blockers")
        self.assertNotIn("Private recovery guidance", str(page))
        self.assertEqual(page["items"][0]["recovery_job_id"], job)
        self.assertEqual(page["items"][0]["waiting_on"], "runtime")
        store = service.runtime.maintenance.store
        with store.db.write() as conn:
            row = store.get("work", work.id, conn)
            store.put(conn, "work", dict(row, requirements_revision=row["requirements_revision"] + 1))
        stale = service.overview(section="blockers")["items"][0]
        self.assertNotIn("recovery_job_id", stale)
        self.assertEqual(stale["waiting_on"], "maintainer")
        work.resume()
        with store.db.write() as conn:
            row = store.get("work", work.id, conn)
            store.put(conn, "work", dict(row, error="triage_failed"))
        self.assertEqual(service.overview(section="blockers")["items"][0]["code"], "triage_failed")

    def test_aggregate_blockers_expand_and_history_is_bounded(self):
        service = self.start(auto=False)
        service.pause("all")
        store = service.runtime.maintenance.store
        ids = [service.work.submit("Internal prompt").id for _ in range(2)]
        with store.db.write() as conn:
            for i, wid in enumerate(ids):
                row = store.get("work", wid, conn)
                store.put(conn, "work", dict(row, workspace_sync={"state": "conflict"}))
                store.put(conn, "actions", dict(id=f"action_{i}", state="unknown", work_id=wid))
            for i in range(101):
                store.changed(conn, detail={"job_id": f"job_{i}", "private": "raw details"})
        page = service.overview(section="blockers")
        for code in ("workspace_synchronization_pending", "delivery_inspection_required"):
            self.assertEqual([i["work_id"] for i in page["items"] if i["code"] == code], ids)
        changes = service.overview(section="changes", limit=100)
        self.assertTrue(changes["history_has_more"])
        self.assertEqual([c["job_id"] for c in changes["items"]], [f"job_{i}" for i in range(100, 0, -1)])
        self.assertNotIn("raw details", str(changes))

    def test_restart_and_bounds(self):
        service = self.start(auto=False)
        service.pause("all")
        work = self.seed(service, "waiting")["work_id"]
        before = service.overview(limit=1)
        for invalid in (dict(section="invalid"), dict(limit=True), dict(cursor=-1), dict(limit=101), dict(cursor=999)):
            with self.assertRaises(ValueError):
                overview.page(service.runtime, **invalid)
        service.stop()
        self.assertTrue(service.wait_closed(10))
        resumed = self.host.services.start(identity=service.id)
        self.addCleanup(lambda: (resumed.close(), resumed.wait_closed(10)))
        with self.assertRaisesRegex(SDKError, "changed between pages"):
            resumed.overview(cursor=1, expected_version=before["version"])
        self.assertEqual(resumed.overview(section="work")["items"][0]["id"], work)


class DiscussionTests(unittest.TestCase):
    setUp = test_incident_reliability.IncidentTests.setUp
    start = test_incident_reliability.IncidentTests.start
    open_service = test_incident_reliability.IncidentTests.open_service

    def test_pause_retires_delegated_discussion_decision(self):
        self.open_service()
        service = self.service
        service.pause("all")
        service.runtime.approval_review.config = ReviewConfig(mode="auto_review", kinds=("discussion_requirements",))
        store = self.store.communication
        with store.db.write() as conn:
            subject = ObjectRef("github", "primary", "example/project", "issue", "1", 1).data()
            row = store.new_discussion(subject, "project")
            row["state"] = "ready_for_decision"
            row["projection"]["draft"] = {"scope": "code", "text": "Implement", "acceptance": "Test"}
            store.put(conn, "discussions", row)
            request = store.requirements_request(conn, row, {"category": "feature", "reason": "Review"})
        self.assertEqual(service.overview(section="decisions")["items"][0]["waiting_on"], "runtime")
        service.control_discussion(row["id"], "pause")
        page = service.overview(section="discussions")
        self.assertEqual(page["items"][0]["waiting_on"], "maintainer")
        self.assertEqual(page["counts"]["decisions"], 0)
        self.assertEqual(self.store.get("decisions", request["id"])["state"], "stale")

    def test_all_blockers_and_only_current_evidence(self):
        self.open_service()
        self.service.pause("all")
        store = self.store.communication
        with store.db.write() as conn:
            for i, state in enumerate(["waiting_operator", "waiting_participant"] + ["blocked"] * 105, 1):
                subject = ObjectRef("github", "primary", "example/project", "issue", str(i), i).data()
                row = store.new_discussion(subject, "project")
                row.update(state=state, error_detail="initial fault")
                store.put(conn, "discussions", row)
        first = self.service.overview(section="blockers", limit=100)
        self.assertEqual(first["total"], 105)
        self.assertNotIn("incident_id", first["items"][0])
        rest = self.service.overview(section="blockers", cursor=first["next_cursor"], expected_version=first["version"])
        self.assertEqual(len({r["target"] for r in first["items"] + rest["items"]}), 105)
        discussions = self.service.overview(section="discussions", limit=2)["items"]
        self.assertEqual([r["waiting_on"] for r in discussions], ["maintainer", "participant"])
        self.manager.observe()
        version = self.service.overview(limit=1)["version"]
        current = self.service.overview(section="blockers", cursor=104, expected_version=version)
        self.assertIn("incident_id", current["items"][0])
        with store.db.write() as conn:
            store.put(conn, "discussions", dict(row, error_detail="different fault"))
        with self.assertRaisesRegex(SDKError, "changed between pages"):
            self.service.overview(section="blockers", cursor=104, expected_version=version)
        version = self.service.overview(limit=1)["version"]
        latest = self.service.overview(section="blockers", cursor=104, expected_version=version)["items"][0]
        self.assertNotIn("incident_id", latest)
        self.assertEqual(latest["message"], "different fault")
        self.assertFalse(self.peer.writes)


class DeliveryTests(unittest.TestCase):
    setUp = delivery.FlowTests.setUp
    start = delivery.FlowTests.start
    run_git = delivery.FlowTests.run_git

    def test_missing_and_misdirected_candidates_do_not_hide_other_work(self):
        service = self.start()
        service.pause("all")
        store = service.runtime.maintenance.delivery.store
        wid = service.work.submit("Affected").id
        other = service.work.submit("Independent").id
        cid = "changeset_" + "a" * 32
        with store.db.write() as conn:
            work = store.get("work", wid, conn)
            store.put(conn, "work", dict(work, state="review", changeset_id=cid))
        for target in (None, "work_" + "e" * 32, other):
            with self.subTest(target=target):
                if target:
                    with store.db.write() as conn:
                        store.put(conn, "changesets", dict(id=cid, work_id=target, state="failed",
                                  requirements_revision=0, policy=store.policy, error_detail="unrelated"))
                page = service.overview(section="work")
                rows = {r["id"]: r for r in page["items"]}
                self.assertTrue(rows[wid]["delivery_unavailable"])
                self.assertEqual(rows[wid]["waiting_on"], "unknown")
                self.assertNotIn("delivery_unavailable", rows[other])
                self.assertEqual(page["counts"]["deliveries"], 0)
                self.assertNotIn("unrelated", str(service.overview()))
                self.assertIn("delivery_unavailable", overview.render_text(page))

    def test_current_pr_and_superseded_candidate(self):
        service = self.start()
        service.pause("all")
        wid = service.work.submit("Do not show raw prompts").id
        store = service.runtime.maintenance.delivery.store
        subject = ObjectRef("github", "primary", "example/project", "change_request", "88", 88).data()
        with store.db.write() as conn:
            work = store.get("work", wid, conn)
            row = dict(id="changeset_" + "a" * 32, work_id=wid, state="ci_waiting", revision=1,
                       requirements_revision=work["requirements_revision"], policy=store.policy,
                       change_request=subject)
            store.put(conn, "changesets", row)
            work.update(state="review", changeset_id=row["id"])
            store.put(conn, "work", work)
        result = service.overview()
        self.assertNotIn("Do not show raw prompts", str(result))
        self.assertEqual(result["counts"]["blockers"], 0)
        pr = service.overview(section="deliveries")["items"][0]
        self.assertEqual(pr["change_request"]["number"], 88)
        self.assertEqual(pr["waiting_on"], "external_ci")
        self.assertEqual(service.overview(section="work")["items"][0]["waiting_on"], "external_ci")
        with store.db.write() as conn:
            store.put(conn, "changesets", dict(row, state="review_waiting", error="review_authority_required"))
        self.assertEqual(service.overview(section="deliveries")["items"][0]["waiting_on"], "reviewer")
        with store.db.write() as conn:
            store.put(conn, "work", dict(work, requirements_revision=work["requirements_revision"] + 1))
            store.put(conn, "changesets", dict(row, state="failed", error_detail="late failure"))
        latest = service.overview()
        self.assertEqual(latest["counts"]["deliveries"], 0)
        self.assertEqual(latest["counts"]["blockers"], 0)
        self.assertNotIn("late failure", str(latest))
        item, = service.overview(section="work")["items"]
        self.assertNotIn("delivery_unavailable", item)
        self.assertNotIn("changeset_id", item)
        self.assertEqual(item["waiting_on"], "runtime")
        with store.db.write() as conn:
            renewed = store.get("work", wid, conn)
            store.ms.grant(conn, renewed, {"scope": "code", "plan": "New request"}, "operator:test")
        approved, = service.overview(section="work")["items"]
        self.assertEqual(approved["state"], "approved")
        self.assertEqual(approved["waiting_on"], "runtime")
        self.assertNotIn("delivery_unavailable", approved)

    def test_health_overview_and_incidents_share_the_current_candidate(self):
        service = self.start(operations={"health_seconds": 60})
        service.pause("all")
        store = service.runtime.maintenance.delivery.store
        wid = service.work.submit("Replacement").id
        row = dict(id="changeset_" + "a" * 32, work_id=wid, state="failed", revision=1,
                   requirements_revision=1, policy=store.policy, error_detail="failed delivery")
        with store.db.write() as conn:
            work = store.get("work", wid, conn)
            work.update(state="review", changeset_id=row["id"], requirements_revision=1)
            store.put(conn, "work", work)
        for changes, work_changes, reason in [
            ({"requirements_revision": 0}, {}, None),
            ({"handoff_ref": "older_progress"}, {}, None),
            ({"policy": "old_policy"}, {}, "policy_changed"),
            ({}, {"authority": {"revoked": True}}, "authority_revoked"),
            ({}, {"cancel_requested": True}, "cancel_requested"),
            ({}, {}, "current"),
        ]:
            with self.subTest(changes=changes, work_changes=work_changes):
                with store.db.write() as conn:
                    store.put(conn, "work", {**work, **work_changes})
                    store.put(conn, "changesets", {**row, **changes})
                expected = int(reason == "current")
                self.assertEqual(sum(i["code"] == "delivery_blocked" for i in service.health()["issues"]), expected)
                service.runtime.operations.observe()
                incidents = service.store.runtime.items("service_incidents").values()
                self.assertEqual(sum(i["issue"]["code"] == "delivery_blocked" for i in incidents), expected)
                page = service.overview()
                self.assertEqual(page["counts"]["deliveries"], expected)
                self.assertEqual(page["counts"]["blockers"], expected)
                item, = service.overview(section="work")["items"]
                self.assertNotIn("delivery_unavailable", item)
                if expected:
                    self.assertIn("incident_id", page["items"][0])
                else:
                    self.assertEqual(item.get("delivery_inactive_reason"), reason)

        # A real incident must also resolve when a replacement supersedes it.
        with store.db.write() as conn:
            store.put(conn, "work", dict(work, requirements_revision=2))
        service.runtime.operations.observe()
        incidents = service.store.runtime.items("service_incidents").values()
        self.assertEqual([r["state"] for r in incidents if r["issue"]["code"] == "delivery_blocked"], ["resolved"])


class RunTests(unittest.TestCase):
    setUp = isolated.WorkspaceTests.setUp
    host = isolated.WorkspaceTests.host
    spec = isolated.WorkspaceTests.spec
    start = isolated.WorkspaceTests.start
    wait_for_work = isolated.WorkspaceTests.wait_for_work
    pending_attention = isolated.WorkspaceTests.pending_attention

    def test_native_request_and_unavailable_workspace(self):
        host, _ = self.host([isolated.tool("request_attention", isolated.ATTENTION), isolated.reply("Done")])
        service = self.start(host)
        work = service.work.submit("Wait")
        request = self.pending_attention(work)
        initial = service.overview(section="decisions")["items"][0]
        self.assertEqual(initial["work_id"], work.id)
        self.assertEqual(initial["id"], request.ref.id)
        self.assertEqual(initial["waiting_on"], "maintainer")
        with patch.object(service.runtime, "child_for", side_effect=OSError("missing")):
            unavailable = service.overview()
            self.assertEqual(unavailable["counts"]["decisions"], 0)
            self.assertIn(("native_requests_unavailable", work.id),
                          [(r.get("code"), r.get("work_id")) for r in unavailable["items"]])
