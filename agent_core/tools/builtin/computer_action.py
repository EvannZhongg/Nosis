"""Perform a controlled computer action and return the new screen."""

from ...execution.authority import ExecutionScope
from ..base import JSONValue, Tool, ToolDefinition, ToolOutput
from ..context import ToolCapabilityFacts, ToolExecutionContext
from ._desktop import WINDOW_PARAMETER, desktop_output


_ACTIONS = (
    "open_app", "open_url", "click", "move", "drag", "mouse_down", "mouse_up",
    "type", "key", "hotkey", "scroll", "wait",
)


class ComputerActionTool(Tool):
    name = "computer_action"

    def available(self, facts: ToolCapabilityFacts) -> bool:
        return (
            facts.computer and facts.vision == "native" and facts.authority.allows(ExecutionScope.HOST)
        )

    def definition(self, facts: ToolCapabilityFacts) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=(
                "Operate the visible desktop. By default the result includes a new "
                "screenshot. Coordinates are zero-based original-image pixels. "
                "Use open_app with app or open_url with url to launch directly on the full desktop. "
                "A red crosshair marks the pointer target (drag endpoint) in the returned image. "
                "observation_diff compares the supplied observation to the pre-action screen. "
                "screen_diff compares pre- and post-action screens. Both are fractions of changed "
                "preview pixels (0–1, null when unavailable), excluding the crosshair. "
                "Verify visually. If the screen is unchanged or loading, wait and inspect "
                "before repeating input. Re-observe after an observation_error "
                "because the input may already have been sent. Mouse buttons held by "
                "the tool are released at the end of the turn. A display layout, "
                "resolution, or scale change requires a fresh desktop runtime."
                + (
                    " With window, pass the latest observation path for that window. "
                    "Coordinates are relative to the crop's top-left corner. Input is "
                    "rejected if the window moved or if the point/foreground check "
                    "finds a different window. Window checks are sampled, and the "
                    "result reports window_at_point, foreground_before, and foreground_after "
                    "where applicable. Window-scoped scrolling requires the target to be in the foreground."
                    if facts.computer_windows else ""
                )
            ),
            parameters={
                "type": "object",
                "properties": {
                    **({"window": WINDOW_PARAMETER} if facts.computer_windows else {}),
                    "observation": {
                        "type": "string",
                        "minLength": 1,
                        "description": "Path of the most recent screenshot used as the coordinate reference.",
                    },
                    "screenshot": {
                        "type": "boolean",
                        "default": True,
                        "description": "Capture and attach the screen after the action.",
                    },
                    "action": {
                        "type": "string",
                        "enum": list(_ACTIONS),
                        "description": (
                            "Coordinate actions require x and y. Drag additionally "
                            "requires to_x and to_y. Scroll additionally requires a "
                            "non-zero amount. Mouse up releases a button held by this tool. "
                            "Wait optionally accepts seconds."
                        ),
                    },
                    "app": {
                        "type": "string",
                        "minLength": 1,
                        "description": (
                            "Exact installed app display name on Windows or macOS, or an executable "
                            "name on PATH on Windows or Linux. No paths, arguments or window."
                        ),
                    },
                    "url": {
                        "type": "string",
                        "minLength": 1,
                        "description": "HTTP(S) URL for open_url in the default browser. Defaults to HTTPS. Omit window.",
                    },
                    "settle_ms": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 3000,
                        "description": (
                            "Delay before the new screenshot in milliseconds. Defaults to 400 for "
                            "launches and 250 otherwise. Skipped for wait or screenshot=false."
                        ),
                    },
                    "x": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "X coordinate in the latest screenshot.",
                    },
                    "y": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Y coordinate in the latest screenshot.",
                    },
                    "to_x": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Drag destination X coordinate.",
                    },
                    "to_y": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Drag destination Y coordinate.",
                    },
                    "button": {"type": "string", "enum": ["left", "middle", "right"]},
                    "clicks": {"type": "integer", "minimum": 1, "maximum": 3},
                    "duration": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 10,
                        "description": "Movement or drag duration in seconds.",
                    },
                    "text": {"type": "string"},
                    "key": {
                        "type": "string",
                        "description": (
                            "A key name supported on the current platform, "
                            "such as enter, esc, or tab."
                        ),
                    },
                    "keys": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "description": (
                            "Key names for a hotkey; Control and Ctrl are "
                            "accepted aliases for ctrl. Use command on macOS and ctrl "
                            "on Windows or Linux."
                        ),
                    },
                    "amount": {
                        "type": "integer",
                        "minimum": -20,
                        "maximum": 20,
                        "description": (
                            "Non-zero logical wheel detents; positive scrolls up and "
                            "negative scrolls down. Scroll requires x and y so the "
                            "target is independent of prior pointer state."
                        ),
                    },
                    "seconds": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "maximum": 10,
                        "description": "Wait duration; defaults to one second.",
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        )

    def execute(self, arguments: dict[str, JSONValue], context: ToolExecutionContext) -> ToolOutput:
        computer = context.services.computer
        if computer is None:
            raise ValueError("computer control is unavailable")
        action = arguments.get("action")
        if not isinstance(action, str) or action not in _ACTIONS:
            raise ValueError("computer_action requires a supported action")
        return desktop_output(computer(arguments), context, action=action)
