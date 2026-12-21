from dataclasses import dataclass, field


WEB_SEARCH_PROVIDERS = ("duckduckgo", "exa", "deepseek", "keenable", "firecrawl")
WEB_FETCH_PROVIDERS = ("direct", "deepseek")


@dataclass(frozen=True)
class WebSearchConfig:
    provider: str = WEB_SEARCH_PROVIDERS[0]
    api_key: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.provider not in WEB_SEARCH_PROVIDERS:
            raise ValueError(f"Unsupported web search provider: {self.provider}")


@dataclass(frozen=True)
class WebFetchConfig:
    provider: str = WEB_FETCH_PROVIDERS[0]
    api_key: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.provider not in WEB_FETCH_PROVIDERS:
            raise ValueError(f"Unsupported web fetch provider: {self.provider}")


@dataclass(frozen=True)
class ToolSettings:
    """Tool options resolved by the Runtime, shared by every Agent."""

    web_search: WebSearchConfig = field(default_factory=WebSearchConfig)
    web_fetch: WebFetchConfig = field(default_factory=WebFetchConfig)


TOOL_NAMES = (
    "read_file",
    "apply_patch",
    "edit_file",
    "write_file",
    "generate_image",
    "search_files",
    "search_history",
    "list_directory",
    "shell",
    "web_search",
    "web_fetch",
    "subagent",
    "job_control",
    "scheduled_task",
    "computer_screenshot",
    "computer_action",
)

# ``read_image``, ``analyze_image`` and ``read_skill`` are absent by design:
# they are derived from Runtime capabilities rather than configured. See
# ``agent_core.tools.selection``.

# A role runs inside a sub-agent, so it cannot delegate or manage parent jobs. Image
# generation is kept on the main Agent so generated media joins the visible
# parent conversation directly.
ROLE_TOOL_NAMES = tuple(
    name
    for name in TOOL_NAMES
    if name not in {
        "subagent",
        "job_control",
        "generate_image",
        "search_history",
        "computer_screenshot",
        "computer_action",
    }
)


@dataclass(frozen=True)
class ToolConfig:
    """Which tools an agent may call, in a fixed order.

    Tool schemas sit at the front of the prompt, so their order is part of
    the cache prefix. ``enabled`` is a tuple ordered by ``TOOL_NAMES``
    rather than a set, so the same config yields the same schema order in
    every process and the provider's prompt cache keeps hitting.
    """

    enabled: tuple[str, ...]

    def is_enabled(self, name: str) -> bool:
        return name in self.enabled


def load_tool_config(data: object, *, allowed: tuple[str, ...] = TOOL_NAMES) -> ToolConfig:
    if not isinstance(data, dict):
        raise ValueError("config field 'tools' must be an object")

    unknown_names = set(data) - set(allowed)
    if unknown_names:
        names = ", ".join(sorted(unknown_names))
        raise ValueError(f"unknown tool config field(s): {names}")

    enabled = []
    for name in allowed:
        value = data.get(name, False)
        if not isinstance(value, bool):
            raise ValueError(
                f"config field 'tools.{name}' must be a boolean"
            )
        if value:
            enabled.append(name)

    return ToolConfig(enabled=tuple(enabled))
