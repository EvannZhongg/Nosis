from uuid import uuid4

from ..base import JSONValue, Tool, ToolDefinition
from ..budget import output_fits
from ..context import ToolExecutionContext
from ...execution.authority import ExecutionAuthority, ExecutionScope
from ...permissions import PermissionPreset
from ...scheduler import (
    MAX_SCHEDULE_TITLE_CHARS,
    Schedule,
    SchedulerService,
    parse_end_at_input,
    parse_schedule_id_input,
    parse_schedule_prompt_input,
    parse_schedule_title_input,
    parse_schedule_update_input,
    parse_trigger_input,
    trigger_to_dict,
)
from ...session_store import JsonlSessionStore


def _service(context: ToolExecutionContext) -> SchedulerService:
    if not isinstance(context.scheduler, SchedulerService):
        raise RuntimeError("scheduler is unavailable")
    return context.scheduler


def _definition_authority(context: ToolExecutionContext) -> ExecutionAuthority:
    router = context.execution_router
    if router is None:
        raise RuntimeError("scheduled task execution router is unavailable")
    return router.authority


def _execution_authority(context: ToolExecutionContext) -> ExecutionAuthority:
    execution = context.execution
    if execution is None:
        raise RuntimeError("scheduled task execution was not resolved")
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
        raise PermissionError("Full Access scheduled tasks require Full Access")
    return preset


def _reject_unknown_arguments(
    arguments: dict[str, JSONValue], allowed: set[str]
) -> None:
    unknown = set(arguments) - allowed
    if unknown:
        raise ValueError(f"unsupported argument(s): {', '.join(sorted(unknown))}")


