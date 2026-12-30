"""Plugin package discovery and component routing for Bridge assembly."""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import yaml

from agent_core import (
    McpServerConfig,
    McpConfig,
    merge_mcp_servers,
    SkillLocation,
    load_mcp_server_map,
    namespace_mcp_servers,
)
from agent_core.path_utils import relative_to_root
from agent_core.tools import ROLE_TOOL_NAMES, ToolDefinition
from agent_core.tools.base import namespaced_tool_name
from agent_core.tools.command import CommandTool
from agent_core.hooks import HOOK_EVENTS, HookDefinition
from agent_core.execution.authority import ExecutionScope
from agent_core.execution.process import DEFAULT_COMMAND_TIMEOUT_SECONDS, MAX_COMMAND_TIMEOUT_SECONDS
from agent_core.execution.router import DeclaredCommand


_PLUGIN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_DYNAMIC_TOOL_REFERENCE = re.compile(r"(?:mcp|plugin)__[A-Za-z0-9_-]+__[A-Za-z0-9_-]+")
_COMMAND_FIELDS = {"command", "args", "scope", "timeout_seconds"}
_COMPONENT_KINDS = ("skills", "mcp", "agents", "hooks")
_AGENT_FRONTMATTER = re.compile(
    r"\A---[ \t]*\r?\n(?P<metadata>.*?)\r?\n---[ \t]*(?:\r?\n|\Z)",
    re.DOTALL,
)


@dataclass(frozen=True)
class PluginComponents:
    """Skill, MCP, Agent, and Hook references routed to Runtime subsystems."""

    skills: tuple[Path, ...] = ()
    mcp: tuple[Path, ...] = ()
    agents: tuple[Path, ...] = ()
    hooks: tuple[Path, ...] = ()


@dataclass(frozen=True)
class PluginDescriptor:
    """Declarative metadata for one Nosis capability package."""

    name: str
    root: Path
    enabled: bool = True
    version: str | None = None
    description: str | None = None
    capabilities: tuple[str, ...] = ()
    components: PluginComponents = field(default_factory=PluginComponents)
    tools: tuple[CommandTool, ...] = ()


@dataclass(frozen=True)
class PluginAgent:
    """A plugin-provided sub-agent role before Runtime assembly."""

    name: str
    description: str
    instructions: str
    tools: tuple[str, ...] | None
    model: str | None
    source: Path


class PluginLoader:
    """Parse one ``plugin.json`` without initializing runtime components."""

    def load(self, manifest_path: Path) -> PluginDescriptor:
        manifest = manifest_path.resolve()
        try:
            with manifest.open(encoding="utf-8") as file:
                data = json.load(file)
        except json.JSONDecodeError as error:
            raise ValueError(f"invalid JSON in {manifest}: {error}") from error
        if not isinstance(data, dict):
            raise ValueError(f"plugin manifest must be an object: {manifest}")

        _reject_unknown(
            data,
            {
                "name",
                "version",
                "description",
                "enabled",
                "capabilities",
                "components",
                "tools",
            },
            "plugin",
        )
        name = _required_string(data, "name", "plugin")
        if not _PLUGIN_NAME.fullmatch(name):
            raise ValueError(
                "plugin name may contain only letters, numbers, '.', '_', "
                "and '-', and must start with a letter or number"
            )
        enabled = data.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("plugin field 'enabled' must be a boolean")

        root = manifest.parent
        component_data = data.get("components", {})
        if not isinstance(component_data, dict):
            raise ValueError("plugin field 'components' must be an object")
        _reject_unknown(component_data, set(_COMPONENT_KINDS), "components")
        components = PluginComponents(
            skills=_component_paths(component_data, "skills", root),
            mcp=_component_paths(component_data, "mcp", root),
            agents=_component_paths(component_data, "agents", root),
            hooks=_component_paths(component_data, "hooks", root),
        )
        return PluginDescriptor(
            name=name,
            root=root,
            enabled=enabled,
            version=_optional_string(data, "version", "plugin"),
            description=_optional_string(data, "description", "plugin"),
            capabilities=_string_tuple(data, "capabilities", "plugin"),
            components=components,
            tools=_load_tools(data.get("tools", []), name, root),
        )


@dataclass(frozen=True)
class PluginSkillSource:
    """Expose an enabled plugin's declared Skill directories to Core."""

    plugin: PluginDescriptor

    def skill_locations(self) -> Iterable[SkillLocation]:
        locations = []
        for root in self.plugin.components.skills:
            if not root.is_dir():
                continue
            locations.extend(
                SkillLocation(child / "SKILL.md", self.plugin.name)
                for child in sorted(root.iterdir(), key=lambda path: path.name)
                if child.is_dir() and (child / "SKILL.md").is_file()
            )
        return tuple(locations)


