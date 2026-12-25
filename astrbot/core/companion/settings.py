"""Views of original host feature settings; this module owns no file or database."""

from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy import select

from astrbot.core.db.po import Preference


def capability_enabled(configuration, namespace, default=True):
    """Read one live nested original activation flag without caching permission.

    Args:
        configuration: Current original host-owned companion configuration mapping.
        namespace: Dot-separated capability namespace used by the PC schema.
        default: Legacy behavior when no unified activation mapping exists yet.

    Returns:
        The current strict boolean flag, or the legacy default for un-migrated config.

    Raises:
        ValueError: The activation mapping or selected path has an invalid shape.
    """
    if not isinstance(configuration, Mapping):
        raise ValueError("Capability activation configuration is unavailable")
    activation = configuration.get("capability_activation")
    if activation is None:
        return default
    if not isinstance(activation, Mapping):
        raise ValueError("Capability activation configuration is invalid")
    current = activation
    parts = namespace.split(".")
    if any(not part for part in parts):
        raise ValueError("Capability activation namespace is invalid")
    for part in parts:
        if not isinstance(current, Mapping):
            raise ValueError("Capability activation path is invalid")
        if part not in current:
            return default
        current = current[part]
    if type(current) is not bool:
        raise ValueError("Capability activation flag is invalid")
    return current


def configured_flag(configuration, section, key, default=True):
    """Read existing host flag semantics without treating the string false as true.

    Args:
        configuration: Actual host-owned memory configuration mapping.
        section: Existing settings group.
        key: Existing boolean field.
        default: Original default when the field is absent or None.

    Returns:
        Configured boolean, preserving existing textual boolean spellings.

    Raises:
        ValueError: A settings section is not an object.
    """
    values = configuration.get(section, {})
    if not isinstance(values, Mapping):
        raise ValueError("Memory configuration section is not an object")
    value = values.get(key)
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "开", "开启"}
    return bool(value)


@dataclass(frozen=True)
class MemoryReadPolicy:
    """One request's local scope and page limits, never a cached permission grant."""

    enabled: bool
    limit: int
    character_budget: int | None = None


async def memory_scope_enabled(session, event, configuration, feature, *, origin=None):
    """Read original window overrides in the caller's read or write transaction.

    Args:
        session: Current host database transaction, never a cached grant.
        event: Actual physical window and account.
        configuration: Current original memory configuration.
        feature: Capture or recall; neither grants cross-window access.
        origin: Optional verified origin window for a cross-window read.

    Returns:
        Current configured feature switch with a matching explicit window override.

    Raises:
        ValueError: A stored policy is malformed or ambiguous.
    """
    if feature not in {"capture", "recall"}:
        raise ValueError("Invalid memory scope feature")
    scope, window_id = origin or (
        ("group", event.get_group_id())
        if event.get_group_id()
        else ("private", event.get_sender_id())
    )
    enabled = configured_flag(
        configuration, "scope_control", scope + "_" + feature + "_enabled"
    )
    key = "companion_memory_access"
    snapshot = session.info.get("external_source_read_snapshot")
    if snapshot is None and (
        pinned := session.info.get("source_validation_read_snapshot")
    ):
        # Cache the raw preference only for a pinned read. The configuration
        # and per-window override are still resolved for every consumer.
        sync = session.sync_session
        if (
            pinned[0] is sync.get_transaction()
            and sync.is_active
            and not sync.in_nested_transaction()
            and not (sync.new or sync.dirty or sync.deleted)
        ):
            snapshot = pinned[1].setdefault("memory_preferences", {})
    transaction = None
    cached = None
    if snapshot is not None:
        sync_session = session.sync_session
        transaction = sync_session.get_nested_transaction() or sync_session.get_transaction()
        cached = snapshot.get(key)
    if cached is not None and transaction is not None and cached[0] is transaction:
        current = cached[1]
    else:
        current = (
            await session.execute(
                select(Preference.value).where(
                    Preference.scope == "global",
                    Preference.scope_id == "global",
                    Preference.key == key,
                )
            )
        ).one_or_none()
        if snapshot is not None and transaction is not None:
            snapshot[key] = (transaction, current)
    if current is not None:
        (stored,) = current
        if not isinstance(stored, dict) or not isinstance(stored.get("val"), dict):
            raise ValueError("Invalid memory access policy configuration")
        policies = stored["val"].get("policies", [])
        if not isinstance(policies, list) or any(
            not isinstance(row, dict) for row in policies
        ):
            raise ValueError("Invalid memory access policy configuration")
        overrides = [
            row
            for row in policies
            if row.get("window_scope") == scope and row.get("window_id") == window_id
        ]
        if len(overrides) > 1:
            raise ValueError("Ambiguous memory window policy configuration")
        key = feature + "_enabled"
        if overrides and overrides[0].get(key) is not None:
            override = overrides[0][key]
            if type(override) not in {bool, int} or override not in (0, 1):
                raise ValueError("Invalid memory window policy switch")
            enabled = bool(override)
    return enabled


