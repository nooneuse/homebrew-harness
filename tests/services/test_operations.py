"""Service operations preserve native ownership and keep HTTP controls observable."""

import json
import os
import shutil
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from homebrew_harness import RemoteService
from homebrew_harness.contracts import SDKError
from homebrew_harness.services import work_actions
from homebrew_harness.services.maintenance import Maintenance
from homebrew_harness.services.operations import backup, retention
from tests.services import test_runtime as fixture
from tests.runtime.test_interaction import eventually
from tests.support.clients import reply


class OperationTests(unittest.TestCase):
    setUp = fixture.ServiceRuntimeTests.setUp
    host = fixture.ServiceRuntimeTests.host
    spec = fixture.ServiceRuntimeTests.spec

    def wait_operation(self, service, row):
        def done():
            current = service.operation(row["id"])
            if current["state"] == "blocked":
                raise AssertionError(current)
            return current if current["state"] == "completed" else None

        return eventually(done, 15)

    def wait_blocked(self, service, row, detail):
        def blocked():
            current = service.operation(row["id"])
            if current["state"] == "completed":
                raise AssertionError(current)
            return current if current["state"] == "blocked" else None

        self.assertIn(detail, eventually(blocked, 15)["error_detail"])

    def test_idle_health_makes_no_model_calls_and_park_keeps_http(self):
        host, model = self.host([])
        service = host.services.start(self.spec())
        self.addCleanup(lambda: (service.close(), service.wait_closed(8)))
        self.assertTrue(service.health()["ready"])
        first = service.quiesce(request_id="park")
        self.wait_operation(service, first)
        self.assertEqual(service.quiesce(request_id="park")["id"], first["id"])
        with RemoteService.from_root(self.control, control=True) as remote:
            self.assertEqual(remote.health()["operations_phase"], "parked")
            self.assertTrue(remote.health()["live"])
            self.assertFalse(remote.health()["ready"])
            with self.assertRaises(SDKError):
                remote.work.submit("Do not run while parked")
            self.wait_operation(remote, remote.resume_operations())
            self.assertTrue(remote.health()["ready"])
        self.assertEqual(model.requests, [])

    def test_park_waits_for_native_pause_and_resumes_same_run(self):
        # Park can interrupt an in-flight first response. The same Run may
        # need another model call after resume, depending on when park wins.
        host, _ = self.host([reply("Done"), reply("Done")])
        service = host.services.start(self.spec())
        self.addCleanup(lambda: (service.close(), service.wait_closed(8)))
        work = service.work.submit("Complete a bounded task")
        eventually(lambda: work.snapshot().details["run_id"], 10)
        identity = work.snapshot().details["run_id"]
        self.wait_operation(service, service.quiesce())
        self.assertFalse(work.snapshot().execution_pending)
        self.wait_operation(service, service.resume_operations())
        eventually(lambda: work.snapshot().state == "review", 15)
        self.assertEqual(work.snapshot().details["run_id"], identity)

    def test_stop_command_wins_during_unpark_worker_launch(self):
        self._assert_stop_wins_during_unpark("stop")

    def test_owner_close_wins_during_unpark_worker_launch(self):
        self._assert_stop_wins_during_unpark("close")

    def _assert_stop_wins_during_unpark(self, stop_method):
        host, model = self.host([])
        with (self.base / "model.env").open("a") as env:
            env.write(f"WEBHOOK_URL={model.url}/digest\n")
        service = host.services.start(
            self.spec(
                profile="repository_maintenance",
                notifications={"mode": "local", "url_env": "WEBHOOK_URL"},
            )
        )
        self.addCleanup(lambda: (service.close(), service.wait_closed(8)))
        self.wait_operation(service, service.quiesce())
        runtime = service.runtime
        previous = runtime.maintenance
        parked_revision = service.snapshot().revision
        launched = threading.Event()
        release = threading.Event()
        ran = threading.Event()
        threads = []
        start = runtime.workers.start
        loop = Maintenance.loop

        def delay_start(target, *args, **options):
            thread = start(target, *args, **options)
            if options.get("name") == "service-maintenance":
                threads.append(thread)
                launched.set()
                if not release.wait(10):
                    raise AssertionError("Unpark launch was not released.")
            return thread

        def record_loop(maintenance):
            ran.set()
            loop(maintenance)

        with (
            patch.object(runtime.workers, "start", side_effect=delay_start),
            patch.object(Maintenance, "loop", record_loop),
            patch.object(runtime.notifications, "_attempt") as attempt,
        ):
            row = service.resume_operations()
            try:
                self.assertTrue(launched.wait(8))
                getattr(service, stop_method)()
                stopping = service.store.get(service.id)
                self.assertEqual(stopping["state"], "stopping")
                self.assertEqual(stopping["operations_phase"], "parked")
                self.assertEqual(stopping["revision"], parked_revision + 1)
                with self.assertRaises(SDKError):
                    service.send_notification(force=True, request_id="while-stopping")
                self.assertIsNone(service.receipt("while-stopping"))
            finally:
                release.set()
            self.assertTrue(service.wait_closed(15), service.snapshot().data())
            attempt.assert_not_called()

        stopped = service.store.get(service.id)
        self.assertEqual(stopped["state"], "stopped")
        self.assertEqual(stopped["operations_phase"], "parked")
        self.assertEqual(stopped["revision"], stopping["revision"])
        outcome = runtime.operations.get(row["id"])
        self.assertEqual(outcome["state"], "blocked")
        self.assertIn("stopping", outcome["error_detail"])
        self.assertTrue(runtime.notifications.parked.is_set())
        self.assertIsNot(runtime.maintenance, previous)
        self.assertTrue(runtime.maintenance.agent_closed)
        self.assertFalse(ran.is_set())
        self.assertEqual(len(threads), 1)
        threads[0].join(2)
        self.assertFalse(threads[0].is_alive())

    def test_operation_requires_a_real_park_before_acceptance(self):
        host, _ = self.host([])
        service = host.services.start(self.spec())
        self.addCleanup(lambda: (service.close(), service.wait_closed(8)))
        with self.assertRaises(SDKError):
            service.backup()
        self.assertFalse(service.operations()["items"])

    def test_continuation_rejects_symlinked_private_draft_before_reading_source(self):
        outside = self.base / "outside"
        checkout = outside / "workspace"
        checkout.mkdir(parents=True)
        (checkout / "draft.txt").write_text("not owned by the service")
        link = self.control / ".harness/delivery/repairs/fixture"
        link.parent.mkdir(parents=True)
        link.symlink_to(outside, target_is_directory=True)
        work = {
            "id": "work_fixture", "run_workspace": str(link / "workspace"),
            "run_id": None, "pause_requested": True, "revision": 3,
            "run_spec": {"snapshot_limits": {"max_files": 10, "max_bytes": 1024}},
        }
        git = Mock()
        git.head.return_value = None
        maintenance_store = MagicMock()
        maintenance_store.valid_authority.return_value = True
        connection = maintenance_store.db.connection.return_value.__enter__.return_value
        connection.execute.return_value.fetchall.return_value = []
        maintenance_store.store.runtime.get.return_value = None
        runtime = SimpleNamespace(
            id="service_fixture",
            spec=SimpleNamespace(workspace=str(self.workspace)),
            store=SimpleNamespace(root=self.control, runtime=Mock(), work=Mock(return_value=work)),
            maintenance=SimpleNamespace(store=maintenance_store, delivery=SimpleNamespace(git=git)),
        )
        runtime.store.runtime.get.return_value = None
        action = {"mode": "fork", "source_ref": "draft:" + work["id"], "reason": "Continue"}

        with self.assertRaisesRegex(ValueError, "workspace is outside its owner"):
            work_actions.perform(runtime, work["id"], action, work["revision"], "fork-draft")
        self.assertEqual(git.mock_calls, [])
        self.assertFalse((checkout / ".harness").exists())

    def parked_isolated_work(self, **operations):
        host, _ = self.host([reply("Done")])
        service = host.services.start(self.spec(
            workspace_mode="isolated", operations={"mode": "local", **operations},
        ))
        self.addCleanup(lambda: (service.close(), service.wait_closed(15)))
        work = service.work.submit("Complete the isolated Work")
        self.assertEqual(work.wait(20).snapshot.state, "review")
        self.wait_operation(service, service.quiesce())
        return service, work.id, Path(service.store.work(work.id)["run_workspace"])

    def test_backup_mirrors_owned_checkouts_but_not_quarantine_or_primary(self):
        folder = self.base / "backups"
        folder.mkdir(mode=0o700)
        service, identity, isolated = self.parked_isolated_work(backup_directory=str(folder))
        repair = self.control / ".harness/delivery/repairs/fixture/workspace"
        (repair / ".git").mkdir(parents=True)
        (repair / ".git/HEAD").write_text("ref: refs/heads/work\n")
        (repair / "draft.txt").write_text("repair draft")
        (isolated / ".git").write_text("gitdir: ../repo.git\n")
        (isolated / "src").mkdir()
        (isolated / "src/draft.txt").write_text("isolated draft")
        # This historically recorded repair root has no native database yet.
        work = service.store.work(identity)
        service.store.update_work(
            service.runtime.header, identity,
            run_locations={**work.get("run_locations", {}), "prior-repair": str(repair)},
        )
        quarantine = self.control / ".harness/service_operations/quarantine"
        quarantine.mkdir(parents=True)
        (quarantine / "outside").symlink_to(self.workspace, target_is_directory=True)
        (self.workspace / "draft.txt").write_text("primary draft")

        backup = self.wait_operation(service, service.backup())
        manifest = json.loads((folder / backup["id"] / "manifest.json").read_text())
        labels = {path: name for name, path in manifest["roots"].items()}
        for root, names in ((isolated, ("src/draft.txt", ".git")), (repair, ("draft.txt", ".git/HEAD"))):
            for name in names:
                self.assertIn(labels[str(root)] + "/attachments/" + name, manifest["files"])
        self.assertNotIn(labels[str(repair)] + "/database.sqlite3", manifest["files"])
        self.assertFalse(any("/quarantine/" in name for name in manifest["files"]))

        (self.workspace / "draft.txt").write_text("new primary draft")
        (isolated / "src/draft.txt").unlink()
        (isolated / "src").rmdir()
        (isolated / "src").symlink_to(self.workspace, target_is_directory=True)
        (isolated / ".git").write_text("changed pointer")
        (isolated / "stale.txt").write_text("stale isolated draft")
        (repair / "draft.txt").unlink()
        (repair / "draft.txt").mkdir()
        (repair / "draft.txt/stale").write_text("stale repair draft")
        (repair / ".git/stale").write_text("stale Git state")
        (repair / ".env").write_text("excluded from the backup namespace")
        self.wait_operation(service, service.restore_backup(backup["id"]))

        self.assertFalse((isolated / "src").is_symlink())
        self.assertEqual((isolated / "src/draft.txt").read_text(), "isolated draft")
        self.assertEqual((isolated / ".git").read_text(), "gitdir: ../repo.git\n")
        self.assertFalse((isolated / "stale.txt").exists())
        self.assertEqual((repair / "draft.txt").read_text(), "repair draft")
        self.assertEqual((repair / ".git/HEAD").read_text(), "ref: refs/heads/work\n")
        self.assertFalse((repair / ".git/stale").exists())
        self.assertTrue((repair / ".env").exists())
        self.assertEqual((self.workspace / "draft.txt").read_text(), "new primary draft")

    def test_restore_read_failure_leaves_private_draft_files_intact(self):
        folder = self.base / "backups"
        folder.mkdir(mode=0o700)
        service, _, isolated = self.parked_isolated_work(backup_directory=str(folder))
        draft = isolated / "draft.txt"
        draft.write_text("saved draft")
        replacement = isolated / "replacement.txt"
        replacement.write_text("saved replacement")
        saved = self.wait_operation(service, service.backup())
        renamed = isolated / "renamed.txt"
        draft.rename(renamed)
        replacement.write_text("new replacement")
        read_member = backup.read
        reads = 0

        def fail_after_verification(root, member, limit):
            nonlocal reads
            if member.endswith("/attachments/replacement.txt"):
                reads += 1
                if reads == 2:
                    raise ValueError("Backup member could not be read after verification.")
            return read_member(root, member, limit)

        with patch.object(backup, "read", side_effect=fail_after_verification):
            row = service.restore_backup(saved["id"])
            self.wait_blocked(service, row, "could not be read after verification")
        self.assertEqual(renamed.read_text(), "saved draft")
        self.assertFalse(draft.exists())
        self.assertEqual(replacement.read_text(), "new replacement")

        oversized = b"X" * 4_000_001
        replacement.write_bytes(oversized)
        retried = service.retry_operation(row["id"])
        self.wait_blocked(service, retried, "snapshot exceeds the host size limit")
        self.assertEqual(renamed.read_text(), "saved draft")
        self.assertFalse(draft.exists())
        self.assertEqual(replacement.read_bytes(), oversized)

    def test_retention_apply_rejects_a_preview_after_unpark(self):
        service, _, _ = self.parked_isolated_work()
        plan = self.wait_operation(service, service.retention_preview())
        self.wait_operation(service, service.resume_operations())
        # Execute directly to exercise the worker's guard, not command admission.
        with self.assertRaisesRegex(ValueError, "requires parked"):
            service.runtime.operations.perform({"kind": "retention_apply", "payload": {"id": plan["id"]}})

    def test_open_discussion_pins_failed_work_workspace(self):
        service, identity, workspace = self.parked_isolated_work(candidate_retention_days=1)
        service.store.update_work(
            service.runtime.header, identity, state="failed", created_at=time.time() - 2 * 86400,
        )
        discussion = {
            "id": "discussion_fixture", "work_id": identity, "state": "waiting_participant",
            "checkpoint": "service:" + service.id,
        }
        with service.store.db.write() as conn:
            service.store.db._put(conn, "service_discussions", discussion["id"], discussion)
        pinned = self.wait_operation(service, service.retention_preview())
        self.assertEqual(pinned["result"]["workspaces"], [])

        with service.store.db.write() as conn:
            service.store.db._put(conn, "service_discussions", discussion["id"], {**discussion, "state": "settled"})
        settled = self.wait_operation(service, service.retention_preview())
        self.assertEqual([item["workspace"] for item in settled["result"]["workspaces"]], [str(workspace)])

    def test_workspace_retirement_replays_after_intent_rename_and_removal(self):
        service, identity, workspace = self.parked_isolated_work(candidate_retention_days=1)
        service.store.update_work(
            service.runtime.header, identity, state="failed", created_at=time.time() - 2 * 86400,
        )
        plan = self.wait_operation(service, service.retention_preview())
        item, = plan["result"]["workspaces"]
        key = "workspace:" + item["id"]
        quarantine = self.control / ".harness/service_operations/quarantine/workspaces" / identity / workspace.parent.name
        manager = service.runtime.operations
        rename, rmtree, update = os.rename, shutil.rmtree, manager.update

        def interrupt_rename(src, dst, *args, **kwargs):
            if src == workspace.parent.name and kwargs.get("src_dir_fd") is not None:
                raise ValueError("Interrupted before workspace rename.")
            return rename(src, dst, *args, **kwargs)

        def interrupt_remove(path, *args, **kwargs):
            if path == workspace.parent.name and kwargs.get("dir_fd") is not None:
                raise ValueError("Interrupted before quarantine removal.")
            return rmtree(path, *args, **kwargs)

        def interrupt_progress(row, **changes):
            if key in changes.get("progress", {}).get("completed", {}):
                raise ValueError("Interrupted before retirement progress publication.")
            return update(row, **changes)

        def blocked(row, detail):
            saved = eventually(lambda: manager.get(row["id"]) if manager.get(row["id"])["state"] == "blocked" else None, 15)
            self.assertIn(detail, saved["error_detail"])

        with patch.object(retention.os, "rename", side_effect=interrupt_rename):
            row = service.retention_apply(plan["id"])
            blocked(row, "before workspace rename")
        self.assertTrue(workspace.exists())
        self.assertFalse(quarantine.exists())
        marked = service.store.work(identity)
        self.assertEqual(marked["retired_workspaces"], [str(workspace)])

        with patch.object(retention.shutil, "rmtree", side_effect=interrupt_remove) as remove:
            remove.avoids_symlink_attacks = rmtree.avoids_symlink_attacks
            service.retry_operation(row["id"])
            blocked(row, "before quarantine removal")
        self.assertFalse(workspace.exists())
        self.assertTrue(quarantine.is_dir())

        with patch.object(manager, "update", side_effect=interrupt_progress):
            service.retry_operation(row["id"])
            blocked(row, "before retirement progress publication")
        self.assertFalse(quarantine.exists())

        done = self.wait_operation(service, service.retry_operation(row["id"]))
        self.assertEqual(done["result"][key], {"retired": True})
        self.assertEqual(service.store.work(identity)["revision"], marked["revision"])

    def test_candidate_retirement_replays_after_committing_artifacts_retired(self):
        service, identity, _ = self.parked_isolated_work(candidate_retention_days=1)
        service.store.update_work(service.runtime.header, identity, state="failed")
        record_id = "changeset_fixture"
        candidate = self.control / ".harness/delivery/candidates" / record_id / "1/workspace"
        candidate.mkdir(parents=True)
        (candidate / "draft.txt").write_text("retired draft")
        changeset = {
            "id": record_id, "work_id": identity, "state": "failed", "revision": 3,
            "created_at": time.time() - 2 * 86400, "attempts": 1,
            "candidate": {"workspace": str(candidate), "commit": "head", "files": {}},
            "checkpoint": "service:" + service.id,
        }
        with service.store.db.write() as conn:
            service.store.db._put(conn, "service_changesets", record_id, changeset)
        plan = self.wait_operation(service, service.retention_preview())
        self.assertEqual([item["id"] for item in plan["result"]["candidates"]], [record_id])
        retire = retention.retire_candidate

        def interrupt_after_retiring(*args, **kwargs):
            retire(*args, **kwargs)
            raise ValueError("Interrupted after candidate retirement commit.")

        with patch.object(retention, "retire_candidate", side_effect=interrupt_after_retiring):
            row = service.retention_apply(plan["id"])
            self.wait_blocked(service, row, "after candidate retirement commit")
        self.assertFalse(candidate.parent.exists())
        marked = service.store.runtime.get("service_changesets", record_id)
        self.assertTrue(marked["candidate"]["artifacts_retired"])
        self.assertNotIn("files", marked["candidate"])
        self.assertEqual(marked["revision"], changeset["revision"] + 1)

        done = self.wait_operation(service, service.retry_operation(row["id"]))
        self.assertEqual(done["result"]["candidate:" + record_id], {"retired": True})
        self.assertEqual(service.store.runtime.get("service_changesets", record_id), marked)
