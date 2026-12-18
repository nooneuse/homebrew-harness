"""Narrow service reasoning on the existing prepared Agent Loop."""

from homebrew_harness.runtime.limits import current_limits
from homebrew_harness.runtime.errors import boundary_error, error_message
from homebrew_harness.runtime.runtime_state import RecoveryRequired

import json
import copy
from pathlib import Path

from homebrew_harness.context.skill_loader import SkillLoader
from homebrew_harness.execution.model_connections import HostModels, read_environment
from homebrew_harness.execution.model_gateway import (
    ModelGateway,
    UsageLedger,
    GatewayLimits,
    Deadline,
)
from homebrew_harness.runtime.assembly import _prepare_loop
from homebrew_harness.runtime.capabilities import Capabilities
from homebrew_harness.runtime.loop_components import LoopComponents
from homebrew_harness.runtime.output import output_scope
from .phase_output import evidence_file, has_pr_snapshot
from .maintenance_spec import number
from .job_contracts import JobContract
from .protocol import fingerprint
from .record_pages import RecordPages

from .model_work_tools import NAMES as WORK_TOOLS

SERVICE_TOOLS = (
    frozenset({"service_read", "service_propose", "service_read_code"}) | WORK_TOOLS
)


class JobYielded(Exception):
    """A checkpointed attempt can continue in another execution."""


