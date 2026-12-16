import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from homebrew_harness import Harness, HostConfig, ServiceSpec, RemoteService
from tests.services.p2_fixture import Peer, issue
from tests.runtime.test_interaction import eventually


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.control = self.base / "control"
        self.control.mkdir(mode=0o700)
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.peer = Peer()
        self.addCleanup(self.peer.close)
        self.env = self.base / "model.env"
        self.env.write_text(
            "OPENAI_API_KEY=synthetic\nOPENAI_MODEL=fixture\nOPENAI_BASE_URL="
            + self.peer.url
            + "/v1\nSOURCE_ENDPOINT="
            + self.peer.url
            + "\nSOURCE_TOKEN=synthetic\n"
        )
        environment = patch.dict("os.environ", {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.host = Harness(
            workdir=self.control,
            config=HostConfig.from_files(env_file=self.env, shutdown_seconds=5),
        )
        self.addCleanup(self.host.close)

    def start(self, *, sources=False, auto=True, lifetime="attached", queue_limit=1024, **options):
        spec = ServiceSpec(
            str(self.workspace),
            profile="repository_maintenance",
            queue_limit=queue_limit,
            sources=(
                {
                    "name": "project",
                    "provider": "github",
                    "instance": "primary",
                    "project": "example/project",
                    "api_url_env": "SOURCE_ENDPOINT",
                    "token_env": "SOURCE_TOKEN",
                    "poll_seconds": 0.1,
                    "max_pages": 2,
                },
            )
            if sources
            else (),
            run_defaults={
                "total_seconds": 30,
                "request_seconds": 5,
                "episode_model_calls": 3,
                "shutdown_seconds": 2,
            },
            maintenance={
                "scopes": {
                    "code": {
                        "write_paths": ["src"],
                        "tools": ["read_file", "write_file"],
                        "allow_tests": [],
                    }
                },
                "auto_categories": ["bug"] if auto else [],
                "job_seconds": 15,
                "report_seconds": 3600,
                **options,
            },
        )
        service = self.host.services.start(spec, lifetime=lifetime)
        if lifetime == "detached":
            from tests.support.services import ready_service
            ready_service(service)

        def stop():
            from homebrew_harness.services.launcher import live

            if live(self.control):
                service.stop()
            eventually(lambda: not live(self.control), 15)
            self.assertTrue(service.wait_closed(15))

        self.addCleanup(stop)
        return service

    def test_source_poller_retries_status_read_and_reports_unexpected_exit(self):
        import sqlite3
        import threading

        service = self.start(sources=True)
        runtime = service.runtime
        get = runtime.store.get
        fault = threading.Event()

        def read(identity):
            if threading.current_thread().name == "service-inbox" and not fault.is_set():
                fault.set()
                raise sqlite3.OperationalError("Transient read failure")
            return get(identity)

        with patch.object(runtime.store, "get", side_effect=read):
            self.assertTrue(fault.wait(5))
            self.peer.issues = [issue()]
            eventually(lambda: service.work.list()["items"], 8)
        eventually(lambda: get(service.id)["runtime_failures"]["inbox:loop"].get("resolved_at"), 5)
        self.assertFalse(runtime.maintenance.poll_finished.is_set())
        with patch.object(runtime.maintenance.poll_finished, "is_set", return_value=True):
            health = service.health()
            self.assertFalse(health["ready"])
            self.assertIn("source_poller_stopped", [item["code"] for item in health["issues"]])

    def test_cancel_invalidates_pending_and_legacy_work_authority(self):
        from homebrew_harness.contracts import SDKError

        service = self.start(auto=False)
        work = service.work.submit("Await operator authority.")
        request = eventually(lambda: next(iter(work.requests()), None), 10)
        ms = service.runtime.maintenance.store
        original = ms.get("decisions", request.ref.id)
        work.cancel()
        self.assertEqual(ms.get("decisions", request.ref.id)["state"], "superseded")
        with self.assertRaises(SDKError):
            service.decide(request, "approve")
        with ms.db.write() as conn:
            ms.put(conn, "decisions", original)
        self.assertFalse(work.requests())
        with self.assertRaises(SDKError):
            service.decide(request, "approve")
        with ms.db.write() as conn, self.assertRaisesRegex(ValueError, "no longer accepts"):
            ms.grant(conn, service.store.work(work.id), original["candidate"], "host_policy")
        self.assertEqual(work.snapshot().state, "cancelled")
        self.assertIsNone(service.store.work(work.id)["run_id"])

    def test_manual_work_is_triaged_and_host_scope_is_compiled(self):
        service = self.start()
        work = service.work.submit("Fix the documented local defect.", request_id="one")
        eventually(lambda: work.snapshot().state == "review", 20)
        value = service.store.work(work.id)
        self.assertEqual(value["authority"]["origin"], "host_policy")
        self.assertEqual(value["run_spec"]["write_paths"], ["src"])
        scope = service.runtime.maintenance.store.policy["scopes"]["code"]
        self.assertEqual(scope["tools"], ["read_file", "write_file", "request_attention"])
        self.assertIn("request_attention", value["run_spec"]["tools"])
        self.assertTrue(
            any(
                tool["function"]["name"] == "request_attention"
                for request in self.peer.model_requests
                for tool in request.get("tools", [])
            )
        )
        self.assertIn("Fix the documented local defect.", value["run_spec"]["prompt"])
        self.assertIn(
            "Maintain the project within its existing contract.",
            value["run_spec"]["prompt"],
        )
        self.assertIn("Do not publish external changes.", value["run_spec"]["prompt"])
        self.assertNotIn('Service development-to-delivery handoff:',value['run_spec']['prompt'])
        development = next(r for r in self.peer.model_requests if any(
            t["function"]["name"] == "submit_work_progress" for t in r.get("tools", [])
        ))
        reminder = next(m["content"] for m in development["messages"]
                        if m.get("name") == "service_remaining_calls")
        self.assertIn("3 model calls", reminder)
        self.assertNotIn("service_propose", reminder)
        self.assertTrue(
            any(
                "service_propose" in [t["function"]["name"] for t in r.get("tools", [])]
                for r in self.peer.model_requests
            )
        )

    def test_scope_can_disable_inherited_attention_without_changing_run_schema(self):
        service = self.start(scopes={"code": {"write_paths": ["src"], "allow_attention": False}})
        scope = service.runtime.maintenance.store.policy["scopes"]["code"]
        self.assertNotIn("request_attention", scope["tools"])
        work = service.work.submit("Fix the documented local defect.")
        eventually(lambda: work.snapshot().state == "review", 20)
        self.assertNotIn("allow_attention", service.store.work(work.id)["run_spec"])

    def test_recompiled_scope_keeps_existing_authority_fingerprint(self):
        from homebrew_harness.services.maintenance_store import MaintenanceStore
        from homebrew_harness.services.protocol import fingerprint

        service = self.start()
        runtime = service.runtime
        policy = runtime.spec.maintenance
        header = copy.deepcopy(runtime.header)
        saved_policy = header["spec"]["maintenance"]
        saved_policy["scopes"]["code"]["tools"].remove("request_attention")
        work = {"requirements_revision": 0, "authority": {
            "policy": fingerprint(saved_policy), "scope": "code",
            "requirements_revision": 0, "revoked": False, "expires_at": None,
        }}
        reopened = MaintenanceStore(runtime.store, header, policy)
        self.assertTrue(reopened.valid_authority(work))
        self.assertIn("request_attention", reopened.scopes["code"]["tools"])
        self.assertEqual(fingerprint(reopened.policy), work["authority"]["policy"])

        different = {**policy, "objectives": "A different contract."}
        self.assertFalse(MaintenanceStore(runtime.store, header, different).valid_authority(work))

    def test_empty_source_sweeps_do_not_call_the_model(self):
        service = self.start(sources=True)
        eventually(lambda: len(self.peer.source_requests) >= 4, 5)
        self.assertEqual(self.peer.model_requests, [])
        self.assertEqual(service.work.list()["items"], [])

    def test_full_queue_backs_off_source_requests_and_replays_the_page(self):
        from homebrew_harness.runtime.limits import limits_scope
        from homebrew_harness.services.maintenance import Maintenance

        with patch.object(Maintenance, "poll_sources"):
            service = self.start(sources=True, queue_limit=1)
            service.pause("all")
        maintenance = service.runtime.maintenance
        self.peer.issues = [issue(1), issue(2)]
        with (
            limits_scope({"retry_delay_cap_seconds": 3}),
            patch("homebrew_harness.services.maintenance.time") as clock,
            patch("homebrew_harness.services.maintenance_store.time", clock),
        ):
            now = 1000
            for attempt, delay in enumerate((1, 2, 3, 3), 1):
                clock.time.return_value = now
                maintenance.poll_sources()
                saved = maintenance.store.get("sources", service.id + ":project")
                self.assertEqual(saved["state"], "waiting_for_capacity")
                self.assertEqual(saved["cursor"], {})
                self.assertEqual((saved["attempts"], saved["next_poll"]), (attempt, now + delay))
                now += delay
                clock.time.return_value = now - 0.1
                maintenance.poll_sources()
                self.assertEqual(len(self.peer.source_requests), attempt)

            first, = service.work.list()["items"]
            service.work.get(first["id"]).cancel()
            clock.time.return_value = now
            maintenance.poll_sources()
        saved = maintenance.store.get("sources", service.id + ":project")
        self.assertEqual(saved["attempts"], 0)
        self.assertTrue(saved["cursor"])
        self.assertEqual([w["subject"]["number"] for w in service.work.list()["items"]], [1, 2])

    def test_repository_event_replay_keeps_one_work_and_run(self):
        self.peer.issues = [issue()]
        service = self.start(sources=True)
        eventually(lambda: service.work.list()["items"], 5)
        identity = service.work.list()["items"][0]["id"]
        eventually(lambda: service.work.get(identity).snapshot().state == "review", 20)
        self.assertEqual(len(service.work.list()["items"]), 1)
        self.assertEqual(len(service.records("events")["items"]), 1)

    def test_conversation_and_reports_use_the_remote_control_api(self):
        self.start()
        with RemoteService.from_root(self.control, control=True) as remote:
            accepted = remote.converse("What should we do next?", request_id="message")
            result = eventually(
                lambda: remote.conversation(accepted["id"]).get("result"), 15
            )
            self.assertIn("no permission granted", result["text"])
            self.assertEqual(remote.work.list()["items"], [])

    def test_service_request_approval_uses_host_sdk_and_replays_once(self):
        self.peer.triage["disposition"] = "decide"
        service = self.start(auto=False)
        work = service.work.submit("Consider a substantial new feature.")
        request = eventually(lambda: service.requests() and service.requests()[0], 15)
        self.assertEqual(request.ref.target.kind, "service")
        self.assertEqual(request.kind, "work_authority")
        self.assertIsNone(service.store.work(work.id)["run_id"])
        first = self.host.requests.approve(request.ref, decision_id="one")
        self.assertEqual(
            first, self.host.requests.approve(request.ref, decision_id="one")
        )
        eventually(lambda: work.snapshot().state == "review", 20)
        self.assertEqual(service.store.work(work.id)["grant_round"], 1)

    def test_new_source_version_invalidates_old_decision_and_preserves_input(self):
        self.peer.triage["disposition"] = "decide"
        self.peer.issues = [issue()]
        service = self.start(sources=True, auto=False)
        request = eventually(lambda: service.requests() and service.requests()[0], 15)
        self.peer.issues = [
            issue(
                body="Also preserve strict compatibility.",
                updated="2026-01-02T00:00:00Z",
            )
        ]
        work = service.work.get(request.arguments["work_id"])
        eventually(lambda: work.snapshot().input_revision == 1, 10)
        with self.assertRaises(Exception):
            service.decide(request, "approve", decision_id="stale")
        current = eventually(
            lambda: next(
                (r for r in service.requests() if r.ref.id != request.ref.id), None
            ),
            15,
        )
        service.decide(current, "approve", decision_id="current")
        eventually(lambda: work.snapshot().state == "review", 20)
        spec = service.store.work(work.id)["run_spec"]
        self.assertIn("Also preserve strict compatibility.", spec["prompt"])
        self.assertIn("Fix the documented local defect.", spec["prompt"])

    def test_report_has_recorded_facts_and_ack_is_a_host_operation(self):
        service = self.start()
        work = service.work.submit("Fix a local defect.")
        eventually(lambda: work.snapshot().state == "review", 20)
        receipt = service.report(request_id="report")
        report = eventually(
            lambda: (
                service.report(receipt["id"])
                if service.report(receipt["id"])["state"] == "ready"
                else None
            ),
            15,
        )
        self.assertTrue(report["facts"])
        self.assertEqual(report["text"], "Verified service update.")
        self.assertTrue(
            service.acknowledge_report(report["id"], request_id="read")["accepted"]
        )
        self.assertFalse(service.report(request_id="unchanged")["accepted"])

    def test_source_failure_keeps_cursor_and_exposes_retry_state(self):
        self.peer.source_failure = 429
        service = self.start(sources=True)
        state = eventually(lambda: service.records("sources")["items"], 5)[0]
        self.assertEqual(state["state"], "retrying")
        record = service.runtime.maintenance.store.get("sources", state["id"])
        self.assertEqual(record.get("cursor"), {})
        self.assertEqual(self.peer.model_requests, [])

    def test_scope_rejects_paths_and_tools_outside_run_contract(self):
        with self.assertRaises(ValueError):
            ServiceSpec(
                str(self.workspace),
                profile="repository_maintenance",
                run_defaults={"write_paths": ["src"], "tools": ["read_file"]},
                maintenance={
                    "scopes": {
                        "escape": {"write_paths": ["."], "tools": ["write_file"]}
                    }
                },
            )

    def test_client_chat_exit_does_not_create_development_work(self):
        import io
        from contextlib import redirect_stdout
        from homebrew_harness.services.cli import attach

        service = self.start()
        with RemoteService.from_root(self.control, control=True) as remote:
            lines = iter(["What should we build next?", "exit"])
            with redirect_stdout(io.StringIO()):
                attach(remote, input_fn=lambda _prompt: next(lines))
        self.assertEqual(service.work.list()["items"], [])
        self.assertEqual(len(service.records("messages")["items"]), 1)

    def test_model_tools_cannot_read_private_files_or_grant_work(self):
        service = self.start()
        actor = service.runtime.maintenance.agent
        private = self.workspace / ".harness"
        private.mkdir(exist_ok=True)
        (private / "secret").write_text("private state")
        with self.assertRaises(ValueError):
            actor.read_code(".harness/secret")
        with self.assertRaises(ValueError):
            actor.read_code("../model.env")
        self.assertNotIn("approve", actor.handlers())
        self.assertNotIn("bash", actor.handlers())
