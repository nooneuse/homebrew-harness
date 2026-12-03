"""Opt-in workspace provisioning, delivery, restart, and service operations."""

import json
import os
import signal
import subprocess
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from examples.delivery_fixture import completion
from homebrew_harness import ServiceSpec
from homebrew_harness.configuration import DEFAULT_SHUTDOWN_SECONDS
from homebrew_harness.services.launcher import live
from homebrew_harness.services.operations.retention import roots
from homebrew_harness.services.operations.spec import validate as operations_spec
from homebrew_harness.services.spec import fingerprint, request_key
from homebrew_harness.services.work_workspaces import (
    is_isolated_workspace,
    is_owned_workspace,
    prepare_work_workspace,
)
from tests.runtime.test_interaction import eventually
from tests.services import test_operations as operations_fixture
from tests.services import test_runtime as runtime_fixture
from tests.services.delivery import test_flow as delivery_fixture
from tests.support.clients import call, reply
from tests.support.services import ready_service


def location(service, work):
    return Path(service.store.work(work.id)["run_workspace"])


def tool(name, arguments):
    return reply(calls=[call(name, name=name, arguments=json.dumps(arguments))])


def write(text, path="draft.txt"):
    return tool("write_file", {"path": path, "content": text})


ATTENTION = {"question": "Is the draft ready?", "reason": "Confirm", "impact": "Next step"}


