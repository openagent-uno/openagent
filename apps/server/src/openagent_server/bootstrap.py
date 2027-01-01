"""Explicit standalone assembly before the shared engine starts.

Library import and Agent construction never seed product capabilities, create
standalone identities, download voice models or replace caller-owned pools.
This module is called only by the standalone server's start operation.
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import os
import shutil
import sys
from pathlib import Path
from typing import Any


async def prepare_agent(agent: Any, config: dict[str, Any]) -> None:
    from openagent_dashboards.migration import ensure_custom_views_storage
    from openagent_core.mcp.pool import MCPPool
    from openagent_server import __version__

    db = agent.memory_db
    if db is None:
        return

    async def dashboard_migration(connection: Any) -> None:
        await ensure_custom_views_storage(connection, app_version=__version__)

    db.add_migration(dashboard_migration)
    await db.connect()
    # The disposable E2E fixture still exercises migrations and authentication,
    # but must not spawn MCPs or initialize a provider runtime.
    if config.get("_local_e2e") is True:
        return
    await ensure_server_computer_rows(db, config)
    await ensure_media_generation_row(db)
    # Optional OpenAgent modules own their native capabilities. The engine pool
    # contains only the uniform discovery gateway; the MCP module builds and
    # owns protocol connections from the persisted external-server catalog.
    pool = MCPPool.from_config([{"builtin": "tool-search"}], include_defaults=False)
    pool.configure_discovery(discovery_presentation(config))
    agent.set_capability_pool(pool)
    await agent.load_model_catalog()


def discovery_presentation(config: dict) -> Any:
    """The model-facing discovery presentation this server opts into.

    Named calls for every authorized tool are on by default: a source and tool
    name resolve through the same authorized catalog as a discovered
    ``tool_ref`` and, unlike a reference, survive reconnects and restarts.
    ``tool_search.named_calls: listed`` in the agent config turns them off;
    ``tool_search.hot_tools`` replaces the tools shown ready to call.
    """
    from openagent_core import DiscoveryPresentation

    section = config.get("tool_search") or {}
    if not isinstance(section, dict):
        raise ValueError("tool_search must be a mapping")
    named_calls = section.get("named_calls", "authorized")
    hot = section.get("hot_tools", DEFAULT_HOT_TOOLS if named_calls == "authorized" else ())
    if not isinstance(hot, (list, tuple)):
        raise ValueError("tool_search.hot_tools must be a list of [source, tool] pairs")
    return DiscoveryPresentation(named_calls=named_calls,
                                 hot_tools=tuple(tuple(pair) for pair in hot))


# Tools most turns need, shown ready to call by name in <capabilities> when
# the turn may use them (memory, files, schedules, the agent's own shell).
DEFAULT_HOT_TOOLS = (
    ("vault-gate", "vault_search"),
    ("vault", "vault_read_note"),
    ("vault", "vault_patch_note"),
    ("vault", "vault_write_note"),
    ("schedules", "list_scheduled_tasks"),
    ("attachments", "send_file_to_user"),
    ("shell", "shell_shell_exec"),
)


def start_turn_warmup(agent: Any, config: dict[str, Any]) -> set[asyncio.Task]:
    """Pay the first turn's imports and tokenizer load before a chat arrives.

    Returns the product-owned task so shutdown can drain it. ``warmup.first_turn:
    false`` in the agent config leaves the first turn to pay for them.
    """
    if config.get("_local_e2e") is True:
        return set()
    settings = config.get("warmup") or {}
    if not isinstance(settings, dict) or settings.get("first_turn", True) is False:
        return set()

    async def warm() -> None:
        from openagent_core.core.logging import elog
        try:
            from openagent_core.warmup import warm_first_turn
        except ImportError:  # an engine release without the warm-up
            return
        try:
            await warm_first_turn(agent)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            elog("warmup.first_turn_error", level="warning", error=type(exc).__name__)

    return {asyncio.create_task(warm(), name="product-first-turn-warmup")}


def start_voice_warmups(config: dict[str, Any], *, after: set[asyncio.Task] | None = None) -> set[asyncio.Task]:
    """Return product-owned background tasks so shutdown can drain them.

    Voice models load after the tasks in ``after``: a chat is more likely to
    arrive first than a voice note, and both warm-ups import large trees.
    """
    if config.get("_local_e2e") is True:
        return set()
    settings = config.get("voice") or {}
    if settings.get("prefetch", True) is False:
        return set()
    earlier = set(after or ())

    async def whisper() -> None:
        # Optional voice modules can cold-import large provider/schema trees.
        # to_thread carries this task's runtime ContextVars without blocking
        # gateway HTTP; the async loader and its locks stay on this loop.
        voice = await asyncio.to_thread(importlib.import_module, "openagent_core.voice.voice")
        try:
            # The loader otherwise imports this optional native package before
            # its first await. Warm its import here, leaving model loading to
            # the original coroutine (including its absent-package fallback).
            await asyncio.to_thread(importlib.import_module, "faster_whisper")
        except ImportError:
            pass
        await voice._load_local_model()

    async def piper() -> None:
        tts_local = await asyncio.to_thread(importlib.import_module, "openagent_core.voice.tts_local")
        # is_available imports optional piper/ONNX code too; voice-name
        # selection is only a ContextVar/config lookup and stays on this loop.
        if await asyncio.to_thread(tts_local.is_available):
            await tts_local._load_voice(tts_local._resolve_voice_name(None))

    async def guarded(name: str, operation: Any) -> None:
        from openagent_core.core.logging import elog
        try:
            if earlier:
                await asyncio.wait(earlier)
            await operation()
            elog(f"{name}.prefetch_done")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            elog(f"{name}.prefetch_error", level="warning", error=type(exc).__name__)

    return {asyncio.create_task(guarded(name, operation), name=f"product-{name}-warmup")
            for name, operation in (("whisper", whisper), ("piper", piper))}


async def start_stream(session: Any, gateway: Any) -> None:
    """Select standalone voice adapters for a multimodal gateway session."""
    from openagent_core.audio_stream import VoiceSTT, VoiceTTS
    from openagent_server.audio_service import service_for_gateway
    voice = service_for_gateway(gateway)
    async def stt(_db): return VoiceSTT(voice)
    async def tts(_db): return VoiceTTS(voice)
    runtime_service = getattr(gateway, 'runtime_service', None)
    connectors = getattr(runtime_service, 'official_connectors', None)
    processor = getattr(connectors, 'privacy_processor', None)
    if processor is not None:
        processor.register_stream(session)
        # This opt-in cohort qualifies text delivery. Do not synthesize a
        # second, untracked audio copy of protected context.
        await session.start(stt_factory=stt, tts_factory=None)
    else:
        await session.start(stt_factory=stt, tts_factory=tts)


_SERVER_HOST_DEFAULTS = frozenset({"filesystem", "editor", "shell"})
_SERVER_COMPUTER_TOOLS = frozenset({"computer-control", "agent-in-chrome"})
_WEB_SEARCH_RUNTIME_ENV = frozenset({
    "BROWSER_HEADLESS",
    "BROWSER_TYPES",
    "DEBUG_BING_SEARCH",
    "DEBUG_BROWSER_LIFECYCLE",
    "ENABLE_RELEVANCE_CHECKING",
    "FORCE_MULTI_ENGINE_SEARCH",
    "MAX_BROWSERS",
    "RELEVANCE_THRESHOLD",
})


def _server_host_selection(config: dict[str, Any]) -> frozenset[str]:
    settings = config.get("server_host_tools", {})
    if settings is False:
        return frozenset()
    if settings is None:
        settings = {}
    if not isinstance(settings, dict):
        raise ValueError("server_host_tools must be an object or false")
    if settings.get("enabled", True) is False:
        return frozenset()
    selected = settings.get("tools", sorted(_SERVER_HOST_DEFAULTS))
    if not isinstance(selected, (list, tuple, set, frozenset)):
        raise ValueError("server_host_tools.tools must be a list")
    names = frozenset(str(item).strip() for item in selected)
    unknown = names - _SERVER_HOST_DEFAULTS - _SERVER_COMPUTER_TOOLS
    if unknown:
        raise ValueError(f"unsupported server host tools: {', '.join(sorted(unknown))}")
    return names


async def ensure_media_generation_row(db: Any) -> None:
    """Compose Core's default media tool without replacing operator decisions."""
    if any(row["name"] == "media-gen" or row.get("builtin_name") == "media-gen"
           for row in await db.list_mcps()):
        return
    await db.upsert_mcp("media-gen", kind="default", builtin_name="media-gen",
                        enabled=True, source="standalone-media-generation")


