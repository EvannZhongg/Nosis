from pathlib import Path
from uuid import uuid4

from ..base import JSONValue, Tool, ToolDefinition
from ..budget import output_fits
from ..context import ToolCapabilityFacts, ToolExecutionContext
from ...execution.authority import ExecutionAuthority, ExecutionScope
from ...permissions import PermissionPreset
from ...automation import (
    MAX_AUTOMATION_TITLE_CHARS,
    Automation,
    AutomationService,
    McpEventTrigger,
    ProbeTrigger,
    parse_max_runs_input,
    parse_end_at_input,
    parse_automation_id_input,
    parse_automation_prompt_input,
    parse_automation_title_input,
    parse_automation_update_input,
    parse_trigger_input,
    trigger_to_dict,
)
from ...automation.probe import probe_path
from ...workspace import Workspace
from ...session_store import JsonlSessionStore


def _service(context: ToolExecutionContext) -> AutomationService:
    if not isinstance(context.services.automation_service, AutomationService):
        raise RuntimeError("automation service is unavailable")
    return context.services.automation_service


def _execution_authority(context: ToolExecutionContext) -> ExecutionAuthority:
    execution = context.invocation.execution
    if execution is None:
        raise RuntimeError("automation execution was not resolved")
    return execution.authority


def _parse_permission_preset(value: object, context: ToolExecutionContext) -> PermissionPreset:
    try:
        preset = PermissionPreset(value)
    except (TypeError, ValueError) as error:
        raise ValueError(
            "permission_preset must be 'ask_for_approval', 'workspace_access', or 'full_access'"
        ) from error
    if (
        preset is PermissionPreset.FULL_ACCESS
        and not _execution_authority(context).allows_unattended(ExecutionScope.HOST)
    ):
        raise PermissionError("Full Access automations require Full Access")
    if preset is PermissionPreset.WORKSPACE_ACCESS and not _execution_authority(context).allows_unattended(ExecutionScope.WORKSPACE):
        raise PermissionError("Workspace Access automations require unattended workspace access")
    return preset


def _reject_unknown_arguments(
    arguments: dict[str, JSONValue], allowed: set[str]
) -> None:
    unknown = set(arguments) - allowed
    if unknown:
        raise ValueError(f"unsupported argument(s): {', '.join(sorted(unknown))}")


def _validate_trigger(trigger, workspace: Workspace, preset: PermissionPreset, context: ToolExecutionContext) -> None:
    if isinstance(trigger, ProbeTrigger):
        if not preset.authority.allows_unattended(preset.default_scope):
            raise PermissionError("probe requires unattended shell access")
        probe_path(workspace, trigger)
    elif isinstance(trigger, McpEventTrigger):
        events = _service(context).events
        if events is None:
            raise ValueError("MCP Events is unavailable")
        events.validate(workspace.path, trigger)


def _trigger_schema() -> dict[str, object]:
    return {
        "type": "object",
        "properties": {
            "type": {"type": "string", "enum": ["once", "interval", "cron", "mcp_event", "probe"]},
            "server": {"type": "string", "description": "MCP server identifier from list_events."},
            "name": {"type": "string", "description": "Event type from list_events."},
            "arguments": {"type": "object", "description": "MCP subscription arguments only. Never include the task prompt."},
            "script": {
                "type": "string",
                "description": (
                    "For probe, write a workspace-relative .py check and test it in the target session's "
                    "default shell scope (Full Access runs on the host, Workspace Access in the sandbox, "
                    "Ask for Approval cannot run probes). Use python -I -S -B -X utf8 - via stdin "
                    "(5s, 64 KiB source, 16 KiB stdout). "
                    "Print one JSON object with boolean matched and optional data. "
                    "Only a change from false to true triggers a turn (initially false). "
                    "Exit nonzero on failure to preserve the previous match state."
                ),
            },
            "at": {
                "type": "string",
                "format": "date-time",
                "pattern": "(?:Z|[+-][0-9]{2}:[0-9]{2})$",
                "description": "Required for once. ISO-8601 date-time with an explicit UTC offset.",
            },
            "seconds": {
                "type": "integer",
                "minimum": 1,
                "description": (
                    "Required for probe (seconds between checks) and interval (seconds between scheduled Agent turns)."
                ),
            },
            "start_at": {
                "type": ["string", "null"],
                "format": "date-time",
                "pattern": "(?:Z|[+-][0-9]{2}:[0-9]{2})$",
                "description": "Optional interval start with an explicit UTC offset.",
            },
            "expression": {
                "type": "string",
                "description": "Required for cron. Five-field cron expression with minute precision.",
            },
            "timezone": {
                "type": "string",
                "description": "IANA timezone name, such as Asia/Shanghai. Defaults to UTC.",
            },
        },
        "required": ["type"],
        "additionalProperties": False,
    }


