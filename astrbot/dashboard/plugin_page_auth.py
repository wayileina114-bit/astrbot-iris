import hashlib
import hmac
from typing import Any, cast

import jwt

PLUGIN_PAGE_BRIDGE_PATH = "/api/plugin/page/bridge-sdk.js"
PLUGIN_PAGE_TOKEN_TYPE = "plugin_page_asset"
PLUGIN_PAGE_ASSET_SECRET_DOMAIN = b"astrbot:plugin_page_asset:hs256:v1"
PLUGIN_PAGE_ASSET_TOKEN_TTL_SECONDS = 8 * 60 * 60


class PluginPageAuth:
    """Auth helpers for plugin view requests handled by the auth middleware.

    View assets authenticate through scoped path tokens signed with a
    domain-separated secret derived from the dashboard JWT secret, so asset
    tokens can never verify as full dashboard session JWTs.
    """

    @staticmethod
    def is_protected_path(path: str) -> bool:
        return path.startswith(PLUGIN_PAGE_BRIDGE_PATH)

    @staticmethod
    def is_asset_token(payload: dict) -> bool:
        return payload.get("token_type") == PLUGIN_PAGE_TOKEN_TYPE

    @staticmethod
    def extract_asset_token(query_params) -> str | None:
        query_asset_token = query_params.get("asset_token", "").strip()
        return query_asset_token or None

    @classmethod
    def derive_asset_secret(cls, jwt_secret: str) -> str:
        """Derive a dedicated HS256 signing key for plugin page asset tokens."""
        if not isinstance(jwt_secret, str) or not jwt_secret.strip():
            raise ValueError("JWT secret must be a non-empty string")
        return hmac.new(
            jwt_secret.encode("utf-8"),
            PLUGIN_PAGE_ASSET_SECRET_DOMAIN,
            hashlib.sha256,
        ).hexdigest()

    @classmethod
    def encode_asset_token(cls, payload: dict[str, Any], jwt_secret: str) -> str:
        """Sign a scoped plugin page asset token with the derived key."""
        token_payload = dict(payload)
        token_payload["token_type"] = PLUGIN_PAGE_TOKEN_TYPE
        return cast(
            str,
            jwt.encode(
                token_payload,
                cls.derive_asset_secret(jwt_secret),
                algorithm="HS256",
            ),
        )

    @classmethod
    def decode_asset_token(cls, token: str, jwt_secret: str) -> dict[str, Any]:
        """Verify a plugin page asset token against the derived key and type."""
        payload = jwt.decode(
            token,
            cls.derive_asset_secret(jwt_secret),
            algorithms=["HS256"],
        )
        if not cls.is_asset_token(payload):
            raise jwt.InvalidTokenError("Invalid plugin page asset token type")
        return payload

    @classmethod
    def is_scope_valid(cls, payload: dict, path: str) -> bool:
        # The bridge SDK is shared across views, so any view token may fetch
        # it; every other path rejects scoped asset tokens.
        return cls.is_protected_path(path)