async def ensure_server_computer_rows(db: Any, config: dict[str, Any]) -> None:
    """Register the selected product-owned host tools without changing existing rows.

    ``standalone_spec_resolver`` only resolves a server host tool that has a
    catalog row. The workspace tools (filesystem, editor, shell) are selected
    by default, so a fresh database must receive their rows too; otherwise a
    new installation starts with no tools on its own computer while migrated
    installations keep the rows their earlier versions seeded. Existing rows,
    including disabled ones and historical shapes of the workspace tools, are
    left untouched. The opt-in computer tools keep their reserved-name check.
    """
    selected = _server_host_selection(config)
    if not selected:
        return
    existing = {row["name"]: row for row in await db.list_mcps()}
    for name in sorted(selected):
        row = existing.get(name)
        if row is not None:
            if name in _SERVER_COMPUTER_TOOLS and (
                row.get("kind") != "default" or row.get("builtin_name") != name
            ):
                raise ValueError(f"{name} is reserved for the server host capability")
            continue
        await db.upsert_mcp(name, kind="default", builtin_name=name,
                            enabled=True, source="standalone-server-host")


def standalone_spec_resolver(config, *, environment=None):
    """Trusted product composition; persisted row fields cannot replace modules."""
    from openagent_core.mcp.builtins import BUILTIN_MCP_SPECS, resolve_builtin_entry
    product = {"agent-manager": "openagent_product_config.tools.agent_manager.adapters",
               "agent-federation": "openagent_mcp.federation.adapters",
               "messaging": "openagent_server.messaging_tools.adapters"}
    # These server-owned sources use the agent host. They never grant access to
    # an App/CLI device, whose contextual capability has a separate ToolRef.
    client_only = frozenset({"ui-manager"})
    server_host_tools = _SERVER_HOST_DEFAULTS | _SERVER_COMPUTER_TOOLS
    module_native = frozenset({
        "tool-search", "vault", "vault-gate", "attachments", "logs",
        "memory-search", "scheduler", "mcp-manager", "model-manager",
        "workflow-manager", "events-manager", "budget-manager", "skills",
        "skill-data", "delegation", "ptc", "connector-attachments",
    })

    selected_tools = _server_host_selection(config)

    def server_tool_environment() -> dict[str, str]:
        """Pass runtime policy and ordinary process settings, never secrets."""
        source = dict(environment or os.environ)
        exact = {
            "HOME", "LANG", "LC_ALL", "LOGNAME", "PATH", "SHELL", "TMPDIR",
            "USER", "OPENAGENT_MAX_TOOL_RESULT_CHARS",
            "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR",
            "DBUS_SESSION_BUS_ADDRESS", "OPENAGENT_CHROME_BINARY",
        }
        prefixes = (
            "LC_", "OPENAGENT_SAFETY_", "OPENAGENT_SANDBOX_",
            "OPENAGENT_TOOL_OFFLOAD_",
        )
        safe = {
            str(key): str(value)
            for key, value in source.items()
            if key in exact or any(str(key).startswith(prefix) for prefix in prefixes)
        }
        safe["PYTHONIOENCODING"] = "utf-8"
        safe["PYTHONUNBUFFERED"] = "1"
        return safe

    def resolve(row, db_path):
        name = row['name']
        if (
            name == "web-search"
            and row.get("kind") in {"default", "builtin"}
            and row.get("builtin_name") == "web-search"
        ):
            # Core no longer vendors this browser-backed server.  Older agents
            # nevertheless have a managed default row for it in their durable
            # catalog.  Resolve that exact legacy row to the independently
            # installed openagent-tools package, while leaving fresh installs
            # and user-owned custom rows explicit as required by the product
            # boundary.
            source = dict(environment or os.environ)
            configured = source.get("OPENAGENT_WEB_SEARCH_MCP_COMMAND", "").strip()
            executable = shutil.which(
                configured or "openagent-web-search-mcp",
                path=source.get("PATH"),
            )
            if executable is None:
                raise RuntimeError(
                    "web-search is enabled but openagent-web-search-mcp is not installed; "
                    "install the independent openagent-tools package or disable the row"
                )
            env = server_tool_environment()
            env.update({
                key: source[key]
                for key in _WEB_SEARCH_RUNTIME_ENV
                if key in source
            })
            workspace = Path(db_path).resolve().parent if db_path else Path.cwd().resolve()
            return {
                "name": name,
                "command": [executable],
                "env": env,
                "_cwd": str(workspace),
            }
        if name in server_host_tools:
            if name not in selected_tools:
                return False
            if name in _SERVER_COMPUTER_TOOLS and (
                row.get("kind") != "default" or row.get("builtin_name") != name
            ):
                return False
            workspace = Path(db_path).resolve().parent if db_path else Path.cwd().resolve()
            if name in _SERVER_COMPUTER_TOOLS:
                from openagent_host_tools.sidecars import discover_sidecars
                candidate = next(item for item in discover_sidecars() if item.name == name)
                if candidate.command is None and name == "agent-in-chrome":
                    # Python wheel installs keep the versioned JS source under
                    # openagent-device-tools, outside the client bundle layout.
                    from openagent_device_tools.sources import sidecar_source
                    script = sidecar_source(name) / "host" / "mcp-server.js"
                    node = shutil.which("node", path=(environment or os.environ).get("PATH"))
                    if node and script.is_file() and (script.parent / "node_modules").is_dir():
                        command = [node, str(script)]
                    else:
                        command = None
                else:
                    command = list(candidate.command) if candidate.command else None
                # discover_sidecars() reads the operator's command from the process
                # environment, so look for it in the same place.
                if name == "computer-control" and not os.environ.get("OPENAGENT_COMPUTER_CONTROL_COMMAND"):
                    from openagent_device_tools.media import native_desktop_command
                    qualified = native_desktop_command()
                    if qualified:
                        command = list(qualified)
                if command is None:
                    raise RuntimeError(f"{name} is enabled but unavailable: {candidate.reason}")
                env = server_tool_environment()
                if name == "agent-in-chrome":
                    settings = config.get("server_host_tools") or {}
                    browser = settings.get("browser") or {}
                    if not isinstance(browser, dict):
                        raise ValueError("server_host_tools.browser must be an object")
                    port = browser.get("cdp_port")
                    if port is None:
                        port = 20000 + int(hashlib.sha256(str(workspace).encode()).hexdigest()[:8], 16) % 30000
                    port = int(port)
                    if not 1024 <= port <= 65535:
                        raise ValueError("server_host_tools.browser.cdp_port is out of range")
                    profile = Path(browser.get("profile_dir") or workspace / "agent-in-chrome" / "server-profile").expanduser().resolve()
                    env.update(OPENAGENT_CHROME_CDP_PORT=str(port),
                               OPENAGENT_CHROME_PROFILE_DIR=str(profile),
                               OPENAGENT_BROWSER_LOCATION="server")
                    if browser.get("external_supervisor") is True:
                        env["OPENAGENT_BROWSER_EXTERNAL"] = "1"
                    if browser.get("chrome_binary"):
                        env["OPENAGENT_CHROME_BINARY"] = str(Path(browser["chrome_binary"]).expanduser().resolve())
                    if browser.get("exclusive_profile") is True:
                        # The host guarantees one writer for profile_dir (e.g. one job per volume).
                        env["OPENAGENT_CHROME_PROFILE_EXCLUSIVE"] = "1"
                    proxy = browser.get("proxy")
                    if proxy is not None:
                        if not isinstance(proxy, str) or not proxy.strip() or any(c.isspace() for c in proxy.strip()):
                            raise ValueError("server_host_tools.browser.proxy must be a Chrome --proxy-server value")
                        env["OPENAGENT_CHROME_PROXY"] = proxy.strip()
                return {"name": name, "command": command,
                        "env": env, "_cwd": str(workspace)}
            return {
                "name": name,
                "command": [
                    sys.executable, "-m", "openagent_host_tools.mcp_server", name,
                ],
                "env": server_tool_environment(),
                "_cwd": str(workspace),
            }
        if name in client_only or name in module_native:
            return False
        if name in product:
            resolved = dict(name=name,in_process=True,adapter_module=product[name],
                            runtime_toolkit_factory="build_runtime_toolkit")
            if name == "messaging":
                resolved["env"] = dict(environment or {})
            return resolved
        if name in BUILTIN_MCP_SPECS:
            # Environment comes from the product's explicit module config,
            # never an arbitrary API-provided PYTHONPATH/argv override.
            env = {**(environment or {}), "OPENAGENT_DB_PATH": str(db_path)}
            configured = (config.get("module_environment") or {}).get(name) or {}
            env.update({str(key):str(value) for key,value in configured.items()})
            return resolve_builtin_entry(name, env=env)
        return None
    return resolve