class ServiceAgent:
    def __init__(self, runtime, store, stop, *, model_profile=None, yield_requested=None):
        self.runtime, self.store, self.stop = runtime, store, stop
        self.yield_requested = yield_requested
        settings = runtime.core.config.settings
        self.advisory_seen = {}
        environment = (
            read_environment(settings.env_file, runtime.store.root)
            if settings.env_file
            else None
        )
        from homebrew_harness.execution.providers.backends import backend_scope

        with backend_scope(getattr(runtime, "saved_model_bindings", None)):
            self.models = HostModels(
                runtime.store.root,
                config=settings.models_config,
                alias=model_profile
                or store.policy["model_profile"]
                or settings.lead_model,
                environment=environment,
            )
        self.binding = self.models.open(
            context_chars=settings.context_chars, output_tokens=settings.output_tokens
        )
        self.gateway = ModelGateway(
            self.binding.client,
            GatewayLimits(request_timeout=settings.request_seconds),
            workdir=runtime.store.root,
            ledger=UsageLedger(runtime.store.root, runtime_limits=settings.runtime_limits),
        ).with_options(timeout=settings.request_seconds)
        self.models.track_gateway(self.gateway)
        self.base_binding = self.binding
        self.skills = SkillLoader(Path(__file__).parent / "skills")
        self.job = None
        self.record_pages = RecordPages()
        self.proposal = None
        self.stage = None
        self.assessment_plan = None
        self.project_context = None
        self.phase_counts = {}
        self.phase_warning_at = {}
        self.phase_feedback = None
        self.phase_key = None
        self.phase_signature = None
        self.selected_evidence = None
        self.used_phases = set()
        self.code_evidence = {}
        from .communication.prompts import defaults, identity

        self.builtin_prompts = defaults()
        self.discussion_prompts = None
        self.prompt_identity = identity(
            runtime.spec.communication.get("prompt_files", {}), self.builtin_prompts
        )
        self.override_bindings = {}
        from .model_control import ServiceModels

        self.model_control = ServiceModels(self)
        for alias in {
            runtime.spec.operations.get("audit_model"),
            runtime.spec.operations.get("supervisor_model"),
            (runtime.spec.delivery or {}).get("review_model"),
            (runtime.spec.communication or {}).get("model_profile"),
            (runtime.spec.communication or {}).get("review_model"),
            (runtime.spec.communication or {}).get("assessment_model"),
        } - {None, self.models.alias}:
            selected = self.models.registry.select(
                alias,
                context_chars=settings.context_chars,
                max_output_tokens=settings.output_tokens,
            )
            self.override_bindings[alias] = selected.identity()
            self.model_control.add(alias, selected)
        self.model_control.load()

    def identity(self):
        from .protocol import fingerprint

        return {
            "model": self.base_binding.identity(),
            "catalog": self.models.registry.manifest(),
            "overrides": self.override_bindings,
            "prompts": self.prompt_identity,
            "skills": fingerprint(
                {k: v.content for k, v in self.skills.skills.items()}
            ),
        }

    def describe_tools(self, definitions):
        tools = copy.deepcopy(definitions)
        for definition in tools:
            function = definition.get("function", {})
            properties = function.get("parameters", {}).get("properties", {})
            # Keep validation in the dispatch contract; model-facing string schemas
            # need not rely on regex generation in compatible provider tool decoders.
            # Fields can share a template even after deepcopy. Detach each
            # field before tailoring it, including across tool definitions.
            for name, value in properties.items():
                properties[name] = {
                    key: item for key, item in value.items() if key != "pattern"
                }
            if self.job and self.job["kind"] == "supervisor" and function.get("name") == "service_read":
                from .supervisor import SECTIONS

                function["description"] = "Read a frozen Supervisor section. Continue with next_offset and expected_version."
                properties["kind"] = {"type": "string", "enum": ["overview"]}
                properties["identity"] = {"type": "string", "enum": list(SECTIONS)}
                function["parameters"]["required"] = ["kind", "identity"]
            if self.job and self.job["kind"] == "discussion" and function.get("name") == "service_propose":
                stage = getattr(self, "stage", None)
                if stage != "reply":
                    function["description"] += (
                        " For develop, supply a draft with text, policy scope and acceptance or reuse a complete draft."
                        " Open maintainer questions prevent develop and repair even alongside requester questions."
                    )
                if stage != "assessment":
                    function["description"] += " For reply_thread, use a thread_id from this round's history."
            if self.job and self.job["kind"] != "conversation":
                if function.get("name") == "service_manage_execution":
                    properties["operation"]["enum"] = [
                        "list",
                        "inspect",
                        "read",
                        "wait",
                    ]
                    function["description"] = (
                        "Observe owned Work executions and their real results. This proposal job cannot stop or steer execution."
                    )
                elif function.get("name") == "service_integration_control":
                    properties["operation"]["enum"] = ["inspect"]
                    function["description"] = (
                        "Inspect the selected Git integration. Apply changes only through an admitted Work action, not a read-only proposal."
                    )
            if (
                function.get("name") == "service_read"
                and self.job
                and self.job["kind"]
                in {
                    "review",
                    "ci_triage",
                    "publication",
                    "validation_plan",
                    "recovery_plan",
                }
            ):
                properties["kind"]["enum"] = [
                    "changesets",
                    "work",
                    "requirements",
                    "events",
                    "evidence",
                    "policy",
                    "job",
                    "project_context",
                    "quality_output",
                ]
                properties["identity"][
                    "description"
                ] = "Use exact IDs from input: changesets=job.target, work=input.work_context.id, quality_output=quality[].outputs[].id."
            if (
                function.get("name") != "service_read"
                or not self.job
                or self.job["kind"] != "discussion"
            ):
                continue
            properties["kind"]["enum"] = [
                "discussions",
                "discussion_events",
                "events",
                "rounds",
                "review_snapshots",
                "review_operations",
                "communication_actions",
                "decisions",
                "requirements",
                "work",
                "policy",
                "job",
                "project_context",
            ]
            properties["identity"][
                "description"
            ] = "Use the exact current job/topic ID or an ID returned by the frozen evidence directory. Never invent placeholders."
            if not JobContract(self.store, self.job).code_available:
                properties["kind"]["enum"].remove("project_context")
            own_pr = self.job["input"].get("own_pr")
            if own_pr:
                properties["kind"]["enum"].extend(["changesets", "quality_output"])
                properties["identity"]["description"] += (
                    " For changesets use own_pr.changeset_id; for quality_output use an output ID read from that candidate's receipts."
                )
            ids = {"", self.job["id"], self.job["target"]}
            ids.update(self.job["input"].get("events", []))
            for field in ("review_id", "work_id"):
                if self.job["input"].get(field):
                    ids.add(self.job["input"][field])
            for field in ("facts", "questions", "findings"):
                for item in self.job["input"]["projection"].get(field, []):
                    ids.update(item.get("sources", []))
            with self.store.db.connection() as conn:
                count = conn.execute(
                    "SELECT count(*) FROM records WHERE section='service_events' AND owner=? AND json_extract(value,'$.discussion_id')=? AND json_extract(value,'$.sequence')<=?",
                    (
                        "service:" + self.store.id,
                        self.job["target"],
                        self.job["input"]["seq"],
                    ),
                ).fetchone()[0]
            if count <= 32 and len(ids) <= 32:
                with self.store.db.connection() as conn:
                    ids.update(
                        row[0]
                        for row in conn.execute(
                            "SELECT key FROM records WHERE section='service_events' AND owner=? AND json_extract(value,'$.discussion_id')=? AND json_extract(value,'$.sequence')<=?",
                            (
                                "service:" + self.store.id,
                                self.job["target"],
                                self.job["input"]["seq"],
                            ),
                        )
                    )
                for section in (
                    "service_decisions",
                    "service_requirements",
                    "service_communication_actions",
                    "service_review_operations",
                    "service_discussion_rounds",
                ):
                    with self.store.db.connection() as conn:
                        rows = conn.execute(
                            "SELECT key FROM records WHERE section=? AND owner=? AND json_extract(value,'$.discussion_id')=? LIMIT 33",
                            (section, "service:" + self.store.id, self.job["target"]),
                        ).fetchall()
                    ids.update(row[0] for row in rows)
                if len(ids) <= 32 and not own_pr:
                    properties["identity"]["enum"] = sorted(ids)
        return tools

    def handlers(self):
        return {
            "service_read": self.read,
            "service_propose": self.propose,
            "service_read_code": self.read_code,
            "glob": self.glob,
            "search_text": self.search,
            **self.work_tools(),
        }

    def read(
        self,
        kind,
        identity="",
        offset=0,
        limit=4000,
        expected_version=None,
        workdir=None,
    ):
        contract = JobContract(self.store, self.job)
        contract.authorize(kind, identity)
        number(offset, "offset", 0, 2**63 - 1, integer=True)
        number(limit, "limit", 1, 16000, integer=True)

        def page(raw, **metadata):
            record = (self.job["id"], kind, identity)
            data = self.record_pages.page(record, raw, offset, limit, expected_version)
            return json.dumps({**metadata, **data}, ensure_ascii=False)

        if expected_version is not None and kind in {"work_list", "history", "discussion_events"}:
            raise ValueError("Directory pages use a cursor. Omit expected_version.")
        if kind == "quality_output":
            from .delivery.quality import read_output

            primary = contract.primary()
            if contract.kind == "recovery_plan":
                primary = self.store.get("changesets", primary["changeset_id"])
            elif contract.kind == "discussion":
                primary = self.store.get("changesets", self.job["input"]["own_pr"]["changeset_id"])
            return json.dumps(
                read_output(primary, identity, offset, limit, expected_version), ensure_ascii=False
            )
        if kind == "evidence":
            record = self.store.get(kind, identity)
            if record.get("kind") == "published_source_reference":
                return page(record["text"], id=identity, source_commit=record.get("source_commit"))
        if kind == "project_context":
            return page(json.dumps(self.project_context, ensure_ascii=False))
        override = contract.override(kind, identity)
        if override is not None:
            return page(json.dumps(override, ensure_ascii=False))
        if (
            getattr(self.runtime, "maintenance", None)
            and self.runtime.maintenance.communication
        ):
            communication = self.runtime.maintenance.communication.store
            from .communication.store import SECTIONS

            if kind in SECTIONS:
                return page(json.dumps(communication.get(kind, identity), ensure_ascii=False), id=identity)
            if kind == "discussion_events":
                return json.dumps(
                    contract.events(offset, limit),
                    ensure_ascii=False,
                )
        if kind == "health":
            value = self.runtime.operations.health_snapshot()
        elif kind == "policy":
            value = self.store.policy
        elif kind == "work":
            value = self.store.store.work(identity, self.store.id)
        elif kind == "work_list":
            value = (
                contract.work_directory(offset, limit)
                if self.job["kind"] == "conversation"
                else self.store.store.page(
                    self.store.id, cursor=offset, limit=min(limit, 20)
                )
            )
            return json.dumps(value, ensure_ascii=False)
        elif kind == "job":
            value = self.store.job_get(identity)
        elif kind in {
            "events",
            "messages",
            "reports",
            "decisions",
            "sources",
            "evidence",
            "changesets",
            "actions",
            "batches",
            "audits",
            "incidents",
            "upgrade_plans",
            "operations",
            "requirements",
        }:
            return json.dumps(
                self.store.read(
                    kind,
                    identity,
                    offset=offset,
                    limit=limit,
                    expected_version=expected_version,
                ),
                ensure_ascii=False,
            )
        elif kind == "history":
            return json.dumps(contract.history(offset), ensure_ascii=False)
        else:
            raise ValueError("Unsupported service read kind.")
        return page(json.dumps(value, ensure_ascii=False))

    def code_root(self):
        if self.job and not JobContract(self.store, self.job).handler.code:
            raise ValueError(
                "This job reads stored evidence rather than workspace code."
            )
        if (
            self.job
            and self.job["kind"] == "discussion"
            and self.job["input"].get("subject", {}).get("kind") == "change_request"
            and not self.job["input"].get("review_id")
        ):
            raise ValueError("PR code reads require a fixed review snapshot.")
        if (
            self.job
            and self.job["kind"] == "discussion"
            and self.job["input"].get("review_id")
        ):
            snapshot = self.runtime.maintenance.communication.store.get(
                "review_snapshots", self.job["input"]["review_id"]
            )
            from .communication.snapshots import verify

            verify(snapshot, self.runtime.spec.communication)
            return Path(snapshot["workspace"])
        if self.job and self.job["kind"] == "recovery_plan":
            work = self.store.store.work(self.job["target"], self.store.id)
            return Path(work.get("run_workspace") or self.runtime.spec.workspace)
        if self.job and self.job["kind"] == "upgrade_assessment":
            plan = self.store.get("upgrade_plans", self.job["target"])
            return Path(
                self.runtime.spec.operations["upgrade_candidates"][plan["alias"]][
                    "workspace"
                ]
            )
        if self.job and self.job["kind"] == "audit":
            return Path(self.store.get("audits", self.job["target"])["workspace"])
        if self.job and self.job["kind"] in {
            "review",
            "ci_triage",
            "publication",
            "validation_plan",
        }:
            row = self.store.get("changesets", self.job["target"])
            if row.get("candidate"):
                return Path(row["candidate"]["workspace"])
            work = self.store.store.work(row["work_id"], self.store.id)
            return Path(work.get("run_workspace") or self.runtime.spec.workspace)
        return Path(self.runtime.spec.workspace)

    def glob(self, pattern, workdir=None):
        from homebrew_harness.tools.files import run_glob
        from homebrew_harness.security.file_visibility import file_access_scope

        with file_access_scope(restrict_archives=True):
            return run_glob(pattern, self.code_root())

    def search(self, text, pattern="**/*", limit=20, workdir=None):
        from homebrew_harness.tools.queries import search_text
        from homebrew_harness.security.file_visibility import file_access_scope

        with file_access_scope(restrict_archives=True):
            return search_text(
                text,
                pattern=pattern,
                limit=limit,
                workdir=self.code_root(),
            )

    def read_code(self, path, offset=0, limit=100, expected_version=None, workdir=None):
        from homebrew_harness.tools.files import read_response, run_read
        from homebrew_harness.security.file_visibility import (
            model_parts,
            host_managed_parts,
        )

        root = self.code_root()
        if path == "project_context" and not (root / path).is_file():
            raise ValueError(
                "project_context is JSON evidence, not a file. Use service_read(kind='project_context') or a real file path from its documents/subcommands."
            )
        evidence_path = path
        root, path = evidence_file(root, path, pr_snapshot=has_pr_snapshot(self.job))
        _, parts = model_parts(root, path)
        if host_managed_parts(parts) or ".worktrees" in parts:
            raise ValueError(
                "Service reasoning cannot read runtime or credential directories."
            )
        number(offset, "offset", 0, 10000000, integer=True)
        number(limit, "limit", 1, 500, integer=True)
        if self.stage != "reply":
            from .project_context import file_version

            try:
                self.code_evidence[evidence_path] = file_version(root, path)
            except (OSError, ValueError):
                self.code_evidence[evidence_path] = None
        page = run_read(
            path=path,
            offset=offset,
            limit=limit,
            expected_version=expected_version,
            workdir=root,
        )
        if evidence_path != path:
            value = json.loads(page)
            value["path"] = evidence_path
            return read_response(value)
        return page

    def propose(self, proposal, workdir=None):
        self.proposal = None
        raw = json.loads(proposal)
        selected = raw.pop("evidence_paths", None) if isinstance(raw, dict) else None
        allowed = set(self.code_evidence)
        allowed.update(
            d["path"] for d in (self.project_context or {}).get("documents", [])
        )
        evidence_limit = current_limits().assessment_evidence_paths
        if selected is not None and (
            not isinstance(selected, list)
            or evidence_limit is not None
            and len(selected) > evidence_limit
            or any(
                not isinstance(path, str) or path not in allowed for path in selected
            )
        ):
            raise ValueError(
                "evidence_paths must select provided or read project files."
            )
        self.selected_evidence = selected
        if self.stage == "assessment":
            from .communication.reasoning import assessment

            self.proposal = assessment(self.store, self.job, raw)
        elif self.stage == "reply":
            from .communication.reasoning import reply

            self.proposal = reply(self.assessment_plan, raw, self.store, self.job)
        else:
            self.proposal = JobContract(self.store, self.job).validate(raw)
        return json.dumps(
            {"candidate_ready": True, "persisted": False, "authorized": False}
        )

    def model_attempt(self):
        count = self.phase_counts.get(self.phase_key, 0)
        limit = self.store.policy["job_turns"]
        if limit is not None and count >= limit:
            raise boundary_error(
                ValueError,
                "service_job_turn_limit",
                "Service phase model-call limit reached.",
                limit_name="maintenance.job_turns",
                limit_value=self.store.policy["job_turns"],
                observed_value=count,
                unit="model_calls",
                phase=self.phase_key,
            )
        self.phase_counts[self.phase_key] = count + 1
        self.made_request = True

    def observe_calls(self, messages):
        import time
        from homebrew_harness.runtime.limits import observe

        observe(
            messages,
            [
                (
                    "job_attempts",
                    self.job["attempts"],
                    self.store.policy["job_attempt_warning"],
                    "attempts",
                ),
                (
                    "job_elapsed",
                    self.job.get("active_seconds", 0) + time.time() - self.job.get("started_at", time.time()),
                    self.store.policy["job_warning_seconds"],
                    "seconds",
                ),
            ],
            self.__dict__.setdefault("advisory_seen", {}),
        )
        warning = self.store.policy["job_call_warning"]
        if warning is None:
            return
        count = self.phase_counts.get(self.phase_key, 0)
        threshold = self.phase_warning_at.get(self.phase_key, warning)
        if count < threshold:
            return
        from homebrew_harness.context.tracked_history import set_context

        set_context(
            messages,
            "service_call_observation",
            {
                "role": "user",
                "name": "service_call_observation",
                "content": f"This Service phase has made {count} model calls, passing its advisory threshold of {warning}. "
                "This is an observation, not a stop condition or a request to approve unfinished work. "
                "Assess current progress and remaining evidence; choose whether to continue or submit your conclusion. "
                "Existing deadlines, authorization, verification and publication requirements still apply.",
            },
        )
        while threshold <= count:
            threshold *= 2
        self.phase_warning_at[self.phase_key] = threshold

    def complete_phase(self, calls, messages):
        from .phase_output import evidence_update, overview_signature, versions
        from .project_context import build

        if len(calls) != 1 or calls[0].name != "service_propose":
            if any(call.name == "service_propose" for call in calls):
                self.proposal = None
            messages.append(
                {
                    "role": "user",
                    "content": "Read the necessary results, then call service_propose by itself with the final phase candidate. Free text does not complete this phase.",
                }
            )
            return False
        if self.proposal is None:
            return False
        if self.job["kind"] in {
            "review",
            "ci_triage",
            "publication",
            "validation_plan",
        }:
            latest = JobContract(self.store, self.job).input()
            signature = fingerprint(latest)
            if signature != self.phase_signature["primary"]:
                self.phase_signature["primary"] = signature
                self.proposal = None
                messages.append(
                    {
                        "role": "user",
                        "content": json.dumps(
                            {
                                "input": latest,
                                "instruction": "Current Work instructions or candidate evidence changed during reasoning. Re-evaluate this current input and submit a new proposal; no authority is granted.",
                            },
                            ensure_ascii=False,
                        ),
                    }
                )
                return False
        if self.job["kind"] == "discussion":
            from .communication.reasoning import work_status

            latest = work_status(self.store, self.job)
            if latest != self.phase_work_status:
                self.phase_work_status = latest
                self.proposal = None
                self.phase_signature["primary"] = fingerprint(
                    {
                        **JobContract(self.store, self.job).primary(),
                        "work_status": latest,
                    }
                )
                messages.append(
                    {
                        "role": "user",
                        "content": json.dumps(
                            {
                                "work_status": latest,
                                "instruction": "The recorded work state changed. Re-evaluate the public progress and submit a current candidate; original requirements are unchanged.",
                            }
                        ),
                    }
                )
                return False
        basis = dict(self.code_evidence)
        for document in (self.project_context or {}).get("documents", []):
            if (
                self.selected_evidence is not None
                and document["path"] in self.selected_evidence
            ):
                basis.setdefault(document["path"], document["sha256"])
        if self.selected_evidence is not None:
            basis = {
                path: value
                for path, value in basis.items()
                if path in self.selected_evidence
            }
        root = self.code_root() if self.project_context is not None else None
        current = (
            build(root, self.runtime.spec.communication or {})
            if root is not None
            else None
        )
        observed = versions(root, basis, pr_snapshot=has_pr_snapshot(self.job))
        update = evidence_update(
            overview_signature(self.project_context), basis, current, observed,
            drafting=self.stage == "reply",
        )
        if update:
            self.project_context = current
            self.code_evidence.update(observed)
            self.proposal = None
            messages.append(
                {
                    "role": "user",
                    "content": json.dumps(update, ensure_ascii=False),
                }
            )
            return False
        saved = dict(self.store.job_get(self.job["id"]).get("phase_outputs", {}))
        saved[self.phase_key] = {
            "signature": self.phase_signature,
            "overview": overview_signature(current),
            "candidate": self.proposal,
            "evidence": observed,
            "calls": self.phase_counts.get(self.phase_key, 0),
        }
        self.store.prepare_job(self.job, phase_outputs=saved)
        self.code_evidence = observed
        return True

    def bound_work(self):
        if not self.job:
            return None
        kind = self.job["kind"]
        if kind == "integration_assessment":
            return None  # Assess only the admitted, frozen pair of Git versions.
        if kind in {"triage", "recovery_plan"}:
            return self.job["target"]
        if kind in {"review", "ci_triage", "publication", "validation_plan"}:
            return self.store.get("changesets", self.job["target"])["work_id"]
        if kind == "conversation":
            return self.store.get("messages", self.job["target"]).get("work_id")
        return self.job.get("input", {}).get("work_id")

    def work_tools(self):
        from .model_work_tools import ModelWorkTools
        from types import SimpleNamespace

        work = self.bound_work()
        if (
            not work
            or not self.runtime.maintenance.delivery
            or getattr(self, "stage", None) == "reply"
        ):
            return {}
        service = SimpleNamespace(
            query=lambda name, args: self.runtime.dispatch(self.runtime.id, name, args),
            command=lambda name, args, request_id=None: self.runtime.dispatch(
                self.runtime.id,
                name,
                args,
                request_id or __import__("uuid").uuid4().hex,
            ),
        )
        return ModelWorkTools(
            service, work, read_only=self.job["kind"] != "conversation"
        ).tools()

    def run(self, job):
        self.advisory_seen = {}
        with self.model_control.lock:
            self.binding, self.gateway = self.model_control.select(job)
            try:
                return self._run(job)
            finally:
                self.model_control.save()

    def _run(self, job):
        from homebrew_harness.execution.execution_control import control_scope
        from .project_context import build

        self.job, self.stage, self.code_evidence = job, None, {}
        self.made_request = False
        self.phase_counts, self.used_phases, self.phase_feedback = {}, set(), None
        self.phase_warning_at = {}
        seconds = self.store.policy["job_seconds"]
        deadline = Deadline.after(
            None if seconds is None else max(0, seconds - job.get("active_seconds", 0))
        )
        with control_scope(deadline=deadline, cancel_events=(self.stop,)):
            root = self.code_root() if JobContract(self.store, job).code_available else None
            context = build(root, self.runtime.spec.communication or {}) if root is not None else None
            preparation = {"project_context": context}
            if job["kind"] == "discussion":
                from .communication.prompts import load

                self.discussion_prompts = self.store.job_get(job["id"]).get(
                    "discussion_prompts"
                )
                if self.discussion_prompts is None:
                    self.discussion_prompts = load(
                        self.runtime.spec.communication.get("prompt_files", {}),
                        builtin=self.builtin_prompts,
                        roots=(self.runtime.store.root, self.runtime.spec.workspace),
                    )
                    preparation["discussion_prompts"] = self.discussion_prompts
            self.store.prepare_job(job, **preparation)
            from .phase_output import overview_signature, versions

            while True:
                self.used_phases = set()
                if job["kind"] == "discussion" and not job["input"].get("review_id"):
                    from .communication.reasoning import run

                    result = run(self, job, context, deadline)
                else:
                    result = self._execute(job, project=context, deadline=deadline)
                after = (
                    build(self.code_root(), self.runtime.spec.communication or {})
                    if context is not None
                    else None
                )
                outputs = self.store.job_get(job["id"]).get("phase_outputs", {})
                stale = [
                    phase
                    for phase in self.used_phases
                    if phase in outputs
                    and (
                        outputs[phase]["overview"] != overview_signature(after)
                        or outputs[phase]["evidence"]
                        != versions(
                            self.code_root() if context is not None else None,
                            outputs[phase]["evidence"], pr_snapshot=has_pr_snapshot(job),
                        )
                    )
                ]
                assessment = self.store.job_get(job["id"]).get("discussion_assessment")
                if assessment and not has_pr_snapshot(job) and (
                    assessment["signature"]["project"] != overview_signature(after)
                    or assessment.get("evidence", {})
                    != versions(root, assessment.get("evidence", {}))
                ):
                    stale.append("assessment")
                if not stale:
                    return result
                self.phase_feedback = {
                    "changed_phases": stale,
                    "instruction": "Repository observations changed after phase preparation. Saved candidates are available in this job's phase_outputs. Re-evaluate affected evidence; keep user requirements and fixed execution objects unchanged.",
                }
                context = after

    @staticmethod
    def invalid_saved_output(error):
        return {
            "instruction": "Saved phase output no longer matches the current contract; submit a current candidate.",
            "error": error_message(error),
        }

    def _execute(
        self, job, *, project=None, stage=None, deadline=None, selected=None, plan=None,
        cache_feedback=None,
    ):
        self.job, self.proposal = job, None
        self.project_context = project
        self.stage, self.assessment_plan, self.code_evidence = stage, plan, {}
        if selected is not None:
            self.binding, self.gateway = selected
        kind = job["kind"]
        contract = JobContract(self.store, job)
        primary = contract.primary()
        self.phase_work_status = None
        if kind == "discussion":
            from .communication.reasoning import work_status

            self.phase_work_status = work_status(self.store, job)
            primary = {**primary, "work_status": self.phase_work_status}
        if kind in {"review", "ci_triage", "publication", "validation_plan"}:
            if primary.get("candidate"):
                self.store.delivery.git.verify(primary["candidate"])
        if kind == "audit":
            from .operations.audit import verify

            verify(self.runtime, primary)
        from .phase_output import evidence_update, identity, overview_signature, valid, versions

        self.phase_key = stage or ("combined" if kind == "discussion" else kind)
        self.used_phases.add(self.phase_key)
        preview = contract.input(primary)
        self.phase_signature = {
            **identity(
                job, self.phase_key, self.binding, self.discussion_prompts, plan
            ),
            "primary": fingerprint(
                preview
                if kind in {"review", "ci_triage", "publication", "validation_plan"}
                else primary
            ),
        }
        cached = (
            self.store.job_get(job["id"]).get("phase_outputs", {}).get(self.phase_key)
        )
        root = self.code_root() if project is not None else None
        if valid(cached, self.phase_signature, project, root):
            try:
                if stage == "assessment":
                    from .communication.reasoning import restore_assessment

                    candidate = restore_assessment(self.store, job, cached["candidate"])
                elif stage == "reply":
                    from .communication.reasoning import reply

                    candidate = reply(plan, cached["candidate"], self.store, job)
                else:
                    candidate = contract.validate(cached["candidate"])
            except RecoveryRequired:
                raise
            except (ValueError, KeyError, TypeError) as error:
                cache_feedback = self.invalid_saved_output(error)
            else:
                self.code_evidence = dict(cached["evidence"])
                self.proposal = candidate
                return self.proposal
        if kind == "upgrade_assessment":
            preview["candidate"] = {
                k: primary["candidate"][k] for k in ("runtime", "package_hash", "proof")
            }
        directory = (
            self.runtime.store.root / ".harness" / "service_reasoning" / job["id"]
        )
        directory.mkdir(parents=True, exist_ok=True)
        instruction = contract.instruction(self.skills)
        if stage in {"assessment", "reply"}:
            from .job_contracts import COMMON

            name = "assessment" if stage == "assessment" else "draft"
            instruction = COMMON + self.discussion_prompts["texts"][name]
            instruction += contract.followup_instruction(drafting=stage == "reply")
            instruction += contract.discussion_evidence_instruction()
        elif kind == "discussion":
            instruction += "\n" + self.discussion_prompts["texts"]["assessment"]
        if kind == "discussion":
            if self.phase_work_status.get("state") == "delivered":
                instruction += (" The original Work is delivered. Old approvals cannot reopen it. "
                                "You may propose a useful response or ask the operator to consider separate follow-up work.")
            budget, sources = 6000, []
            for identity in reversed(job["input"].get("events", [])):
                if budget == 0:
                    break
                contract.authorize("events", identity)
                event = self.store.get("events", identity)
                body = event.get("content", {}).get("body", "")
                text = body[:budget]
                sources.append(
                    {
                        "id": identity,
                        "text": text,
                        "body_length": len(body),
                        "truncated": len(text) < len(body),
                        "state": event["content"].get("state"),
                        **({"pr_observation": observation} if (observation :=
                            (event["content"].get("metadata") or {}).get("review_basis")) else {}),
                    }
                )
                budget -= len(text)
            preview["source_previews"] = list(reversed(sources))
            if stage != "reply":
                from .communication.spec import open_questions

                # Keep short replies alongside the questions they may answer.
                projection = job["input"]["projection"]
                if projection.get("questions"):
                    preview["question_context"] = {
                        "total": len(projection["questions"]),
                        "instruction": (
                            "Omit questions if unchanged. Providing questions replaces the entire list. "
                            "First read the full projection.questions "
                            'with service_read(kind="discussions", identity=job.target). '
                            "Keep IDs, sources, maintainer and resolved questions."
                        ),
                    }
                questions = open_questions(projection, "requester")
                if questions:
                    pending = [{"id": q["id"], "text": q["text"]} for q in questions]
                    if len(json.dumps(pending, ensure_ascii=False)) <= budget:
                        preview["open_requester_questions"] = pending
                    else:
                        preview["open_requester_question_count"] = len(questions)
        if project and kind not in {
            "review",
            "ci_triage",
            "publication",
            "validation_plan",
        }:
            preview["project_context"] = project
        if plan:
            from .communication.reasoning import public

            preview["lead_assessment"] = public(plan)
        previous_failure = job.get("last_failure", {})
        if previous_failure.get("attempts") != job["attempts"] - 1:
            previous_failure = job
        messages = [
            {"role": "system", "content": instruction},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "job": {
                            **{k: job[k] for k in ("id", "kind", "target", "revision")},
                            **({"phase": stage} if stage else {}),
                        },
                        "policy": contract.policy(),
                        "execution_limits": {
                            "model_calls": self.store.policy["job_turns"],
                            "model_call_warning": self.store.policy["job_call_warning"],
                            "seconds": self.store.policy["job_seconds"],
                        },
                        "input": preview,
                        "previous_attempt": {
                            "attempts": job["attempts"],
                            **{key: previous_failure.get(key) for key in (
                                "error", "error_detail", "error_info", "unapplied_result"
                            )},
                        },
                        **(
                            {"project_context": project}
                            if project
                            and kind
                            in {"review", "ci_triage", "publication", "validation_plan"}
                            else {}
                        ),
                    },
                    ensure_ascii=False,
                ),
            },
        ]
        saved_intent = None
        saved_checkpoint = (
            self.store.job_get(job["id"])
            .get("phase_checkpoints", {})
            .get(self.phase_key)
        )
        if (
            saved_checkpoint
            and saved_checkpoint.get("signature", {}).get("input")
            == self.phase_signature["input"]
        ):
            same_window = saved_checkpoint.get("attempt") == job[
                "attempts"
            ] and saved_checkpoint.get("retry_generation", 0) == job.get(
                "retry_generation", 0
            )
            self.phase_counts[self.phase_key] = (
                saved_checkpoint.get("calls", 0) if same_window else 0
            )
            previous = saved_checkpoint.get("messages", [])
            if saved_checkpoint["signature"].get("evidence_paths") != self.phase_signature.get("evidence_paths"):
                previous = []  # A legacy PR checkpoint cannot prove which snapshot was read.
            if project is not None and "overview" not in saved_checkpoint:
                previous = []  # Older checkpoints cannot identify stale project observations.
            if previous:
                from homebrew_harness.storage.durable_runtime import repair_history

                if same_window:
                    saved_intent = saved_checkpoint.get("intent")
                    self.phase_warning_at.update(saved_checkpoint.get("warning_at", {}))
                    self.advisory_seen.update(saved_checkpoint.get("advisory_seen", {}))
                messages, _ = repair_history(copy.deepcopy(previous), [])
                messages[0] = {"role": "system", "content": instruction}
                evidence = saved_checkpoint.get("evidence", {})
                self.code_evidence = versions(root, evidence, pr_snapshot=has_pr_snapshot(job))
                update = evidence_update(
                    saved_checkpoint.get("overview"), evidence, project, self.code_evidence,
                    drafting=stage == "reply",
                )
                if saved_checkpoint.get("signature") != self.phase_signature:
                    if update and "project_evidence_update" in update:
                        preview.pop("project_context", None)  # Sent once in the evidence update below.
                    messages.append(
                        {
                            "role": "user",
                            "name": "current_job_input",
                            "content": json.dumps(
                                {
                                    "input": preview,
                                    "instruction": "Current facts and instructions supersede earlier plans; keep completed tool observations as history.",
                                },
                                ensure_ascii=False,
                            ),
                        }
                    )
                if not same_window:
                    messages.append(
                        {
                            "role": "user",
                            "name": "retry_attempt",
                            "content": json.dumps(
                                {
                                    "error": previous_failure.get("error_detail"),
                                    "instruction": "This is a new explicitly admitted attempt. Correct the failed response using current evidence and the current contract.",
                                },
                                ensure_ascii=False,
                            ),
                        }
                    )
                if update:
                    messages.append({"role": "user", "content": json.dumps(update, ensure_ascii=False)})

        # Restoring a checkpoint must not overwrite the current reassessment feedback.
        # Cache errors belong only to this phase. A cache hit consumes them
        # without discarding repository changes needed by a later phase.
        for feedback in (self.phase_feedback, cache_feedback):
            if feedback:
                messages.append({"role": "user", "content": json.dumps(feedback, ensure_ascii=False)})
        self.phase_feedback = None

        def save_phase(messages, todo, intent, phase):
            checkpoints = dict(
                self.store.job_get(job["id"]).get("phase_checkpoints", {})
            )
            checkpoints[self.phase_key] = {
                "signature": self.phase_signature,
                "overview": overview_signature(self.project_context),
                "evidence": dict(self.code_evidence),
                "messages": copy.deepcopy(messages),
                "calls": self.phase_counts.get(self.phase_key, 0),
                "attempt": job["attempts"],
                "retry_generation": job.get("retry_generation", 0),
                "intent": intent.to_dict() if intent else None,
                "warning_at": dict(self.phase_warning_at),
                "advisory_seen": dict(self.advisory_seen),
            }
            self.store.prepare_job(job, phase_checkpoints=checkpoints)

        from homebrew_harness.storage.durable_runtime import boundary_observer

        yielded = False

        def yield_after_checkpoint():
            nonlocal yielded
            # Each dispatch gets a request even if another job is waiting.
            # An assessment and its draft can also share this boundary.
            yielded = self.made_request and self.yield_requested()
            return yielded

        components = LoopComponents(
            runtime_limits=self.runtime.core.config.settings.runtime_limits,
            model_call_warning=self.store.policy["job_call_warning"],
            turn_warning_seconds=self.store.policy["job_warning_seconds"],
            skill_loader=self.skills,
            capabilities=Capabilities(),
            service_control=self,
            completion_check=self.complete_phase,
            model_attempt_hook=self.model_attempt,
            yield_after_checkpoint=yield_after_checkpoint if self.yield_requested else None,
            stop_event=self.stop,
            strict_tool_allowlist=kind == "supervisor",
            tool_allowlist=frozenset(
                {"service_read", "service_propose", "load_skill", "compact"}
            )
            | (
                {"service_read_code", "glob", "search_text"}
                if contract.code_available and stage != "reply"
                else set()
            )
            | frozenset(self.work_tools()),
            context_chars=self.binding.context_chars,
            archive_namespace="job-" + job["id"] + "-" + self.phase_key,
            worker_output_tokens=self.binding.max_output_tokens,
        )
        with (
            output_scope(),
            boundary_observer(save_phase),
            self.gateway.scope(
                role="service",
                context_id=job["id"],
                observations={"job_id": job["id"], "phase": self.phase_key,
                    "work_id": job.get("work_id") or primary.get("work_id") or (job["target"] if job["target"].startswith("work_") else None),
                    "profile": self.binding.profile, "attempt": job["attempts"]},
                deadline=deadline or Deadline.after(self.store.policy["job_seconds"]),
                cancel_event=self.stop,
            ),
            _prepare_loop(
                self.gateway, self.binding.model, directory, components
            ) as loop,
        ):
            if saved_intent:
                loop.components.compactor.intent.restore(saved_intent)
            else:
                loop.components.compactor.intent.update(contract.task(), new_task=True)
            limit = self.store.policy["job_turns"]
            loop.run(
                messages,
                (
                    max(1, limit - self.phase_counts.get(self.phase_key, 0))
                    if limit is not None
                    else None
                ),
                active_request=contract.task(),
            )
        if yielded:
            raise JobYielded
        if self.proposal is None:
            raise ValueError("Service reasoning did not submit a structured proposal.")
        if kind in {"review", "ci_triage", "publication", "validation_plan"}:
            if primary.get("candidate"):
                self.store.delivery.git.verify(primary["candidate"])
        if kind == "audit":
            verify(self.runtime, primary)
        return self.proposal

    def close(self):
        self.model_control.close()
        while not self.models.close_when_idle(0.1):
            pass