class WorkspaceTests(unittest.TestCase):
    setUp = runtime_fixture.ServiceRuntimeTests.setUp
    host = runtime_fixture.ServiceRuntimeTests.host
    spec = runtime_fixture.ServiceRuntimeTests.spec
    wait_operation = operations_fixture.OperationTests.wait_operation

    def start(self, host, **options):
        service = host.services.start(self.spec(workspace_mode="isolated", **options))
        self.addCleanup(lambda: (service.close(), service.wait_closed(15)))
        return service

    def test_spec_defaults_preserve_saved_shape_and_fingerprint(self):
        legacy = {
            "workspace": str(self.workspace), "run_defaults": {}, "schedules": [],
            "profile": "manual", "poll_seconds": 0.1, "shutdown_seconds": DEFAULT_SHUTDOWN_SECONDS,
            "queue_limit": 1024, "control_port": 0, "sources": [], "maintenance": {},
            "delivery": {}, "operations": operations_spec({}), "communication": {},
        }
        default = ServiceSpec(**legacy, workspace_mode="shared", max_concurrent_works=1)
        self.assertEqual(default.data(), legacy)
        self.assertEqual(fingerprint(default.data()), fingerprint(legacy))
        isolated = ServiceSpec(**legacy, workspace_mode="isolated")
        self.assertEqual(isolated.data(), {**legacy, "workspace_mode": "isolated"})
        parallel = ServiceSpec(**legacy, workspace_mode="isolated", max_concurrent_works=8)
        self.assertEqual(ServiceSpec(**parallel.data()), parallel)
        for invalid in [0, 9, True, "2", 2.0]:
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "integer in 1..8"):
                ServiceSpec(**legacy, workspace_mode="isolated", max_concurrent_works=invalid)
        with self.assertRaisesRegex(ValueError, "workspace_mode"):
            ServiceSpec(**legacy, workspace_mode="unknown")
        with self.assertRaisesRegex(ValueError, "requires workspace_mode"):
            ServiceSpec(**legacy, max_concurrent_works=2)

    def test_owned_roots_reject_symlinks_and_the_owner_directory(self):
        owner = self.control / ".harness/workspaces"
        root = owner / "work/rev_0/workspace"
        root.mkdir(parents=True)
        self.assertTrue(is_isolated_workspace(self.control, root))
        self.assertTrue(is_owned_workspace(self.control, root))
        self.assertFalse(is_isolated_workspace(self.control, owner))
        repair = self.control / ".harness/delivery/repairs/fix/workspace"
        repair.mkdir(parents=True)
        self.assertTrue(is_owned_workspace(self.control, repair))
        self.assertFalse(is_isolated_workspace(self.control, repair))
        (owner / "link").symlink_to(root.parent, target_is_directory=True)
        (root.parent / "leaf").symlink_to(root, target_is_directory=True)
        for invalid in (owner / "link/workspace", root.parent / "leaf", root / "..", self.workspace):
            with self.subTest(path=invalid):
                self.assertFalse(is_owned_workspace(self.control, invalid))

    def test_manual_copy_skips_runtime_and_links_and_recovers_partial_staging(self):
        (self.workspace / "draft.txt").write_text("shared")
        (self.workspace / "script").write_text("script")
        (self.workspace / "script").chmod(0o755)
        hidden = self.workspace / ".harness"
        hidden.mkdir()
        (hidden / "host-only").write_text("private")
        (self.workspace / "linked-file").symlink_to(self.workspace / "draft.txt")
        (self.workspace / "linked-dir").symlink_to(hidden, target_is_directory=True)
        host, _ = self.host([write("private draft"), reply("Done")])
        service = self.start(host)
        identity = "work_" + request_key("work", service.id, "partial-copy")
        expected = self.control / ".harness/workspaces" / identity / "rev_0/workspace"
        expected.mkdir(parents=True)
        (expected / "stale.txt").write_text("interrupted copy")
        work = service.work.submit("Edit draft.txt", request_id="partial-copy")
        eventually(lambda: work.snapshot().state == "review", 20)
        self.assertEqual(location(service, work), expected)
        self.assertEqual((expected / "draft.txt").read_text(), "private draft")
        self.assertEqual((self.workspace / "draft.txt").read_text(), "shared")
        self.assertEqual((expected / "script").stat().st_mode & 0o777, 0o755)
        for name in (".harness/host-only", "linked-file", "linked-dir", "stale.txt", ".git"):
            self.assertFalse((expected / name).exists(), name)
        stored = service.store.work(work.id)
        self.assertIs(prepare_work_workspace(service.runtime, stored), stored)
        with self.assertRaisesRegex(ValueError, "outside its owner"):
            prepare_work_workspace(service.runtime, {**stored, "run_workspace": str(self.workspace)})

    def test_maintenance_without_delivery_keeps_edits_in_private_copy(self):
        path = self.workspace / "src/value.txt"
        path.parent.mkdir()
        path.write_text("shared")
        proposal = {"disposition": "accept", "category": "bug", "scope": "code", "reason": "Fixture defect", "plan": "Edit src/value.txt", "priority": 10}
        host, _ = self.host([
            tool("service_propose", {"proposal": json.dumps(proposal)}),
            write("isolated", "src/value.txt"), reply("Done"),
        ])
        service = self.start(host, profile="repository_maintenance", maintenance={
            "auto_categories": ["bug"], "report_seconds": 3600,
            "scopes": {"code": {"write_paths": ["src"], "tools": ["write_file"]}},
        })
        work = service.work.submit("Update src/value.txt")
        eventually(lambda: work.snapshot().state == "review", 25)
        root = location(service, work)
        row = service.store.work(work.id)
        self.assertEqual(root, self.control / ".harness/workspaces" / work.id / "rev_0/workspace")
        self.assertEqual((root / "src/value.txt").read_text(), "isolated")
        self.assertEqual(path.read_text(), "shared")
        self.assertEqual(row["authority"]["origin"], "host_policy")
        self.assertIsNone(row["baseline"])
        self.assertIsNone(service.runtime.maintenance.delivery)

    def test_restart_uses_existing_workspace_and_native_run(self):
        host, _ = self.host([write("retained"), tool("request_attention", ATTENTION), reply("Done")])
        # The detached launcher uses Python -I, so the parent test's PYTHONPATH
        # is ignored. Load this worktree (not the venv's installed checkout).
        source = Path(__file__).resolve().parents[2] / "src"
        module = "homebrew_harness.services.launcher"
        bootstrap = (
            "import sys, runpy; "
            f"sys.path.insert(0, {str(source)!r}); "
            f"runpy.run_module({module!r}, run_name='__main__', alter_sys=True)"
        )
        popen = subprocess.Popen

        def from_worktree(argv, *args, **kwargs):
            if argv[1:5] == ["-I", "-B", "-m", module]:
                argv = [*argv[:3], "-c", bootstrap, *argv[5:]]
            return popen(argv, *args, **kwargs)

        def launch(*args, **kwargs):
            with patch("homebrew_harness.services.launcher.subprocess.Popen", side_effect=from_worktree):
                return host.services.start(*args, lifetime="detached", **kwargs)

        service = launch(self.spec(workspace_mode="isolated", run_defaults={
            "episode_model_calls": 5, "total_seconds": 120,
            "request_seconds": 20, "heartbeat_timeout": 30,
        }))

        def stop():
            if live(self.control):
                host.services.get(service.id, control=True).stop()
                eventually(lambda: not live(self.control), 15)

        self.addCleanup(stop)
        ready_service(service)
        work = service.work.submit("Edit draft.txt, then ask")
        request = eventually(lambda: next(iter(service.requests()), None), 25)
        bound = service.store.work(work.id)
        os.kill(service.store.get(service.id)["pid"], signal.SIGKILL)
        eventually(lambda: not live(self.control), 10)
        resumed = ready_service(launch(identity=service.id))
        again = resumed.work.get(work.id)
        recovered = eventually(lambda: next(iter(resumed.requests()), None), 20)
        self.assertEqual(recovered.ref.id, request.ref.id)
        self.assertEqual(again.snapshot().details["run_id"], bound["run_id"])
        self.assertEqual(str(location(resumed, again)), bound["run_workspace"])
        self.assertEqual((location(resumed, again) / "draft.txt").read_text(), "retained")
        host.requests.answer(recovered.ref, text="Yes", decision_id="answer-after-restart")
        eventually(lambda: again.snapshot().state == "review", 20)

    def test_backup_restore_and_retirement_keep_active_isolated_root(self):
        folder = self.base / "backups"
        folder.mkdir(mode=0o700)
        host, _ = self.host([
            write("expired draft"), tool("request_attention", ATTENTION),
            write("active draft"), tool("request_attention", ATTENTION),
        ])
        service = self.start(host, run_defaults={"episode_model_calls": 5, "total_seconds": 90},
                             operations={"mode": "local", "backup_directory": str(folder), "candidate_retention_days": 1})
        expired = service.work.submit("First draft")
        eventually(lambda: service.requests(expired.id), 20)
        expired.cancel()
        eventually(lambda: expired.snapshot().state == "cancelled", 20)
        active = service.work.submit("Keep second draft")
        eventually(lambda: service.requests(active.id), 20)
        self.wait_operation(service, service.quiesce())
        old_root, active_root = location(service, expired), location(service, active)
        for work in (active, expired):
            service.store.update_work(service.runtime.header, work.id, created_at=time.time() - 2 * 86400)
        backup = self.wait_operation(service, service.backup())
        manifest = json.loads((folder / backup["id"] / "manifest.json").read_text())
        for root in (old_root, active_root):
            label = next(name for name, path in manifest["roots"].items() if path == str(root))
            self.assertIn(label + "/database.sqlite3", manifest["files"])
            self.assertIn(label + "/attachments/draft.txt", manifest["files"])
        self.wait_operation(service, service.verify_backup(backup["id"]))
        (active_root / "draft.txt").unlink()
        self.wait_operation(service, service.restore_backup(backup["id"]))
        self.assertEqual((active_root / "draft.txt").read_text(), "active draft")
        preview = self.wait_operation(service, service.retention_preview())
        plan = preview["result"]
        self.assertIn(active.id, plan["pins"]["work_ids"])
        self.assertEqual([w["workspace"] for w in plan["workspaces"]], [str(old_root)])
        self.wait_operation(service, service.retention_apply(preview["id"]))
        self.assertFalse(old_root.parent.exists())
        self.assertTrue(active_root.exists())
        self.assertEqual(expired.snapshot().state, "cancelled")
        self.assertEqual(service.store.work(expired.id)["retired_workspaces"], [str(old_root)])
        self.assertNotIn(old_root, roots(service.runtime.operations).values())
        self.assertIn(active_root, roots(service.runtime.operations).values())
        self.assertEqual(self.wait_operation(service, service.retention_preview())["result"]["workspaces"], [])
        missing = active_root.with_name("temporarily-hidden")
        with service.runtime.operations.observation_lock:
            active_root.rename(missing)
            try:
                with self.assertRaisesRegex(ValueError, "is missing"):
                    roots(service.runtime.operations)
            finally:
                missing.rename(active_root)