class PluginManager:
    """Discover plugin packages and route enabled components to subsystems."""

    def __init__(
        self,
        plugins: Iterable[PluginDescriptor] = (),
        warnings: Iterable[str] = (),
    ) -> None:
        self._plugins = tuple(plugins)
        self._warnings = tuple(warnings)

    @classmethod
    def discover(cls, directory: Path) -> "PluginManager":
        root = directory.expanduser().resolve()
        if not root.is_dir():
            return cls()

        loader = PluginLoader()
        plugins: dict[str, PluginDescriptor] = {}
        warnings = []
        for child in sorted(root.iterdir(), key=lambda path: path.name):
            manifest = child / "plugin.json"
            if not child.is_dir() or not manifest.is_file():
                continue
            try:
                plugin = loader.load(manifest)
            except (OSError, ValueError) as error:
                warnings.append(f"Skipping plugin at '{manifest}': {error}")
                continue
            existing = plugins.get(plugin.name)
            if existing is not None:
                warnings.append(
                    f"Skipping duplicate plugin '{plugin.name}' at "
                    f"'{plugin.root}'; already discovered at '{existing.root}'"
                )
                continue
            plugins[plugin.name] = plugin
        for plugin in plugins.values():
            if not plugin.enabled:
                continue
            for path in plugin.components.skills:
                if not path.is_dir():
                    warnings.append(
                        f"Skipping Skill component for plugin "
                        f"'{plugin.name}' at '{path}': directory does not exist"
                    )
        return cls(plugins.values(), warnings)

    @property
    def plugins(self) -> tuple[PluginDescriptor, ...]:
        return self._plugins

    @property
    def enabled_plugins(self) -> tuple[PluginDescriptor, ...]:
        return tuple(plugin for plugin in self._plugins if plugin.enabled)

    @property
    def warnings(self) -> tuple[str, ...]:
        return self._warnings

    def skill_sources(self) -> tuple[PluginSkillSource, ...]:
        return tuple(PluginSkillSource(plugin) for plugin in self.enabled_plugins)

    def load_tools(self) -> tuple[tuple[CommandTool, ...], tuple[str, ...]]:
        declarations: dict[str, list[tuple[Path, CommandTool]]] = {}
        for plugin in self.enabled_plugins:
            for tool in plugin.tools:
                declarations.setdefault(tool.name, []).append((plugin.root / "plugin.json", tool))
        tools = []
        warnings = []
        for name, entries in sorted(declarations.items()):
            if len(entries) > 1:
                warnings.append(
                    f"Skipping ambiguous plugin tool '{name}' declared in "
                    + ", ".join(str(path) for path, _ in entries)
                )
                continue
            tools.append(entries[0][1])
        return tuple(tools), tuple(warnings)

    def mcp_config(self, configured: McpConfig) -> tuple[McpConfig, tuple[str, ...]]:
        servers, warnings = self.load_mcp_servers() if configured.enabled else ((), ())
        return McpConfig(
            enabled=configured.enabled,
            servers=merge_mcp_servers((configured.servers, servers)),
        ), warnings

    def load_mcp_servers(
        self,
    ) -> tuple[tuple[McpServerConfig, ...], tuple[str, ...]]:
        """Load enabled MCP component references through the MCP subsystem."""
        servers: dict[str, McpServerConfig] = {}
        sources: dict[str, Path] = {}
        warnings = []
        for plugin in self.enabled_plugins:
            for path in plugin.components.mcp:
                try:
                    with path.open(encoding="utf-8") as file:
                        data = json.load(file)
                    loaded = load_mcp_server_map(data)
                except (OSError, ValueError) as error:
                    warnings.append(
                        f"Skipping MCP component for plugin '{plugin.name}' "
                        f"at '{path}': {error}"
                    )
                    continue
                for server in namespace_mcp_servers(
                    loaded, plugin.name, base_directory=plugin.root,
                ):
                    if server.identifier in servers:
                        warnings.append(
                            f"Skipping duplicate MCP server '{server.identifier}' "
                            f"at '{path}'; already loaded from "
                            f"'{sources[server.identifier]}'"
                        )
                        continue
                    servers[server.identifier] = server
                    sources[server.identifier] = path
        return tuple(servers.values()), tuple(warnings)

    def load_hooks(self) -> tuple[tuple[HookDefinition, ...], tuple[str, ...]]:
        hooks: dict[str, HookDefinition] = {}
        warnings = []
        for plugin in self.enabled_plugins:
            for path in plugin.components.hooks:
                try:
                    loaded = _load_hooks(path, plugin)
                except (OSError, ValueError) as error:
                    warnings.append(f"Skipping Hook component for plugin '{plugin.name}' at '{path}': {error}")
                    continue
                for hook in loaded:
                    if hook.name in hooks:
                        warnings.append(f"Skipping duplicate Hook '{hook.name}' at '{path}'; already loaded from '{hooks[hook.name].source}'")
                        continue
                    hooks[hook.name] = hook
        return tuple(hooks.values()), tuple(warnings)

    def load_agents(
        self,
    ) -> tuple[tuple[PluginAgent, ...], tuple[str, ...]]:
        """Load enabled Agent components as namespaced sub-agent roles."""
        agents: dict[str, PluginAgent] = {}
        warnings = []
        for plugin in self.enabled_plugins:
            for path in plugin.components.agents:
                try:
                    agent = _load_plugin_agent(path, plugin.name)
                except (OSError, ValueError, yaml.YAMLError) as error:
                    warnings.append(
                        f"Skipping Agent component for plugin '{plugin.name}' "
                        f"at '{path}': {error}"
                    )
                    continue
                existing = agents.get(agent.name)
                if existing is not None:
                    warnings.append(
                        f"Skipping duplicate Agent '{agent.name}' at "
                        f"'{path}'; already loaded from '{existing.source}'"
                    )
                    continue
                agents[agent.name] = agent
        return tuple(agents.values()), tuple(warnings)


