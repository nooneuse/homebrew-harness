"""Versioned control methods; no runtime or transport dependency."""

import re
import json
import hashlib

VERSION = 1
MAX_FRAME = 256 * 1024
SERVICE_ID = re.compile(r"svc_[0-9a-f]{32}\Z")
MAINTENANCE_QUERIES = {
    "supervisor_preview": {"id"},
    "work_record_read": {"id", "kind", "identity", "offset", "limit", "expected_version"},
    "work_sources": {"id"},
    "work_source_read": {
        "id",
        "source_ref",
        "path",
        "offset",
        "limit",
        "expected_version",
    },
    "work_source_compare": {
        "id",
        "before",
        "after",
        "offset",
        "limit",
        "path",
        "expected_version",
    },
    "requests_page": {"work_id", "cursor", "limit", "expired"},
    "service_models": set(),
    "communication_get": {"kind", "id"},
    "communication_page": {"kind", "cursor", "limit", "state"},
    "communication_read": {"kind", "identity", "offset", "limit"},
    "communication_events": {"id", "cursor", "limit"},
    "delivery_status": {"kind", "id"},
    "service_page": {"kind", "cursor", "limit", "state"},
    "service_read": {"kind", "identity", "offset", "limit", "expected_version"},
    "job_get": {"id"},
    "conversation_get": {"id"},
    "report_get": {"id"},
    "report_inbox": {"context", "cursor", "limit"},
}
OPERATIONS_QUERIES = {
    "supervisor_status": set(),
    "overview": {"section", "cursor", "limit", "expected_version"},
    "ops_health": {"cursor", "limit", "expected_version"},
    "ops_list": {"cursor", "limit"},
    "ops_get": {"id"},
    "ops_read": {"id", "offset", "limit"},
}
OPERATIONS_COMMANDS = {
    "ops_quiesce": set(),
    "ops_resume_operations": set(),
    "ops_backup": set(),
    "ops_verify_backup": {"id"},
    "ops_restore_backup": {"id"},
    "ops_retention_preview": set(),
    "ops_retention_apply": {"id"},
    "ops_audit": {"force"},
    "ops_diagnose": {"id"},
    "ops_upgrade_prepare": {"alias"},
    "ops_upgrade_arm": {"id"},
    "ops_upgrade_confirm": {"id"},
    "ops_retry": {"id"},
}
SERVICE_EXECUTION_QUERIES = {
    "service_executions": {"cursor", "limit"},
    "service_execution_get": {"execution_id"},
    "service_execution_wait": {"execution_id", "seconds"},
    "service_execution_output": {"execution_id", "cursor", "limit", "stream"},
}
SERVICE_EXECUTION_COMMANDS = {
    "service_execution_stop": {"execution_id", "execution_revision"},
    "service_execution_input": {"execution_id", "text"},
}
QUERY_METHODS = {
    **SERVICE_EXECUTION_QUERIES,
    **OPERATIONS_QUERIES,
    **MAINTENANCE_QUERIES,
    "snapshot": set(),
    "focus_get": {"context"},
    "work_get": {"id"},
    "work_progress": {"id"},
    "work_executions": {"id", "cursor", "limit"},
    "work_execution_wait": {"id", "execution_id", "seconds"},
    "work_execution_get": {"id", "execution_id"},
    "work_execution_output": {"id", "execution_id", "cursor", "limit", "stream"},
    "work_input": {"id", "offset", "limit", "amendment"},
    "work_list": {"state", "cursor", "limit"},
    "schedules": {"cursor", "limit"},
    "requests": {"work_id"},
    "service_inbox": {"work_id", "include_expired", "limit"},
    "notification_status": set(),
    "receipt": {"request_id"},
}
MAINTENANCE_COMMANDS = {
    "supervisor_dry_run": set(),
    "work_continue": {"id", "revision", "action", "execution"},
    "work_apply_recovery": {"id", "revision", "job_id", "execution", "start"},
    "work_observe_target": {"id", "execution"},
    "work_integration_control": {
        "id",
        "revision",
        "operation",
        "execution",
        "caller_execution_id",
    },
    "job_control": {"id", "operation", "text"},
    "model_recover": {"profile", "revision"},
    "approval_review_retry": {"id", "revision"},
    "discussion_assess": {"id", "revision"},
    "discussion_pause": {"id", "revision"},
    "discussion_reopen": {"id", "revision"},
    "discussion_prepare_review": {"id", "revision"},
    "communication_plan": {"id", "revision", "plan"},
    "communication_request_authority": {"id", "revision"},
    "communication_inspect": {"id", "revision", "conclusion", "confirmed", "execution"},
    "delivery_prepare": {"id", "revision"},
    "delivery_plan": {
        "id",
        "revision",
        "kind",
        "body",
        "subject",
        "draft",
        "publication",
    },
    "delivery_request": {"id"},
    "delivery_inspect": {"id", "conclusion", "confirmed", "execution"},
    "delivery_refresh": {"id", "execution"},
    "delivery_assess_integration": {"id", "revision"},
    "delivery_ci_limits": {"ci_fix_limit", "ci_fix_warning"},
    "delivery_base_update": {"mode"},
    "batch_create": {"refs"},
    "batch_decide": {"id", "revision", "decisions"},
    "inbox_decide": {"actions", "work_id", "snapshot", "limit"},
    "inbox_refresh_expired": {"ids", "cursor"},
    "conversation_submit": {"text", "context", "work_id", "revision"},
    "service_decide": {"id", "revision", "decision", "text", "allow_extra_attempt"},
    "report_create": set(),
    "report_ack": {"id", "context"},
    "job_retry": {"id"},
    "work_revise": {"id", "revision", "text"},
    "work_request_authority": {"id", "revision"},
    "work_recovery_plan": {"id", "revision", "text", "execute"},
    "authority_revoke": {"id", "revision"},
}
COMMAND_METHODS = {
    **SERVICE_EXECUTION_COMMANDS,
    "work_execution_stop": {"id", "revision", "execution_id", "execution_revision"},
    "work_execution_input": {"id", "revision", "execution_id", "text"},
    **OPERATIONS_COMMANDS,
    **MAINTENANCE_COMMANDS,
    "focus": {"context", "id", "revision"},
    "tick": set(),
    "notification_send": {"force"},
    "submit": {"text", "goal", "priority"},
    "pause": {"revision", "scope"},
    "resume": {"revision"},
    "stop": {"revision"},
    "work_pause": {"id", "revision"},
    "work_resume": {"id", "revision"},
    "work_retry": {"id", "revision", "seconds"},
    "work_cancel": {"id", "revision"},
    "steer": {"id", "revision", "text"},
    "work_context": {"id", "revision", "text"},
    "interrupt": {"id", "revision", "text"},
    "decide": {"ref", "decision", "text", "runs", "seconds"},
}
METHODS = {**QUERY_METHODS, **COMMAND_METHODS}


