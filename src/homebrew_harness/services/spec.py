from homebrew_harness.runtime.limits import current_limits
"""Host declarations for service workspaces and fixed service schedules."""

from homebrew_harness.configuration import DEFAULT_SHUTDOWN_SECONDS

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from homebrew_harness.runs.spec import RunSpec
from .protocol import fingerprint as fingerprint, request_key as request_key
from homebrew_harness.security.safe_files import canonical_root

NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
SERVICE_ID = re.compile(r"svc_[0-9a-f]{32}\Z")
WORK_ID = re.compile(r"work_[0-9a-f]{32}\Z")


def seconds(value, name, minimum=0.01, maximum=604800):
    if (
        type(value) not in {int, float}
        or not math.isfinite(value)
        or value < minimum
    ):
        raise ValueError("Invalid service duration: " + name)
    return value


@dataclass(frozen=True)
class ScheduleSpec:
    name: str
    every_seconds: float
    action: str = "record_tick"
    prompt: str | None = None

    def __post_init__(self):
        if not isinstance(self.name, str) or not NAME.fullmatch(self.name):
            raise ValueError("Schedule names must be short identifiers.")
        seconds(self.every_seconds, "every_seconds", minimum=0.1, maximum=31536000)
        if self.action not in {"record_tick", "submit_work", "review_repository"}:
            raise ValueError("Unsupported fixed schedule action.")
        if self.action == "submit_work":
            RunSpec(self.prompt)
        elif self.prompt is not None:
            raise ValueError("record_tick does not accept a prompt.")