def _date_time_schema(description: str) -> dict[str, object]:
    return {
        "type": ["string", "null"],
        "format": "date-time",
        "pattern": "(?:Z|[+-][0-9]{2}:[0-9]{2})$",
        "description": description,
    }


def _automation_metadata(automation: Automation, store: JsonlSessionStore) -> dict[str, JSONValue]:
    return {
        "automation_id": automation.automation_id,
        "title": automation.title,
        "trigger": trigger_to_dict(automation.trigger),
        "workspace": automation.workspace,
        "permission_preset": store.permission_preset_for(automation.target_session_id).value,
        "session": automation.session,
        "max_runs": automation.max_runs,
        "run_count": automation.run_count,
        "trigger_error": automation.trigger_error,
        "truncated": automation.truncated,
        "enabled": automation.enabled,
        "end_at": automation.end_at.isoformat() if automation.end_at else None,
        "next_run_at": automation.next_run_at.isoformat() if automation.next_run_at else None,
    }


class AutomationTool(Tool):
    name = "automation"

    def available(self, facts: ToolCapabilityFacts) -> bool:
        return facts.automation_service and facts.execution

    def definition(self, facts: ToolCapabilityFacts) -> ToolDefinition:
        if not facts.execution:
            raise RuntimeError("automation execution router is unavailable")
        authority = facts.authority
        presets = [PermissionPreset.ASK_FOR_APPROVAL.value]
        if authority.allows_unattended(ExecutionScope.WORKSPACE):
            presets.append(PermissionPreset.WORKSPACE_ACCESS.value)
        if authority.allows_unattended(ExecutionScope.HOST):
            presets.append(PermissionPreset.FULL_ACCESS.value)
        permission_schema = {
            "type": "string",
            "enum": presets,
            "description": (
                "Permission preset of the task's session, shared with interactive use "
                "and future automation runs. Full Access requires the caller to have Full Access. "
                "Unattended runs cannot grant interactive approvals."
            ),
        }
        title_schema = {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_AUTOMATION_TITLE_CHARS,
            "description": "Short task title for lists.",
        }
        prompt_schema = {
            "type": "string",
            "description": (
                "Complete Agent instructions preserving the user's goals and constraints. "
                "For probe and mcp_event, explain how to process the accompanying untrusted event data."
            ),
        }
        runs_schema = {
            "type": ["integer", "null"], "minimum": 1,
            "description": "Lifetime limit on dispatched Agent turns, excluding probe checks. Null means unlimited.",
        }
        automation_schema = {
            "type": "object",
            "description": "Required for create.",
            "properties": {
                "title": title_schema,
                "session": {
                    "type": "string", "enum": ["dedicated", "current"], "default": "dedicated",
                    "description": "Reuse a separate persistent session or continue this one. Current keeps its permissions.",
                },
                "prompt": prompt_schema,
                "trigger": _trigger_schema(),
                "max_runs": runs_schema,
                "end_at": _date_time_schema(
                    "Optional end time for recurring tasks, with an explicit UTC offset."
                ),
                "permission_preset": {
                    **permission_schema,
                    "description": permission_schema["description"] + " If omitted, inherits the caller session's current permission preset.",
                },
            },
            "required": ["title", "prompt", "trigger"],
            "additionalProperties": False,
        }
        changes_schema = {
            "type": "object",
            "description": "Required for update. Omitted fields stay unchanged.",
            "minProperties": 1,
            "properties": {
                "title": title_schema,
                "prompt": prompt_schema,
                "trigger": _trigger_schema(),
                "max_runs": runs_schema,
                "enabled": {
                    "type": "boolean",
                    "description": "False pauses the task. True resumes it.",
                },
                "end_at": _date_time_schema(
                    "New end time with an explicit UTC offset, or null to remove it."
                ),
                "permission_preset": permission_schema,
            },
            "additionalProperties": False,
        }
        return ToolDefinition(
            self.name,
            "Manage unattended Agent tasks. For monitoring, prefer a suitable mcp_event or a reliable "
            "lightweight probe. Both avoid idle model calls. Use interval when every cycle needs an Agent turn. "
            "Use list_events for MCP event types and input schemas. Check trigger_error via get or list. "
            "List defaults to active or pending tasks with prompt previews. Use get before editing the prompt. "
            "Update preserves the session and run history. Delete permanently removes the task.",
            {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["create", "update", "list", "get", "delete", "list_events"],
                    },
                    "server": {"type": "string", "description": "Optional server filter for list_events."},
                    "automation": automation_schema,
                    "automation_id": {
                        "type": "string",
                        "description": "Required only for get, update or delete.",
                    },
                    "changes": changes_schema,
                    "include_inactive": {
                        "type": "boolean",
                        "default": False,
                        "description": "List only. Include paused, finished and expired tasks.",
                    },
                    "limit": {
                        "type": "integer", "minimum": 1, "maximum": 50, "default": 20,
                        "description": "List only. Maximum items to return in this page.",
                    },
                    "offset": {
                        "type": "integer", "minimum": 0, "default": 0,
                        "description": "List only. Use next_offset from the previous page to continue.",
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        )

    def execute(self, arguments: dict[str, JSONValue], context: ToolExecutionContext):
        action = arguments.get("action")
        if action == "list_events":
            _reject_unknown_arguments(arguments, {"action", "server"})
            server = arguments.get("server")
            if "server" in arguments and (not isinstance(server, str) or not server):
                raise ValueError("server must be a non-empty string")
            events = _service(context).events
            if events is None:
                raise ValueError("MCP Events is unavailable")
            return events.discover(context.services.workspace.path, server)
        if action == "create":
            return self._create(arguments, context)
        if action == "update":
            return self._update(arguments, context)
        if action == "list":
            _reject_unknown_arguments(arguments, {"action", "include_inactive", "limit", "offset"})
            return self._list(arguments, context)
        if action == "get":
            _reject_unknown_arguments(arguments, {"action", "automation_id"})
            automation = _service(context).get_automation(
                parse_automation_id_input(arguments.get("automation_id"))
            )
            return {
                **_automation_metadata(automation, JsonlSessionStore(context.services.sessions_directory)),
                "prompt": automation.action.prompt,
                "origin_session_id": automation.origin_session_id,
                "target_session_id": automation.target_session_id,
                "created_at": automation.created_at.isoformat(),
            }
        if action == "delete":
            _reject_unknown_arguments(arguments, {"action", "automation_id"})
            automation_id = parse_automation_id_input(arguments.get("automation_id"))
            _service(context).delete_automation(automation_id)
            return {"automation_id": automation_id, "deleted": True}
        raise ValueError("action must be create, update, list, get, delete or list_events")

    def _create(self, arguments: dict[str, JSONValue], context: ToolExecutionContext):
        _reject_unknown_arguments(arguments, {"action", "automation"})
        data = arguments.get("automation")
        if not isinstance(data, dict):
            raise ValueError("automation must be an object")
        _reject_unknown_arguments(
            data, {"title", "prompt", "trigger", "end_at", "max_runs", "permission_preset", "session"}
        )
        title = parse_automation_title_input(data.get("title"))
        prompt = parse_automation_prompt_input(data.get("prompt"))
        trigger = parse_trigger_input(data.get("trigger"))
        end_at = parse_end_at_input(data.get("end_at"))
        max_runs = parse_max_runs_input(data.get("max_runs"))
        session = data.get("session", "dedicated")
        if session not in ("dedicated", "current"):
            raise ValueError("session must be dedicated or current")
        if session == "current" and ("permission_preset" in data or not context.services.is_main):
            raise ValueError("current requires a persistent main session and inherits its permissions")
        preset = _parse_permission_preset(
            data.get("permission_preset", context.services.session.permission_preset.value), context,
        )
        _validate_trigger(trigger, context.services.workspace, preset, context)
        origin_session_id = context.services.session.session_id
        target_session_id = origin_session_id
        if session == "dedicated":
            target_session_id = str(uuid4())
            store = JsonlSessionStore(context.services.sessions_directory)
            workspace = context.services.workspace.path
            store.bind_workspace(target_session_id, workspace)
            store.set_permission_preset(target_session_id, preset, workspace)
            model_ref = store.model_ref_for(origin_session_id)
            if model_ref is not None:
                store.set_model_ref(target_session_id, model_ref, workspace)
        automation = _service(context).create_automation(
            title=title,
            trigger=trigger,
            prompt=prompt,
            workspace=str(context.services.workspace.path),
            origin_session_id=origin_session_id,
            max_runs=max_runs,
            target_session_id=target_session_id,
            end_at=end_at,
        )
        return {
            "automation_id": automation.automation_id,
            "title": automation.title,
            "session": automation.session,
            "origin_session_id": automation.origin_session_id,
            "max_runs": automation.max_runs,
            "target_session_id": automation.target_session_id,
            "workspace": automation.workspace,
            "permission_preset": preset.value,
            "next_run_at": automation.next_run_at.isoformat() if automation.next_run_at else None,
        }

    def _update(self, arguments: dict[str, JSONValue], context: ToolExecutionContext):
        _reject_unknown_arguments(arguments, {"action", "automation_id", "changes"})
        automation_id = parse_automation_id_input(arguments.get("automation_id"))
        changes = arguments.get("changes")
        if not isinstance(changes, dict) or not changes:
            raise ValueError("changes must be a non-empty object")
        parsed = parse_automation_update_input({
            key: value for key, value in changes.items() if key != "permission_preset"
        })
        preset = (
            _parse_permission_preset(changes["permission_preset"], context)
            if "permission_preset" in changes else None
        )
        service = _service(context)
        automation = service.get_automation(automation_id)
        store = JsonlSessionStore(context.services.sessions_directory)
        if preset is not None and automation.session == "current":
            raise ValueError("current session permissions cannot be changed by automation")
        if parsed.get("enabled") or {"prompt", "trigger", "max_runs", "end_at"} & parsed.keys():
            target = preset or store.permission_preset_for(automation.target_session_id)
            _parse_permission_preset(target.value, context)
            if "trigger" in parsed or parsed.get("enabled"):
                _validate_trigger(parsed.get("trigger", automation.trigger), Workspace(Path(automation.workspace)), target, context)
        if preset is None:
            automation = service.update_automation(automation_id, **parsed)
        else:
            if context.services.session_permissions is None:
                raise RuntimeError("session permission control is unavailable")
            # Acquire the Session writer before applying either part of the update.
            with context.services.session_permissions(automation.target_session_id) as permissions:
                if parsed:
                    automation = service.update_automation(automation_id, **parsed)
                permissions.set_preset(preset)
        return {
            **_automation_metadata(automation, store),
            "target_session_id": automation.target_session_id,
        }

    def _list(self, arguments: dict[str, JSONValue], context: ToolExecutionContext):
        include_inactive = arguments.get("include_inactive", False)
        if not isinstance(include_inactive, bool):
            raise ValueError("include_inactive must be a boolean")
        limit = arguments.get("limit", 20)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
            raise ValueError("limit must be an integer between 1 and 50")
        offset = arguments.get("offset", 0)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        automations = _service(context).list_automations(include_inactive=include_inactive)
        store = JsonlSessionStore(context.services.sessions_directory)
        total = len(automations)
        page: dict[str, JSONValue] = {
            "items": [], "total": total,
            "remaining": max(0, total - offset), "next_offset": None,
        }
        items: list[JSONValue] = []
        for automation in automations[offset:offset + limit]:
            item = {
                **_automation_metadata(automation, store),
                "prompt_preview": automation.action.prompt[:100],
            }
            end = offset + len(items) + 1
            candidate = {
                "items": [*items, item], "total": total,
                "remaining": total - end,
                "next_offset": end if end < total else None,
            }
            if items and not output_fits(candidate):
                break
            items.append(item)
            page = candidate
        return page