def validate_method(method, payload):
    if (
        not isinstance(method, str)
        or method not in METHODS
        or not isinstance(payload, dict)
        or set(payload) - METHODS[method]
    ):
        raise ValueError("Unknown control method or fields.")


def validate_dry_run_id(request_id):
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 256:
        raise ValueError("A dry-run request ID must contain 1 to 256 characters and cannot be blank.")


def validate_envelope(value):
    if not isinstance(value, dict) or set(value) != {
        "version",
        "service_id",
        "method",
        "payload",
        "request_id",
    }:
        raise ValueError("Invalid control envelope.")
    if type(value["version"]) is not int or value["version"] != VERSION:
        raise ValueError("Unsupported control protocol version.")
    if not isinstance(value["service_id"], str) or not SERVICE_ID.fullmatch(
        value["service_id"]
    ):
        raise ValueError("Invalid service reference.")
    validate_method(value["method"], value["payload"])
    request_id = value["request_id"]
    if value["method"] == "supervisor_dry_run":
        validate_dry_run_id(request_id)
    elif request_id is not None and (
        not isinstance(request_id, str) or not 1 <= len(request_id) <= 256
    ):
        raise ValueError("Invalid control request_id.")
    if value["method"] in COMMAND_METHODS and request_id is None:
        raise ValueError("Control commands require a stable request_id.")


def response_size(service_id, result):
    envelope = {"version": VERSION, "service_id": service_id, "ok": True, "result": result}
    return len(json.dumps(envelope, ensure_ascii=False, allow_nan=False).encode())


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, allow_nan=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def request_key(kind, scope, request_id):
    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 256:
        raise ValueError("request_id must contain 1 to 256 characters.")
    return fingerprint([kind, scope, request_id])[:32]