@dataclass(frozen=True)
class ServiceSpec:
    workspace: str
    run_defaults: dict = field(default_factory=dict)
    schedules: tuple = ()
    profile: str = "manual"
    poll_seconds: float = 0.1
    shutdown_seconds: float = DEFAULT_SHUTDOWN_SECONDS
    queue_limit: int = 1024
    control_port: int = 0
    sources: tuple = ()
    maintenance: dict = field(default_factory=dict)
    delivery: dict = field(default_factory=dict)
    operations: dict = field(default_factory=dict)
    communication: dict = field(default_factory=dict)
    preset: str | None = None
    notifications: dict = field(default_factory=dict)
    workspace_mode: str = "shared"
    max_concurrent_works: int = 1

    def __post_init__(self):
        from homebrew_harness.runtime.limits import limits_scope
        limits = self.run_defaults.get("runtime_limits") if isinstance(self.run_defaults, dict) else None
        with limits_scope(limits or current_limits()):
            self._validate()

    def _validate(self):
        if self.profile not in {"manual", "repository_maintenance"}:
            raise ValueError("Unsupported service profile.")
        if self.workspace_mode not in ("shared", "isolated"):
            raise ValueError('workspace_mode must be "shared" or "isolated".')
        if type(self.max_concurrent_works) is not int or not 1 <= self.max_concurrent_works <= 8:
            raise ValueError("max_concurrent_works must be an integer in 1..8.")
        if self.max_concurrent_works > 1 and self.workspace_mode != "isolated":
            raise ValueError('max_concurrent_works above 1 requires workspace_mode="isolated".')
        if self.preset is not None:
            if self.preset != "self_maintenance":
                raise ValueError("Unsupported service deployment preset.")
            from .self_maintenance import defaults

            run_defaults, delivery = defaults(self)
            object.__setattr__(self, "run_defaults", run_defaults)
            object.__setattr__(self, "delivery", delivery)
        path = Path(self.workspace).expanduser()
        if not path.is_absolute():
            raise ValueError("Service workspace must be an absolute host path.")
        object.__setattr__(self, "workspace", str(canonical_root(path)))
        if not isinstance(self.run_defaults, dict) or "prompt" in self.run_defaults:
            raise ValueError(
                "run_defaults contains fixed RunSpec settings, without prompt."
            )
        defaults = dict(self.run_defaults)
        unknown = set(defaults) - (set(RunSpec.__dataclass_fields__) - {"prompt"})
        if unknown:
            raise ValueError("Unknown service Run defaults.")
        RunSpec("Validate service execution scope", **defaults)
        object.__setattr__(
            self, "run_defaults", json.loads(json.dumps(defaults, allow_nan=False))
        )
        if not isinstance(self.schedules, (tuple, list)) or (current_limits().service_schedules is not None and len(self.schedules) > current_limits().service_schedules):
            raise ValueError("Schedules must be a list within any configured service_schedules limit.")
        schedules = tuple(
            s if isinstance(s, ScheduleSpec) else ScheduleSpec(**s)
            for s in self.schedules
        )
        if len({s.name for s in schedules}) != len(schedules):
            raise ValueError("Schedule names must be unique.")
        object.__setattr__(self, "schedules", schedules)
        seconds(self.poll_seconds, "poll_seconds", maximum=60)
        seconds(self.shutdown_seconds, "shutdown_seconds", maximum=60)
        if type(self.queue_limit) is not int or self.queue_limit < 1:
            raise ValueError("Invalid service queue limit.")
        from .maintenance_spec import validate_sources, validate_policy

        object.__setattr__(self, "sources", validate_sources(self.sources))
        if self.profile == "manual" and (self.sources or self.maintenance):
            raise ValueError(
                "Maintenance sources/policy require repository_maintenance profile."
            )
        if self.profile == "repository_maintenance":
            object.__setattr__(
                self,
                "maintenance",
                validate_policy(
                    self.maintenance, self.run_spec("Validate maintenance scope")
                ),
            )
        if self.preset == "self_maintenance":
            from .self_maintenance import check_scopes

            check_scopes(self.maintenance["scopes"])
        from .delivery.spec import validate as validate_delivery

        object.__setattr__(self, "delivery", validate_delivery(self.delivery))
        if self.delivery and self.profile != "repository_maintenance":
            raise ValueError("Delivery requires a maintenance profile.")
        from .communication.spec import validate as validate_communication

        object.__setattr__(
            self,
            "communication",
            validate_communication(self.communication, self.sources),
        )
        if self.communication and self.profile != "repository_maintenance":
            raise ValueError("Communication requires a maintenance profile.")

        from .operations.spec import validate as validate_operations

        object.__setattr__(self, "operations", validate_operations(self.operations))
        if self.profile != "repository_maintenance" and (
                self.operations["supervisor"] or self.operations["supervisor_model"] is not None):
            raise ValueError("Supervisor requires the repository maintenance profile.")
        from .notifications import validate_notifications

        object.__setattr__(self, "notifications", validate_notifications(self.notifications))
        if (
            any(job.action == "review_repository" for job in schedules)
            and self.profile != "repository_maintenance"
        ):
            raise ValueError("Repository reviews require the maintenance profile.")
        if type(self.control_port) is not int or not 0 <= self.control_port <= 65535:
            raise ValueError("Invalid service control port.")

    def with_host_defaults(self, settings):
        inherited = {
            "model_profile": settings.lead_model,
            "context_chars": settings.context_chars,
            "output_tokens": settings.output_tokens,
            "total_seconds": settings.total_seconds,
            "episode_seconds": settings.turn_seconds,
            "request_seconds": settings.request_seconds,
            "episode_model_calls": settings.max_turns,
            "runtime_limits": settings.runtime_limits,
            "memory_mode": settings.memory_mode,
            "write_paths": settings.write_paths,
            "allow_tests": settings.allow_tests,
        }
        # Runtime fields merge by name. The persisted RunSpec then owns the
        # complete effective values, including explicit historical false values.
        inherited.update(self.run_defaults)
        if self.run_defaults.get("runtime_limits") is not None:
            inherited["runtime_limits"] = {**settings.runtime_limits, **self.run_defaults["runtime_limits"]}
        else:
            inherited["runtime_limits"] = settings.runtime_limits
        return ServiceSpec(**{**self.data(), "run_defaults": inherited})

    def run_spec(self, prompt, goal=None):
        values = dict(self.run_defaults)
        if goal is not None:
            values["goal"] = goal
        return RunSpec(prompt, **values)

    def data(self):
        value = asdict(self)
        if self.preset is None:
            value.pop("preset")  # Keep existing specs and request identities stable.
        if not self.notifications:
            value.pop("notifications")
        if self.workspace_mode == "shared":
            value.pop("workspace_mode")
        if self.max_concurrent_works == 1:
            value.pop("max_concurrent_works")
        return json.loads(json.dumps(value, allow_nan=False))

    def validate_location(self, control):
        if self.communication:
            from .communication.prompts import load
            load(self.communication.get("prompt_files", {}), roots=(control, self.workspace))
        import os, stat

        control, workspace = canonical_root(Path(control)), Path(self.workspace)
        info = control.stat()
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("Service control directory must be owner-only.")
        if control.is_relative_to(workspace) or workspace.is_relative_to(control):
            raise ValueError(
                "Service control and execution directories must be separate."
            )
        from .operations.spec import validate_location

        validate_location(self.operations, (control, workspace))
        if self.notifications.get("enabled") and self.notifications["credentials_file"]:
            from .notifications import read_notification_credentials

            read_notification_credentials(self.notifications, (control, workspace))
        import homebrew_harness

        installed = Path(homebrew_harness.__file__).resolve().parent
        if installed.is_relative_to(workspace):
            raise ValueError(
                "Service runtime must be installed outside its mutable workspace."
            )

    @classmethod
    def load(cls, path, control):
        path = Path(path).expanduser().resolve()
        with path.open("rb") as stream:
            raw = stream.read(current_limits().config_file_bytes + 1)
        if len(raw) > current_limits().config_file_bytes:
            raise ValueError("Service specification exceeds runtime_limits.config_file_bytes.")
        data = json.loads(raw)
        if (
            not isinstance(data, dict)
            or type(data.get("version")) is not int
            or data.pop("version", None) != 1
        ):
            raise ValueError("Service specification requires version 1.")
        spec = cls(**data)
        spec.validate_location(control)
        if path.is_relative_to(Path(spec.workspace)) or path.is_relative_to(
            Path(control).resolve()
        ):
            raise ValueError(
                "Service specification must remain outside both workspaces."
            )
        return spec


def runtime_binding():
    import homebrew_harness

    root = Path(homebrew_harness.__file__).resolve().parent
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(path.read_bytes())
    return {"version": homebrew_harness.__version__, "fingerprint": digest.hexdigest()}