def _parse_command(
    entry: dict, label: str, default_timeout: int,
) -> tuple[str, tuple[str, ...], ExecutionScope, int]:
    command = _required_string(entry, "command", label)
    args = entry.get("args", [])
    if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
        raise ValueError(f"{label} args must be an array of strings")
    scope = entry.get("scope", "workspace")
    if not isinstance(scope, str) or scope not in {"workspace", "host"}:
        raise ValueError(f"{label} scope must be workspace or host")
    timeout = entry.get("timeout_seconds", default_timeout)
    if type(timeout) is not int or not 1 <= timeout <= MAX_COMMAND_TIMEOUT_SECONDS:
        raise ValueError(f"{label} timeout_seconds must be between 1 and {MAX_COMMAND_TIMEOUT_SECONDS}")
    return command, tuple(args), ExecutionScope(scope), timeout


def _load_tools(entries: object, namespace: str, root: Path) -> tuple[CommandTool, ...]:
    if not isinstance(entries, list):
        raise ValueError("plugin field 'tools' must be an array")
    tools = {}
    for index, entry in enumerate(entries):
        label = f"tools[{index}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{label} must be an object")
        _reject_unknown(entry, {"name", "description", "parameters"} | _COMMAND_FIELDS, label)
        name = namespaced_tool_name("plugin", namespace, _required_string(entry, "name", label))
        if name in tools:
            raise ValueError(f"duplicate qualified tool name '{name}'")
        description = _required_string(entry, "description", label)
        parameters = entry.get("parameters")
        if not isinstance(parameters, dict) or parameters.get("type") != "object":
            raise ValueError(f"{label}.parameters must be an object schema with type 'object'")
        command, args, scope, timeout = _parse_command(entry, label, DEFAULT_COMMAND_TIMEOUT_SECONDS)
        argv = tuple(arg.replace("${PLUGIN_ROOT}", str(root)) for arg in (command, *args))
        tools[name] = CommandTool(
            ToolDefinition(name, description, parameters), DeclaredCommand(argv, scope),
            root=root, timeout_seconds=timeout,
        )
    return tuple(tools.values())


def _load_hooks(path: Path, plugin: PluginDescriptor) -> tuple[HookDefinition, ...]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("hook component must be an object")
    _reject_unknown(data, {"schema_version", "hooks"}, "hooks")
    if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise ValueError("hook schema_version must be 1")
    events = data.get("hooks")
    if not isinstance(events, dict):
        raise ValueError("hooks must be an event map")
    _reject_unknown(events, set(HOOK_EVENTS), "hooks.events")
    hooks = []
    names = set()
    for event, entries in events.items():
        if not isinstance(entries, list):
            raise ValueError(f"hook event '{event}' must be an array")
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("hook declaration must be an object")
            _reject_unknown(entry, {"name", "tools"} | _COMMAND_FIELDS, "hook")
            name = _required_string(entry, "name", "hook")
            if not _PLUGIN_NAME.fullmatch(name) or name in names:
                raise ValueError(f"invalid or duplicate hook name: {name}")
            names.add(name)
            command, args, scope, timeout = _parse_command(entry, "hook", 10)
            tools = _string_tuple(entry, "tools", "hook") if "tools" in entry else None
            if tools is not None and event not in {"PreToolUse", "PostToolUse"}:
                raise ValueError("tools matching is only supported for tool events")
            hooks.append(HookDefinition(
                name=f"{plugin.name}:{name}", event=event, command=command,
                args=args, tools=tools, root=plugin.root, source=path,
                scope=scope, timeout_seconds=timeout,
            ))
    return tuple(hooks)


