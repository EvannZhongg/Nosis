"""GUI automation endpoints."""

from fastapi import APIRouter, Body, HTTPException

from agent_core import (
    JsonlSessionStore,
    AutomationRun,
    AutomationService,
    parse_automation_update_input,
    trigger_to_dict,
)
from agent_runtime.settings import SettingsStore


def _run_summary(run: AutomationRun | None) -> dict[str, object] | None:
    if run is None:
        return None
    return {
        "run_id": run.run_id,
        "status": run.status,
        "scheduled_for": run.scheduled_for.isoformat(),
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "error": run.error,
    }


def create_automations_router(
    settings: SettingsStore,
    store: JsonlSessionStore,
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/automations")
    def list_automations() -> list[dict[str, object]]:
        current = AutomationService(settings.directory / "automation.jsonl")
        latest_runs = {}
        active_runs = {}
        for run in current.runs:
            previous = latest_runs.get(run.automation_id)
            if previous is None or run.scheduled_for > previous.scheduled_for:
                latest_runs[run.automation_id] = run
            if run.status in {"queued", "running"}:
                active_runs[run.automation_id] = run
        return [
            {
                "automation_id": item.automation_id,
                "title": item.title,
                "prompt": item.action.prompt,
                "trigger": trigger_to_dict(item.trigger),
                "workspace": item.workspace,
                "permission_preset": store.permission_preset_for(item.target_session_id).value,
                "origin_session_id": item.origin_session_id,
                "target_session_id": item.target_session_id,
                "session_available": store.has_journal(item.target_session_id),
                "enabled": item.enabled,
                "session": item.session,
                "max_runs": item.max_runs,
                "run_count": item.run_count,
                "trigger_error": item.trigger_error,
                "truncated": item.truncated,
                "end_at": item.end_at.isoformat() if item.end_at else None,
                "next_run_at": (
                    item.next_run_at.isoformat() if item.next_run_at else None
                ),
                "latest_run": _run_summary(latest_runs.get(item.automation_id)),
                "active_run": _run_summary(active_runs.get(item.automation_id)),
            }
            for item in current.automations
        ]

    @router.put("/api/automations/{automation_id}")
    def update_automation(
        automation_id: str,
        payload: dict[str, object] = Body(...),
    ) -> dict[str, object]:
        try:
            current = AutomationService(settings.directory / "automation.jsonl")
            changes = parse_automation_update_input(payload)
            item = current.update_automation(automation_id, **changes)
            return {
                "automation_id": item.automation_id,
                "title": item.title,
                "target_session_id": item.target_session_id,
                "trigger": trigger_to_dict(item.trigger),
                "permission_preset": store.permission_preset_for(item.target_session_id).value,
                "enabled": item.enabled,
                "session": item.session,
                "max_runs": item.max_runs,
                "run_count": item.run_count,
                "trigger_error": item.trigger_error,
                "truncated": item.truncated,
                "end_at": item.end_at.isoformat() if item.end_at else None,
                "next_run_at": (
                    item.next_run_at.isoformat() if item.next_run_at else None
                ),
            }
        except (KeyError, ValueError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    return router