class IsolatedDeliveryTests(unittest.TestCase):
    setUp = delivery_fixture.FlowTests.setUp
    run_git = delivery_fixture.FlowTests.run_git
    start = delivery_fixture.FlowTests.start
    pending_target = delivery_fixture.FlowTests.pending_target
    wait_operation = operations_fixture.OperationTests.wait_operation

    def test_audit_and_delivery_do_not_use_isolated_draft_as_primary(self):
        primary = self.workspace / "src/value.txt"
        primary.write_text("unpublished shared edit\n")
        handler = self.peer.server.RequestHandlerClass
        emit = handler.emit
        asked = False

        def ask_after_write(peer, payload, *args, **kwargs):
            nonlocal asked
            choices = payload.get("choices", []) if isinstance(payload, dict) else []
            if choices and choices[0]["message"].get("content") == "Scoped implementation complete." and not asked:
                asked = True
                payload = completion(tool="request_attention", arguments=ATTENTION)
                payload["choices"][0]["message"]["tool_calls"][0]["id"] = "ask"
            return emit(peer, payload, *args, **kwargs)

        with patch.object(handler, "emit", ask_after_write):
            service = self.start(workspace_mode="isolated", operations={"mode": "local", "git_executable": self.git},
                                 run_defaults={"tools": ["read_file", "write_file", "request_attention"]})
            work = service.work.submit("Fix the value regression.")
            request = eventually(lambda: next((r for r in service.requests() if r.kind == "attention"), None), 35)
            row = service.store.work(work.id)
            workspace = location(service, work)
            self.assertEqual(row["state"], "in_progress")
            self.assertEqual(workspace, self.control / ".harness/workspaces" / work.id / "rev_0/workspace")
            self.assertEqual((workspace / "src/value.txt").read_text(), "1\n")
            self.assertEqual(row["baseline"]["head"], self.run_git("rev-parse", "HEAD", cwd=workspace).decode().strip())
            self.assertEqual(self.run_git("status", "--porcelain", "-uno", cwd=workspace), b" M src/value.txt\n")
            audit = self.wait_operation(service, service.audit())
            saved = service.runtime.maintenance.store.get("audits", audit["result"]["audit_id"])
            self.assertEqual((Path(saved["workspace"]) / "src/value.txt").read_text(), "unpublished shared edit\n")
            self.assertEqual(service.store.work(work.id)["state"], "in_progress")
            self.host.requests.answer(request.ref, text="Continue", decision_id="continue-after-audit")
            target = eventually(lambda: self.pending_target(service), 90)
            service.decide(target, "approve", decision_id="merge-isolated")
            eventually(lambda: work.snapshot().state == "delivered", 60)
        delivered = service.store.work(work.id)
        changeset = service.delivery(delivered["changeset_id"])
        self.assertEqual(changeset["state"], "delivered")
        self.assertTrue(changeset["quality"])
        self.assertEqual(self.run_git("--git-dir=" + str(self.remote), "show", "main:src/value.txt"), b"1\n")
        self.assertEqual(len(self.peer.pulls), 1)
        self.assertNotIn("workspace_sync", delivered)
        self.assertEqual(primary.read_text(), "unpublished shared edit\n")
