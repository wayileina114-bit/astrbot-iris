"""Injectable hook registry decoupling core companion modules from plugin desk/MRI internals.

Plugins (such as ``astrbot_plugin_cat_companion``) may register explicit hooks
here instead of core reaching into ``sys.modules`` directly. When no hook is
explicitly registered, a backward-compatible fallback checks whether the plugin
module is already loaded without triggering eager imports.
"""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

DeskDirectoryHook = Callable[[], str | Path]
LiveBusPublishHook = Callable[[str], None]
AutoPlaceDreamHook = Callable[..., Awaitable[Any]]
ReadRecentDeskClueRecordsHook = Callable[..., list[tuple[str, str]]]
AppendDeskArtworkHook = Callable[..., Awaitable[bool]]

_DESK_DIRECTORY_HOOK: DeskDirectoryHook | None = None
_LIVE_BUS_PUBLISH_HOOK: LiveBusPublishHook | None = None
_AUTO_PLACE_DREAM_HOOK: AutoPlaceDreamHook | None = None
_READ_RECENT_DESK_CLUE_RECORDS_HOOK: ReadRecentDeskClueRecordsHook | None = None
_APPEND_DESK_ARTWORK_HOOK: AppendDeskArtworkHook | None = None

_LEGACY_PLUGIN_MODULE = "data.plugins.astrbot_plugin_cat_companion.desk_mri_api"


def register_desk_mri_hooks(
    *,
    desk_directory: DeskDirectoryHook | None = None,
    live_bus_publish: LiveBusPublishHook | None = None,
    auto_place_dream: AutoPlaceDreamHook | None = None,
    read_recent_desk_clue_records: ReadRecentDeskClueRecordsHook | None = None,
    append_desk_artwork: AppendDeskArtworkHook | None = None,
) -> None:
    """Register optional plugin-owned desk/MRI callbacks."""
    global _DESK_DIRECTORY_HOOK, _LIVE_BUS_PUBLISH_HOOK, _AUTO_PLACE_DREAM_HOOK
    global _READ_RECENT_DESK_CLUE_RECORDS_HOOK, _APPEND_DESK_ARTWORK_HOOK
    if desk_directory is not None:
        _DESK_DIRECTORY_HOOK = desk_directory
    if live_bus_publish is not None:
        _LIVE_BUS_PUBLISH_HOOK = live_bus_publish
    if auto_place_dream is not None:
        _AUTO_PLACE_DREAM_HOOK = auto_place_dream
    if read_recent_desk_clue_records is not None:
        _READ_RECENT_DESK_CLUE_RECORDS_HOOK = read_recent_desk_clue_records
    if append_desk_artwork is not None:
        _APPEND_DESK_ARTWORK_HOOK = append_desk_artwork


def clear_desk_mri_hooks() -> None:
    """Reset all registered desk/MRI hooks (primarily for test isolation)."""
    global _DESK_DIRECTORY_HOOK, _LIVE_BUS_PUBLISH_HOOK, _AUTO_PLACE_DREAM_HOOK
    global _READ_RECENT_DESK_CLUE_RECORDS_HOOK, _APPEND_DESK_ARTWORK_HOOK
    _DESK_DIRECTORY_HOOK = None
    _LIVE_BUS_PUBLISH_HOOK = None
    _AUTO_PLACE_DREAM_HOOK = None
    _READ_RECENT_DESK_CLUE_RECORDS_HOOK = None
    _APPEND_DESK_ARTWORK_HOOK = None


def resolve_desk_directory() -> Path | None:
    """Return the active desk directory from registered hooks or loaded plugin fallback."""
    if _DESK_DIRECTORY_HOOK is not None:
        with suppress(Exception):
            raw = _DESK_DIRECTORY_HOOK()
            if raw is not None:
                return Path(raw)
    desk_mod = sys.modules.get(_LEGACY_PLUGIN_MODULE)
    if desk_mod is not None and callable(getattr(desk_mod, "_desk_directory", None)):
        with suppress(Exception):
            raw = desk_mod._desk_directory()
            if raw is not None:
                return Path(raw)
    return None


def publish_desk_mri_events(*topics: str) -> bool:
    """Publish live desk/MRI UI refresh topics via registered hook or loaded plugin fallback."""
    if _LIVE_BUS_PUBLISH_HOOK is not None:
        for topic in topics:
            with suppress(Exception):
                _LIVE_BUS_PUBLISH_HOOK(topic)
        return True
    api_mod = sys.modules.get(_LEGACY_PLUGIN_MODULE)
    bus = getattr(api_mod, "_LIVE_BUS", None) if api_mod is not None else None
    if bus is not None and callable(getattr(bus, "publish", None)):
        for topic in topics:
            with suppress(Exception):
                bus.publish(topic)
        return True
    return False


async def invoke_auto_place_dream_on_desk(
    store: Any,
    persona_id: str,
    dream: Mapping[str, Any],
    *,
    directory: Path | None = None,
) -> bool:
    """Invoke the dream desk-placement hook or loaded plugin fallback."""
    if _AUTO_PLACE_DREAM_HOOK is not None:
        await _AUTO_PLACE_DREAM_HOOK(store, persona_id, dream, directory=directory)
        return True
    api_mod = sys.modules.get(_LEGACY_PLUGIN_MODULE)
    auto_place = (
        getattr(api_mod, "auto_place_dream_on_desk", None)
        if api_mod is not None
        else None
    )
    if callable(auto_place):
        await auto_place(store, persona_id, dream, directory=directory)
        return True
    return False


def read_recent_desk_clue_records(
    path: str | Path,
    **kwargs: Any,
) -> list[tuple[str, str]]:
    """Read recent desk clue records via registered hook or loaded plugin fallback."""
    if _READ_RECENT_DESK_CLUE_RECORDS_HOOK is not None:
        return _READ_RECENT_DESK_CLUE_RECORDS_HOOK(path, **kwargs)
    api_mod = sys.modules.get(_LEGACY_PLUGIN_MODULE)
    reader = (
        getattr(api_mod, "read_recent_desk_clue_records", None)
        if api_mod is not None
        else None
    )
    if callable(reader):
        return reader(path, **kwargs)
    return []


async def append_desk_artwork(
    context: Any,
    **kwargs: Any,
) -> bool:
    """Append companion artwork to the desk via registered hook or loaded plugin fallback."""
    if _APPEND_DESK_ARTWORK_HOOK is not None:
        return bool(await _APPEND_DESK_ARTWORK_HOOK(context, **kwargs))
    api_mod = sys.modules.get(_LEGACY_PLUGIN_MODULE)
    appender = (
        getattr(api_mod, "append_desk_artwork", None)
        if api_mod is not None
        else None
    )
    if callable(appender):
        return bool(await appender(context, **kwargs))
    return False