def _trigger_schema() -> dict[str, object]:
    return {
        "type": "object",
        "description": "When the task should run.",
        "properties": {
            "type": {"type": "string", "enum": ["once", "interval", "cron"]},
            "at": {
                "type": "string",
                "format": "date-time",
                "pattern": "(?:Z|[+-][0-9]{2}:[0-9]{2})$",
                "description": "Required for once. ISO-8601 date-time with an explicit UTC offset.",
            },
            "seconds": {
                "type": "integer",
                "minimum": 1,
                "description": "Required for interval. Elapsed seconds between runs; missed occurrences are skipped.",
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


def _schedule_metadata(schedule: Schedule, store: JsonlSessionStore) -> dict[str, JSONValue]:
    return {
        "schedule_id": schedule.schedule_id,
        "title": schedule.title,
        "trigger": trigger_to_dict(schedule.trigger),
        "workspace": schedule.workspace,
        "permission_preset": store.permission_preset_for(schedule.schedule_session_id).value,
        "enabled": schedule.enabled,
        "end_at": schedule.end_at.isoformat() if schedule.end_at else None,
        "next_run_at": schedule.next_run_at.isoformat() if schedule.next_run_at else None,
    }


class ScheduledTaskTool(Tool):
    name = "scheduled_task"

    def available(self, context):
        return (
            isinstance(context.scheduler, SchedulerService)
            and context.execution_router is not None
        )

    def definition(self, context):
        authority = _definition_authority(context)
        presets = [
            PermissionPreset.ASK_FOR_APPROVAL.value,
            PermissionPreset.WORKSPACE_ACCESS.value,
        ]
        if authority.allows_unattended(ExecutionScope.HOST):
            presets.append(PermissionPreset.FULL_ACCESS.value)
        permission_schema = {
            "type": "string",
            "enum": presets,
            "description": (
                "Permission preset of the task's session, shared with interactive use "
                "and future scheduled runs. Full Access requires the caller to have Full Access. "
                "Unattended runs cannot grant interactive approvals."
            ),
        }
        title_schema = {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_SCHEDULE_TITLE_CHARS,
            "description": "A short, descriptive task title for identifying the plan in lists.",
        }
        schedule_schema = {
            "type": "object",
            "description": "Required only for create. The complete new plan.",
            "properties": {
                "title": title_schema,
                "prompt": {
                    "type": "string",
                    "description": "What Nosis should do when the time arrives.",
                },
                "trigger": _trigger_schema(),
                "end_at": _date_time_schema(
                    "Optional end time for recurring plans, with an explicit UTC offset."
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
            "description": "Required only for update. Supply at least one field; omitted fields stay unchanged.",
            "minProperties": 1,
            "properties": {
                "title": title_schema,
                "prompt": {"type": "string"},
                "trigger": _trigger_schema(),
                "enabled": {
                    "type": "boolean",
                    "description": "False pauses the plan; true resumes it.",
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
            "Manage durable reminders and scheduled Agent tasks. "
            "Create requires schedule; update requires schedule_id and changes, "
            "preserving the session and run history. List returns titles and the first 100 "
            "prompt characters, with pagination (20 items by default, at most 50). "
            "By default it includes only plans with further scheduling or queued/running work; "
            "set include_inactive=true to include paused and finished plans. "
            "Use get with schedule_id to read the complete definition before editing its prompt; "
            "delete requires schedule_id and permanently removes the plan.",
            {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["create", "update", "list", "get", "delete"],
                    },
                    "schedule": schedule_schema,
                    "schedule_id": {
                        "type": "string",
                        "description": "Required only for get, update or delete.",
                    },
                    "changes": changes_schema,
                    "include_inactive": {
                        "type": "boolean",
                        "default": False,
                        "description": "List only. Include paused, finished and expired plans.",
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
        if action == "create":
            return self._create(arguments, context)
        if action == "update":
            return self._update(arguments, context)
        if action == "list":
            _reject_unknown_arguments(arguments, {"action", "include_inactive", "limit", "offset"})
            return self._list(arguments, context)
        if action == "get":
            _reject_unknown_arguments(arguments, {"action", "schedule_id"})
            schedule = _service(context).get_schedule(
                parse_schedule_id_input(arguments.get("schedule_id"))
            )
            return {
                **_schedule_metadata(schedule, JsonlSessionStore(context.sessions_directory)),
                "prompt": schedule.action.prompt,
                "origin_session_id": schedule.origin_session_id,
                "schedule_session_id": schedule.schedule_session_id,
                "created_at": schedule.created_at.isoformat(),
            }
        if action == "delete":
            _reject_unknown_arguments(arguments, {"action", "schedule_id"})
            schedule_id = parse_schedule_id_input(arguments.get("schedule_id"))
            _service(context).delete_schedule(schedule_id)
            return {"schedule_id": schedule_id, "deleted": True}
        raise ValueError("action must be create, update, list, get, or delete")

    def _create(self, arguments: dict[str, JSONValue], context: ToolExecutionContext):
        _reject_unknown_arguments(arguments, {"action", "schedule"})
        data = arguments.get("schedule")
        if not isinstance(data, dict):
            raise ValueError("schedule must be an object")
        _reject_unknown_arguments(
            data, {"title", "prompt", "trigger", "end_at", "permission_preset"}
        )
        title = parse_schedule_title_input(data.get("title"))
        prompt = parse_schedule_prompt_input(data.get("prompt"))
        trigger = parse_trigger_input(data.get("trigger"))
        end_at = parse_end_at_input(data.get("end_at"))
        preset = _parse_permission_preset(
            data.get("permission_preset", context.session.permission_preset.value), context,
        )
        schedule_session_id = str(uuid4())
        store = JsonlSessionStore(context.sessions_directory)
        store.bind_workspace(schedule_session_id, context.workspace.path)
        store.set_permission_preset(
            schedule_session_id,
            preset,
            context.workspace.path,
        )
        model_ref = store.model_ref_for(context.session.session_id)
        if model_ref is not None:
            store.set_model_ref(schedule_session_id, model_ref, context.workspace.path)
        schedule = _service(context).create_schedule(
            title=title,
            trigger=trigger,
            prompt=prompt,
            workspace=str(context.workspace.path),
            origin_session_id=context.session.session_id,
            schedule_session_id=schedule_session_id,
            end_at=end_at,
        )
        return {
            "schedule_id": schedule.schedule_id,
            "title": schedule.title,
            "schedule_session_id": schedule.schedule_session_id,
            "workspace": schedule.workspace,
            "permission_preset": preset.value,
            "next_run_at": schedule.next_run_at.isoformat() if schedule.next_run_at else None,
        }

    def _update(self, arguments: dict[str, JSONValue], context: ToolExecutionContext):
        _reject_unknown_arguments(arguments, {"action", "schedule_id", "changes"})
        schedule_id = parse_schedule_id_input(arguments.get("schedule_id"))
        changes = arguments.get("changes")
        if not isinstance(changes, dict) or not changes:
            raise ValueError("changes must be a non-empty object")
        parsed = parse_schedule_update_input({
            key: value for key, value in changes.items() if key != "permission_preset"
        })
        preset = (
            _parse_permission_preset(changes["permission_preset"], context)
            if "permission_preset" in changes else None
        )
        service = _service(context)
        if preset is None:
            schedule = service.update_schedule(schedule_id, **parsed)
        else:
            schedule = service.get_schedule(schedule_id)
            if context.session_permissions is None:
                raise RuntimeError("session permission control is unavailable")
            # Acquire the Session writer before applying either part of the update.
            with context.session_permissions(schedule.schedule_session_id) as permissions:
                if parsed:
                    schedule = service.update_schedule(schedule_id, **parsed)
                permissions.set_preset(preset)
        store = JsonlSessionStore(context.sessions_directory)
        return {
            **_schedule_metadata(schedule, store),
            "schedule_session_id": schedule.schedule_session_id,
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
        schedules = _service(context).list_schedules(include_inactive=include_inactive)
        store = JsonlSessionStore(context.sessions_directory)
        total = len(schedules)
        page: dict[str, JSONValue] = {
            "items": [], "total": total,
            "remaining": max(0, total - offset), "next_offset": None,
        }
        items: list[JSONValue] = []
        for schedule in schedules[offset:offset + limit]:
            item = {
                **_schedule_metadata(schedule, store),
                "prompt_preview": schedule.action.prompt[:100],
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