def _load_plugin_agent(path: Path, plugin_name: str) -> PluginAgent:
    content = path.read_text(encoding="utf-8")
    match = _AGENT_FRONTMATTER.match(content)
    if match is None:
        raise ValueError("agent file must start with YAML frontmatter")
    metadata = yaml.safe_load(match.group("metadata"))
    if not isinstance(metadata, dict):
        raise ValueError("agent frontmatter must be an object")

    name = _agent_string(metadata, "name")
    if not _PLUGIN_NAME.fullmatch(name):
        raise ValueError(
            "agent name may contain only letters, numbers, '.', '_', and '-', "
            "and must start with a letter or number"
        )
    description = _agent_string(metadata, "description")
    instructions = content[match.end() :].strip()
    if not instructions:
        raise ValueError("agent Markdown body must not be empty")
    model = metadata.get("model")
    if model is not None:
        if not isinstance(model, str) or not model.strip():
            raise ValueError("agent field 'model' must be a non-empty string")
        model = model.strip()
    return PluginAgent(
        name=f"{plugin_name}:{name}",
        description=description,
        instructions=instructions,
        tools=_agent_tools(metadata),
        model=model,
        source=path,
    )


def _agent_string(metadata: dict[object, object], field: str) -> str:
    value = metadata.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"agent field '{field}' must be a non-empty string")
    return value.strip()


def _agent_tools(
    metadata: dict[object, object],
) -> tuple[str, ...] | None:
    if "tools" not in metadata:
        return None
    value = metadata["tools"]
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ValueError("agent field 'tools' must be an array of tool names")
    requested = tuple(item.strip() for item in value)
    if len(set(requested)) != len(requested):
        raise ValueError("agent field 'tools' cannot contain duplicates")
    unknown = {
        name for name in requested
        if name not in ROLE_TOOL_NAMES and not _DYNAMIC_TOOL_REFERENCE.fullmatch(name)
    }
    if unknown:
        names = ", ".join(sorted(unknown))
        raise ValueError(f"unknown agent tool(s): {names}")
    # Dynamic references are resolved against the fully assembled catalog.
    return (
        *(name for name in ROLE_TOOL_NAMES if name in requested),
        *(name for name in requested if name not in ROLE_TOOL_NAMES),
    )


def _component_paths(
    data: dict[str, object],
    field: str,
    root: Path,
) -> tuple[Path, ...]:
    references = _string_tuple(data, field, "components")
    paths = []
    for reference in references:
        relative = Path(reference)
        if relative.is_absolute():
            raise ValueError(
                f"plugin field 'components.{field}' must contain relative paths"
            )
        resolved = (root / relative).resolve()
        try:
            relative_to_root(resolved, root)
        except ValueError as error:
            raise ValueError(
                f"plugin field 'components.{field}' must stay inside the plugin"
            ) from error
        paths.append(resolved)
    return tuple(paths)


def _reject_unknown(
    data: dict[object, object], allowed: set[str], path: str
) -> None:
    unknown = set(data) - allowed
    if unknown:
        names = ", ".join(sorted(str(name) for name in unknown))
        raise ValueError(f"unknown plugin field(s) in '{path}': {names}")


def _required_string(
    data: dict[str, object], field: str, path: str
) -> str:
    value = _optional_string(data, field, path)
    if value is None:
        raise ValueError(
            f"plugin field '{path}.{field}' must be a non-empty string"
        )
    return value


def _optional_string(
    data: dict[str, object], field: str, path: str
) -> str | None:
    value = data.get(field)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            f"plugin field '{path}.{field}' must be a non-empty string"
        )
    return value.strip()


def _string_tuple(
    data: dict[str, object], field: str, path: str
) -> tuple[str, ...]:
    value = data.get(field, [])
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ValueError(
            f"plugin field '{path}.{field}' must be an array of non-empty strings"
        )
    values = tuple(item.strip() for item in value)
    if len(set(values)) != len(values):
        raise ValueError(
            f"plugin field '{path}.{field}' cannot contain duplicates"
        )
    return values
