"""Configuration-only projection for the original host's unified plugin schema."""

import base64
import copy
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.instance_configuration import ConfigurationSnapshot


@dataclass(frozen=True)
class CapabilityConfiguration:
    """Detached configuration; incidental repr never includes credentials or prompts."""

    _document: dict = field(repr=False)
    sources: tuple[tuple[str, str], ...]

    @property
    def document(self):
        """Return independent settings for an explicit original-host migration owner."""
        return copy.deepcopy(self._document)


def _declared(values, schema, path=""):
    """Reject fields the original loader would remove; free-form/list data stays whole."""
    for key, value in values.items():
        if key not in schema:
            raise ValueError(
                "Capability configuration contains an undeclared field: " + path + key
            )
        item = schema[key]
        if (
            path.startswith("capability_activation.")
            and item["type"] == "bool"
            and type(value) is not bool
        ):
            raise ValueError("Unified capability activation must contain booleans")
        if item["type"] == "object":
            if not isinstance(value, dict):
                raise ValueError(
                    "Capability configuration requires an object: " + path + key
                )
            _declared(value, item["items"], path + key + ".")


def project_capability_configuration(snapshot):
    """Prepare current capability settings without writing source or runtime data.

    Args:
        snapshot: A source-fingerprinted configuration-only original instance snapshot.
            Current unified settings take precedence over old capability files.

    Returns:
        Detached normalized settings and source fingerprints, retaining original
        credentials, references, routing and activation without exposing them in repr.

    Raises:
        ValueError: Snapshot data/fingerprints, activation or undeclared fields are
            invalid, or normalization would silently change a retained setting.
    """
    if not isinstance(snapshot, ConfigurationSnapshot):
        raise ValueError("An original configuration-only snapshot is required")
    document = snapshot.document
    if document.get("schema") != "astrbot.instance.configuration.v1":
        raise ValueError("Unsupported original configuration-only snapshot")
    resources = Path(__file__).resolve().parents[1] / "resources"
    schema = json.loads(
        (resources / "companion_schema.json").read_text(encoding="utf8")
    )
    contract = json.loads(
        (resources / "companion_capabilities.json").read_text(encoding="utf8")
    )["capabilities"]
    files = document.get("files", {})
    disabled = set()
    for row in document.get("host_tables", {}).get("preferences", []):
        if (
            row.get("scope") != "global"
            or row.get("scope_id") != "global"
            or row.get("key") != "inactivated_plugins"
        ):
            continue
        value = row.get("value")
        if isinstance(value, str):
            value = json.loads(value)
        values = value.get("val", []) if isinstance(value, dict) else None
        if not isinstance(values, list) or any(
            not isinstance(name, str) for name in values
        ):
            raise ValueError("Original plugin activation configuration is invalid")
        disabled.update(values)
    candidate, fingerprints = {}, []
    native_file = "data/config/astrbot_plugin_cat_companion_config.json"
    native = {}
    inputs = [*contract, {"source_file": native_file}]
    for item in inputs:
        name = item["source_file"]
        if name not in files:
            continue
        encoded = files[name]
        try:
            content = base64.b64decode(encoded["data"], validate=True)
        except (ValueError, KeyError, TypeError) as error:
            raise ValueError(
                "Configuration source fingerprint data is invalid"
            ) from error
        digest = hashlib.sha256(content).hexdigest()
        if digest != encoded.get("sha256"):
            raise ValueError("Configuration source fingerprint does not match")
        try:
            values = json.loads(content.decode("utf-8-sig"))
        except (ValueError, UnicodeError) as error:
            raise ValueError("Configuration source JSON is invalid") from error
        if not isinstance(values, dict):
            raise ValueError("Configuration source must be an object")
        fingerprints.append((name, digest))
        if name == native_file:
            native = values
            continue
        values = {
            key: value
            for key, value in values.items()
            if key not in item["discarded_runtime_fields"]
        }
        target = candidate
        parts = item["namespace"].split(".")
        for part in parts[:-1]:
            target = target.setdefault(part, {})
        target[parts[-1]] = values
    for item in contract:
        target = candidate.setdefault("capability_activation", {})
        parts = item["namespace"].split(".")
        for part in parts[:-1]:
            target = target.setdefault(part, {})
        target[parts[-1]] = (
            item["source_file"] in files
            and item["plugin"] not in disabled
            and "data.plugins." + item["plugin"] + ".main" not in disabled
        )
    for key, value in native.items():
        if key == "capability_activation":
            _declared({key: value}, schema)
            for item in contract:
                actual, target = value, candidate[key]
                parts = item["namespace"].split(".")
                for part in parts[:-1]:
                    actual = actual.get(part, {})
                    target = target[part]
                if parts[-1] in actual:
                    target[parts[-1]] = actual[parts[-1]]
        else:
            candidate[key] = value
    for item in contract:
        target = candidate
        for part in item["namespace"].split("."):
            target = target.get(part, {}) if isinstance(target, dict) else {}
        for removed in item.get("removed_configuration_paths", []):
            container = target
            parts = removed.split(".")
            for part in parts[:-1]:
                container = (
                    container.get(part, {}) if isinstance(container, dict) else {}
                )
            if isinstance(container, dict):
                container.pop(parts[-1], None)
    _declared(candidate, schema)
    holder = AstrBotConfig.__new__(AstrBotConfig)
    defaults = holder._config_schema_to_default_config(schema)
    normalized = copy.deepcopy(candidate)
    holder.check_config_integrity(defaults, normalized, schema=schema)
    for item in contract:
        observed, actual = candidate, normalized
        for part in item["namespace"].split("."):
            observed, actual = observed.get(part), actual.get(part)
            if observed is None:
                break
        if isinstance(observed, dict):
            _assert_retained(observed, actual)
    json.dumps(normalized, allow_nan=False)
    return CapabilityConfiguration(normalized, tuple(fingerprints))


def _assert_retained(observed, actual):
    """Ensure original-loader defaults never silently replace a retained exact value."""
    for key, value in observed.items():
        if isinstance(value, dict) and isinstance(actual.get(key), dict):
            _assert_retained(value, actual[key])
        elif actual.get(key) != value:
            raise ValueError(
                "Original configuration normalization would change a retained setting"
            )
