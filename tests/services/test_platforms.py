"""Platform contract isolation and concrete GitHub translation."""

import time
import unittest
from tests.services import test_maintenance as fixture
from tests.services.p2_fixture import issue
from homebrew_harness.platforms.contracts import ObjectRef, SourceEvent, SourcePage
from homebrew_harness.platforms.registry import RepositorySource, catalog
from homebrew_harness.execution.model_gateway import Deadline


class PlatformTests(unittest.TestCase):
    setUp = fixture.MaintenanceTests.setUp
    start = fixture.MaintenanceTests.start

    def source(self, **kw):
        declaration = {
            "name": "project",
            "provider": "github",
            "instance": "primary",
            "project": "example/project",
            "api_url_env": "E",
            "token_env": "T",
            "poll_seconds": 10,
            **kw,
        }
        source = RepositorySource(declaration, {"E": self.peer.url, "T": "synthetic"})
        self.addCleanup(source.close)
        return source

    def test_reference_identity_includes_platform_instance_project_and_kind(self):
        base = ObjectRef("github", "primary", "example/project", "issue", "1", 1)
        others = [
            ObjectRef("fixture", "primary", "example/project", "issue", "1", 1),
            ObjectRef("github", "other", "example/project", "issue", "1", 1),
            ObjectRef("github", "primary", "other/project", "issue", "1", 1),
            ObjectRef("github", "primary", "example/project", "change_request", "1", 1),
        ]
        self.assertEqual(len({r.key() for r in [base, *others]}), 5)
        self.assertEqual(
            base.key(),
            ObjectRef("github", "primary", "example/project", "issue", "1", 2).key(),
        )

    def test_unsupported_provider_fails_before_network_calls(self):
        with self.assertRaises(ValueError):
            self.source(provider="gitlab")
        self.assertEqual(self.peer.source_requests, [])
        self.assertEqual(
            catalog(),
            [
                {
                    "provider": "github",
                    "capabilities": [
                        "change_request_feedback",
                        "communication",
                        "delivery",
                        "repository_events",
                    ],
                }
            ],
        )

    def test_explicit_polling_configuration_has_no_arbitrary_upper_ceiling(self):
        source = self.source(poll_seconds=40_000_000, max_pages=200)
        self.assertEqual(source.spec['poll_seconds'], 40_000_000)
        self.assertEqual(source.spec['max_pages'], 200)
        self.assertEqual(self.peer.source_requests, [])

    def test_cursor_cannot_cross_instances_or_projects(self):
        source = self.source()
        page = source.poll({}, Deadline.after(5))
        for other in (
            self.source(instance="other"),
            self.source(project="other/project"),
        ):
            before = len(self.peer.source_requests)
            with self.assertRaises(ValueError):
                other.poll(page.cursor, Deadline.after(5))
            self.assertEqual(len(self.peer.source_requests), before)

    def test_legacy_cursor_and_new_operational_budget_preserve_the_same_source_position(self):
        source=self.source()
        page=source.poll({},Deadline.after(5))
        legacy={**page.cursor,'binding':source.legacy_identity}
        self.assertEqual(source.poll(legacy,Deadline.after(5)).cursor['binding'],source.identity)
        changed=self.source(poll_seconds=120,max_pages=20,request_seconds=60)
        self.assertEqual(source.identity,changed.identity)
        changed.poll(page.cursor,Deadline.after(5))

    def test_issue_and_change_request_with_same_number_have_distinct_work(self):
        service = self.start()
        service.pause("all")
        store = service.runtime.maintenance.store
        refs = [
            ObjectRef("fixture", "internal", "group/subgroup/project", kind, "1", 1)
            for kind in ("issue", "change_request")
        ]
        for n, ref in enumerate(refs):
            event = SourceEvent(
                ref,
                ref,
                "version-1",
                {
                    "title": "Requirement",
                    "body": "Investigate",
                    "state": "open",
                    "actor_id": 7,
                },
            )
            page = SourcePage((event,), {}, time.time() + 10, "ready")
            store.source_page("source-" + str(n), page, ref.scope())
        works = service.work.list()["items"]
        self.assertEqual(len(works), 2)
        self.assertEqual(
            {w["subject"]["kind"] for w in works}, {"issue", "change_request"}
        )

    def test_large_issue_and_following_issue_fit_one_replayable_page(self):
        import json
        from homebrew_harness.runtime.limits import current_limits

        body = '行\n"\t' * 25000
        self.peer.issues = [{**issue(1, body), "title": "题" * 70000}, issue(2)]
        source = self.source()
        page = source.poll({}, Deadline.after(5))
        self.assertEqual(len(page.events), 2)
        first = page.events[0].content
        for field, size in (("title", 70000), ("body", len(body))):
            self.assertIn(f"truncated from {size} characters", first[field])
        self.assertLessEqual(len(json.dumps(first, ensure_ascii=False)), current_limits().source_record_chars)
        self.assertEqual(source.poll({}, Deadline.after(5)).events, page.events)
        self.peer.issues[0]["body"] = body[:-1] + "!"
        edited = source.poll({}, Deadline.after(5)).events[0]
        self.assertEqual(edited.content["body"], first["body"])
        self.assertNotEqual(edited.data()["key"], page.events[0].data()["key"])
        self.assertEqual(page.events[1].content["body"], issue(2)["body"])
        service = self.start()
        service.pause("all")
        ms = service.runtime.maintenance.store
        ms.source_page("project", page, source.scope)
        self.assertEqual(len(service.work.list()["items"]), 2)
        self.assertEqual(ms.get("sources", service.id + ":project")["cursor"], page.cursor)

    def test_page_larger_than_queue_commits_prefix_then_replays_without_duplicates(self):
        service = self.start(queue_limit=2)
        service.pause("all")
        ms = service.runtime.maintenance.store
        self.peer.issues = [issue(n) for n in (1, 2, 3)]
        source = self.source()
        page = source.poll({}, Deadline.after(5))
        for _ in range(2):
            ms.source_page("project", page, source.scope)
            self.assertEqual(ms.get("sources", service.id + ":project")["cursor"], {})
            prefix = service.work.list()["items"]
            self.assertEqual([w["subject"]["number"] for w in prefix], [1, 2])
        service.work.get(prefix[0]["id"]).cancel()
        ms.source_page("project", page, source.scope)
        self.assertEqual(ms.get("sources", service.id + ":project")["cursor"], page.cursor)
        self.assertEqual(len(service.work.list()["items"]), 3)
        self.assertEqual(len(ms.page("events")["items"]), 3)
        self.assertEqual(len([j for j in ms.page("jobs")["items"] if j["kind"] == "triage"]), 3)

    def test_duplicate_feed_does_not_retriage_the_same_object_version(self):
        service = self.start()
        service.pause("all")
        store = service.runtime.maintenance.store
        ref = ObjectRef("fixture", "internal", "group/project", "issue", "42", 1)
        event = SourceEvent(
            ref, ref, "version-1", {"title": "Requirement", "body": "Investigate"}
        )
        page = SourcePage((event,), {}, time.time() + 10, "ready")
        store.source_page("first", page, ref.scope())
        store.source_page("second", page, ref.scope())
        works = service.work.list()["items"]
        events = service.records("events")["items"]
        self.assertEqual(len(works), 1)
        self.assertEqual(works[0]["requirements_revision"], 0)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["sources"], ["first", "second"])

    def test_foreign_page_is_rejected_before_persistence(self):
        service = self.start()
        service.pause("all")
        store = service.runtime.maintenance.store
        ref = ObjectRef("fixture", "internal", "group/project", "issue", "42", 1)
        page = SourcePage(
            (SourceEvent(ref, ref, "v1", {"body": "Request"}),),
            {},
            time.time(),
            "ready",
        )
        with self.assertRaises(ValueError):
            store.source_page("project", page, ("github", "primary", "example/project"))
        self.assertEqual(service.work.list()["items"], [])

    def test_github_pr_comments_keep_the_change_request_subject_on_resume(self):
        row = issue(1)
        row["pull_request"] = {}
        self.peer.issues = [row]
        self.peer.comments = [
            {
                "id": 91,
                "issue_url": self.peer.url + "/repos/example/project/issues/1",
                "body": "Review note",
                "updated_at": "2026-01-02T00:00:00Z",
                "user": {"id": 11},
            }
        ]
        first = self.source()
        page = first.poll({}, Deadline.after(5))
        self.assertEqual(page.events[0].subject.kind, "change_request")
        restored = self.source()
        comments = restored.poll(page.cursor, Deadline.after(5))
        self.assertEqual(comments.events[0].subject, page.events[0].subject)
        self.assertEqual(comments.events[0].object.kind, "comment")
        self.assertTrue(any("/issues/1" in path for path in self.peer.source_requests))

    def test_private_ca_is_explicit_and_tls_verification_remains_enabled(self):
        import subprocess
        import shutil
        import ssl

        if not shutil.which("openssl"):
            self.skipTest("TLS fixture requires openssl")
        directory = self.base / "tls"
        directory.mkdir()
        cert = directory / "server.pem"
        key = directory / "server.key"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(key),
                "-out",
                str(cert),
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=DNS:localhost,IP:127.0.0.1",
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.peer.server.socket = context.wrap_socket(
            self.peer.server.socket, server_side=True
        )
        endpoint = self.peer.url.replace("http:", "https:")
        declaration = {
            "name": "project",
            "provider": "github",
            "instance": "private",
            "project": "example/project",
            "api_url_env": "E",
            "token_env": "T",
            "ca_file_env": "CA",
        }
        source = RepositorySource(
            declaration,
            {"E": endpoint, "T": "synthetic", "CA": str(cert)},
            roots=(self.control, self.workspace),
        )
        self.addCleanup(source.close)
        self.assertEqual(source.poll({}, Deadline.after(5)).events, ())
        untrusted = RepositorySource(
            {k: v for k, v in declaration.items() if k != "ca_file_env"},
            {"E": endpoint, "T": "synthetic"},
        )
        self.addCleanup(untrusted.close)
        with self.assertRaises(Exception):
            untrusted.poll({}, Deadline.after(5))
        local = self.workspace / "ca.pem"
        local.write_bytes(cert.read_bytes())
        with self.assertRaises(ValueError):
            RepositorySource(
                declaration,
                {"E": endpoint, "T": "synthetic", "CA": str(local)},
                roots=(self.workspace,),
            )

    def test_registered_adapter_can_use_a_different_project_identifier(self):
        from unittest.mock import patch
        from homebrew_harness.platforms.registry import PROVIDERS

        class FixtureAdapter:
            def __init__(self, spec, transport):
                self.spec, self.transport = spec, transport

            def poll(self, position, deadline):
                ref = ObjectRef(
                    "fixture",
                    self.spec["instance"],
                    self.spec["project"],
                    "change_request",
                    "opaque-id",
                    1,
                )
                return SourcePage(
                    (SourceEvent(ref, ref, "v1", {"body": "Normalized requirement"}),),
                    {"bookmark": "opaque"},
                    time.time() + 10,
                    "ready",
                )

            def close(self):
                self.transport.close()

        with patch.dict(
            PROVIDERS,
            {
                "fixture": {
                    "project": lambda value: str(value),
                    "repository_events": FixtureAdapter,
                }
            },
        ):
            source = self.source(provider="fixture", project=42)
            page = source.poll({}, Deadline.after(5))
            self.assertEqual(page.events[0].subject.project, "42")
            self.assertEqual(page.cursor["position"], {"bookmark": "opaque"})
            self.assertEqual(self.peer.source_requests, [])

    def test_repository_source_optional_credentials_file_is_isolated_and_bounded(self):
        from homebrew_harness.platforms.registry import validate_declaration

        creds = self.base / "source.env"
        creds.write_text("E=" + self.peer.url + "\nT=dedicated-read-token\n")
        creds.chmod(0o600)
        declaration = {
            "name": "project",
            "provider": "github",
            "instance": "primary",
            "project": "example/project",
            "credentials_file": str(creds),
            "api_url_env": "E",
            "token_env": "T",
            "poll_seconds": 10,
        }
        source = RepositorySource(
            declaration, {}, roots=(self.control, self.workspace)
        )
        self.addCleanup(source.close)
        self.assertEqual(source.poll({}, Deadline.after(5)).events, ())

        # Strict isolation: does not fall back to host environment when a key is absent.
        incomplete = self.base / "incomplete.env"
        incomplete.write_text("E=" + self.peer.url + "\n")
        incomplete.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "missing"):
            RepositorySource(
                {**declaration, "credentials_file": str(incomplete)},
                {"E": self.peer.url, "T": "host-fallback-token"},
                roots=(self.control, self.workspace),
            )

        # Rejects relative path, non-owner-only permissions, workspace path, symlink & parent symlink.
        with self.assertRaisesRegex(ValueError, "absolute"):
            RepositorySource({**declaration, "credentials_file": "relative.env"}, {})
        creds.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "owner-only"):
            RepositorySource(declaration, {}, roots=(self.control, self.workspace))
        creds.chmod(0o600)
        inside = self.workspace / "source.env"
        inside.write_bytes(creds.read_bytes())
        inside.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "external"):
            RepositorySource(
                {**declaration, "credentials_file": str(inside)},
                {},
                roots=(self.control, self.workspace),
            )
        link = self.base / "source-link.env"
        link.symlink_to(creds)
        with self.assertRaisesRegex(ValueError, "symlink"):
            RepositorySource(
                {**declaration, "credentials_file": str(link)},
                {},
                roots=(self.control, self.workspace),
            )
        parent_real = self.base / "cred-dir"
        parent_real.mkdir(mode=0o700)
        nested = parent_real / "source.env"
        nested.write_bytes(creds.read_bytes())
        nested.chmod(0o600)
        parent_link = self.base / "cred-link-dir"
        parent_link.symlink_to(parent_real)
        with self.assertRaisesRegex(ValueError, "symlink"):
            RepositorySource(
                {**declaration, "credentials_file": str(parent_link / "source.env")},
                {},
                roots=(self.control, self.workspace),
            )

        # Omitting credentials_file or passing None keeps the exact legacy spec & identity.
        plain = self.source()
        explicit_none = self.source(credentials_file=None)
        self.assertNotIn("credentials_file", explicit_none.spec)
        self.assertEqual(plain.identity, explicit_none.identity)

        # Communication projects use top-level communication.credentials_file, not per-project credentials_file.
        with self.assertRaisesRegex(ValueError, "Unknown platform declaration fields"):
            validate_declaration(declaration, "communication", named=True)

    def test_private_ca_bundle_allows_non_ascii_comments_outside_pem_blocks(self):
        import hashlib
        import shutil
        import ssl
        import subprocess
        from homebrew_harness.platforms.github.delivery import GithubDelivery
        from homebrew_harness.platforms.registry import load_ca_bundle

        if not shutil.which("openssl"):
            self.skipTest("TLS fixture requires openssl")
        directory = self.base / "tls-comments"
        directory.mkdir()
        cert = directory / "server.pem"
        key = directory / "server.key"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(key),
                "-out",
                str(cert),
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "basicConstraints=critical,CA:TRUE",
                "-addext",
                "subjectAltName=DNS:localhost,IP:127.0.0.1",
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        raw = "# 公司内网私有根证书\n".encode("utf-8") + cert.read_bytes()
        commented = directory / "commented.pem"
        commented.write_bytes(raw)
        ctx, digest_hex = load_ca_bundle(commented, roots=(self.control, self.workspace))
        self.assertEqual(digest_hex, hashlib.sha256(raw).hexdigest())
        self.assertIsNotNone(ctx)

        adapter = GithubDelivery(
            {
                "project": "example/project",
                "request_seconds": 5,
                "ca_file_env": "CA",
            },
            {
                "api_url": "https://platform.invalid",
                "api_token": "synthetic",
                "ca_file": str(commented),
            },
            roots=(self.control, self.workspace),
        )
        self.addCleanup(adapter.close)
        self.assertEqual(adapter.transport.certificate_hash, digest_hex)

        invalid = directory / "only-comments.pem"
        invalid.write_text("# 没有证书块\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Invalid platform CA certificate"):
            load_ca_bundle(invalid, roots=(self.control, self.workspace))

        # Dual-CA bundle where the second certificate has trailing tabs on Base64 lines
        # must load both CAs rather than silently dropping the second one.
        cert2 = directory / "server-two.pem"
        key2 = directory / "server-two.key"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(key2),
                "-out",
                str(cert2),
                "-days",
                "1",
                "-subj",
                "/CN=second.localhost",
                "-addext",
                "basicConstraints=critical,CA:TRUE",
                "-addext",
                "subjectAltName=DNS:localhost,IP:127.0.0.1",
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        tabbed_second = b"\n".join(
            (line + b"\t") if line and not line.startswith(b"-----") else line
            for line in cert2.read_bytes().splitlines()
        ) + b"\n"
        dual_raw = (
            "# 第一张根证书\n".encode("utf-8")
            + cert.read_bytes()
            + "\n# 第二张根证书（含行尾制表符）\n".encode("utf-8")
            + tabbed_second
        )
        dual = directory / "dual-ca.pem"
        dual.write_bytes(dual_raw)
        dual_ctx, dual_digest = load_ca_bundle(dual, roots=(self.control, self.workspace))
        self.assertEqual(dual_digest, hashlib.sha256(dual_raw).hexdigest())
        subjects = {
            dict(item[0]).get("commonName")
            for c in dual_ctx.get_ca_certs()
            for item in [c.get("subject", ())]
        }
        self.assertEqual(subjects, {"localhost", "second.localhost"})

        # Mixed bundle containing a standard CERTIFICATE and an OpenSSL TRUSTED CERTIFICATE
        # must load the trusted certificate and complete a real TLS handshake against it.
        trusted_cert2 = directory / "trusted-two.pem"
        subprocess.run(
            [
                "openssl",
                "x509",
                "-in",
                str(cert2),
                "-trustout",
                "-addtrust",
                "serverAuth",
                "-out",
                str(trusted_cert2),
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        self.assertIn(b"-----BEGIN TRUSTED CERTIFICATE-----", trusted_cert2.read_bytes())
        mixed_raw = cert.read_bytes() + b"\n" + trusted_cert2.read_bytes()
        mixed = directory / "mixed-trusted.pem"
        mixed.write_bytes(mixed_raw)
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.load_cert_chain(cert2, key2)
        self.peer.server.socket = server_ctx.wrap_socket(
            self.peer.server.socket, server_side=True
        )
        endpoint = self.peer.url.replace("http:", "https:")
        delivery = GithubDelivery(
            {
                "project": "example/project",
                "request_seconds": 5,
                "ca_file_env": "CA",
            },
            {
                "api_url": endpoint,
                "api_token": "synthetic",
                "ca_file": str(mixed),
            },
            roots=(self.control, self.workspace),
        )
        self.addCleanup(delivery.close)
        self.assertEqual(
            delivery.transport.certificate_hash, hashlib.sha256(mixed_raw).hexdigest()
        )
        # Complete an actual TLS handshake against the server backed by cert2 (loaded via TRUSTED CERTIFICATE).
        self.assertEqual(delivery.request("GET", "repos/example/project/issues"), [])

        # Truncated second certificate block fails fast instead of silently keeping only the first.
        truncated = directory / "truncated-dual.pem"
        truncated.write_bytes(cert.read_bytes() + b"\n-----BEGIN CERTIFICATE-----\nAAAA\n")
        with self.assertRaisesRegex(ValueError, "Invalid platform CA certificate"):
            load_ca_bundle(truncated, roots=(self.control, self.workspace))

        # Even when TMPDIR points inside the mutable workspace, load_ca_bundle must not
        # stage the temporary CA bundle inside the workspace, and fails closed if no
        # isolated temporary directory is available.
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from homebrew_harness.platforms.registry import _external_tempdir

        ws_tmp = self.workspace / "tmp"
        ws_tmp.mkdir()
        seen_cafiles = []
        real_create = ssl.create_default_context

        def spy_context(*args, **kwargs):
            if kwargs.get("cafile"):
                seen_cafiles.append(Path(kwargs["cafile"]).resolve())
            return real_create(*args, **kwargs)

        with (
            patch.dict(os.environ, {"TMPDIR": str(ws_tmp)}),
            patch.object(tempfile, "tempdir", None),
            patch("ssl.create_default_context", side_effect=spy_context),
        ):
            load_ca_bundle(cert, roots=(self.control, self.workspace))
        self.assertEqual(len(seen_cafiles), 1)
        self.assertFalse(seen_cafiles[0].is_relative_to(self.workspace.resolve()))
        self.assertFalse(seen_cafiles[0].is_relative_to(self.control.resolve()))
        self.assertEqual(list(ws_tmp.iterdir()), [])
        with self.assertRaisesRegex(ValueError, "outside mutable workspaces"):
            _external_tempdir((Path("/"),))
