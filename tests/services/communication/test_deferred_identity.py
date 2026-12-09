import unittest
from unittest.mock import patch
from homebrew_harness.platforms.contracts import ObjectRef
from tests.services.communication import test_flow as fixture


class DeferredIdentity(unittest.TestCase):
    setUp=fixture.CommunicationFlow.setUp
    start=fixture.CommunicationFlow.start

    def test_same_account_token_rotation_survives_park_resume_and_restart(self):
        from tests.services.test_operations import OperationTests

        credentials = self.root / "publisher.env"
        def rotate(token):
            credentials.write_text(f"PROJECT_API={self.peer.url}\nWRITE_TOKEN={token}\n")
            credentials.chmod(0o600)

        rotate("fixture-token-one")
        service = self.start(mode="remote", credentials_file=str(credentials))
        scope = ("github", "primary", "example/project")
        maintenance = service.runtime.maintenance
        self.assertEqual(maintenance.communication.ensure_actor(scope), 7)
        expected = maintenance.identity()
        # Simulate a pre-upgrade service whose last accepted binding used the
        # original token. Migrate while the original credential is available.
        with service.store.db.write() as conn:
            meta = service.store.guard(conn, service.runtime.header)
            meta["binding"]["maintenance"]["communication"] = maintenance.communication.identity(legacy=True)
            service.store.db._put(conn, "service_meta", service.id, meta)
        OperationTests.wait_operation(self, service, service.quiesce())
        OperationTests.wait_operation(self, service, service.resume_operations())
        self.assertEqual(service.store.get(service.id)["binding"]["maintenance"], expected)
        OperationTests.wait_operation(self, service, service.quiesce())
        rotate("fixture-token-two")
        OperationTests.wait_operation(self, service, service.resume_operations())
        self.assertEqual(service.runtime.maintenance.communication.ensure_actor(scope), 7)
        service.stop()
        self.assertTrue(service.wait_closed(10))
        rotate("fixture-token-three")
        restarted = self.host.services.start(identity=service.id)
        self.addCleanup(lambda: (restarted.close(), restarted.wait_closed(10)))
        communication = restarted.runtime.maintenance.communication
        self.assertEqual(restarted.runtime.maintenance.identity(), expected)
        with patch.object(communication.projects[scope][0], "identity", return_value=99):
            with self.assertRaisesRegex(ValueError, "publisher changed"):
                communication.ensure_actor(scope)
        self.assertEqual(communication.ensure_actor(scope), 7)

    def test_large_parent_and_comment_do_not_block_discussion_observation(self):
        service = self.start()
        service.pause("all")
        text = "正文\n" * 30000
        self.peer.issue(body=text)
        self.peer.answer(text)
        subject = ObjectRef("github", "primary", "example/project", "issue", "1", 1).data()
        adapter = service.runtime.maintenance.communication.adapter(subject)
        observation = adapter.observe(subject)
        self.assertTrue(observation["complete"])
        self.assertEqual(len(observation["events"]), 2)
        for event in observation["events"]:
            self.assertIn(f"truncated from {len(text)} characters", event["content"]["body"])
        self.assertEqual(adapter.observe(subject), observation)

    def test_control_service_can_start_offline_but_remote_use_still_requires_identity(self):
        with patch('homebrew_harness.platforms.github.communication.GithubCommunication.identity',side_effect=OSError('Unavailable platform')) as identify:
            service=self.start();service.pause('all')
            identify.assert_not_called()
            self.assertEqual(service.snapshot().state,'paused')
            runtime=service.runtime.maintenance.communication
            before=runtime.identity()
            subject=ObjectRef('github','primary','example/project','issue','1',1).data()
            with self.assertRaises(OSError):runtime.adapter(subject)
            self.assertEqual(runtime.identity(),before)
            self.assertEqual(self.peer.writes,[])