async def memory_read_policy(
    context, session, event, *, limit, for_injection, for_tool
):
    """Read original switches and explicit window overrides in the consumer transaction.

    Args:
        context: Original host context holding the current plugin configuration object.
        session: Existing original-database read transaction, also used for source checks.
        event: Current actual persona/account/window, never a model-selected target.
        limit: Program-selected page size already validated by the memory reader.
        for_injection: Apply automatic injection switch and whole-record page budget.
        for_tool: Apply the explicit recall tool switch independently of injection.

    Returns:
        An immutable policy for this read. It grants no cross-window or cross-account
        access; the memory/source authority still independently checks every record.

    Raises:
        ValueError: Settings or stored window overrides are malformed or ambiguous.
    """
    configuration = getattr(context, "companion_configuration", {})
    if not isinstance(configuration, Mapping):
        raise ValueError("Host companion configuration is unavailable")
    if not capability_enabled(configuration, "memory"):
        return MemoryReadPolicy(False, limit)
    configuration = configuration.get("memory", {})
    if not isinstance(configuration, Mapping):
        raise ValueError("Host memory configuration is unavailable")
    if for_injection and not configured_flag(
        configuration, "memory_injection", "enabled"
    ):
        return MemoryReadPolicy(False, limit)
    if for_tool and not configured_flag(
        configuration, "memory_tools", "enable_recall_tool"
    ):
        return MemoryReadPolicy(False, limit)
    budget = None
    if for_injection:
        values = configuration.get("memory_injection", {})
        top_k, budget = values.get("top_k", 6), values.get("max_chars", 1800)
        if type(top_k) is not int or top_k < 0 or type(budget) is not int or budget < 0:
            raise ValueError("Invalid configured memory injection budget")
        limit = min(limit, top_k)
        if not limit or budget < 2:
            return MemoryReadPolicy(False, limit, budget)
    enabled = await memory_scope_enabled(session, event, configuration, "recall")
    return MemoryReadPolicy(enabled, limit, budget)


def excluded_group_ids_from_config(configuration: object) -> set[str]:
    """Read excluded group IDs consistently across top-level and nested proactive settings.

    Args:
        configuration: Companion configuration mapping (or None).

    Returns:
        Normalized set of non-empty group ID strings excluded across all configured paths.
    """
    if not isinstance(configuration, Mapping):
        return set()
    sources = []
    top_proactive = configuration.get("proactive")
    if isinstance(top_proactive, Mapping):
        sources.append(top_proactive.get("excluded_group_ids"))
    life_cfg = configuration.get("life")
    if isinstance(life_cfg, Mapping):
        nested_proactive = life_cfg.get("proactive")
        if isinstance(nested_proactive, Mapping):
            sources.append(nested_proactive.get("excluded_group_ids"))
    excluded: set[str] = set()
    for raw in sources:
        if isinstance(raw, (list, tuple, set)):
            for item in raw:
                if item is None:
                    continue
                gid = str(item).strip()
                if gid:
                    excluded.add(gid)
    return excluded
