"""Pure Xiaoheihe request mechanics without framework, clock or network ownership."""

import hashlib
import secrets


def normalize_path(path: str) -> str:
    """Normalize a Xiaoheihe API path into its canonical leading/trailing slash form."""
    return "/" + "/".join(part for part in str(path or "").split("/") if part) + "/"


def generate_nonce(raw: bytes | None = None) -> str:
    """Generate a 32-character uppercase hex nonce."""
    data = raw if raw is not None else secrets.token_bytes(16)
    return hashlib.md5(data).hexdigest().upper()


def compute_hkey(path: str, timestamp: int, nonce: str) -> str:
    """Compute a deterministic request hkey for Xiaoheihe API requests."""
    normalized = normalize_path(path)
    t_val = int(timestamp) + 1
    alphabet = "JKMNPQSTUWXYFMCORG52346789"
    mapped = [alphabet[ord(ch) % len(alphabet)] for ch in f"{normalized}{t_val}{nonce}"]
    digest = hashlib.md5("".join(mapped).encode("utf-8")).hexdigest()
    prefix = digest[:5]
    checksum = sum(ord(c) for c in digest[-4:]) % 100
    return f"{prefix}{checksum:02d}"


def signed_query(
    path: str,
    *,
    timestamp: int,
    nonce: str | None = None,
    extra: dict | None = None,
) -> dict[str, str]:
    """Build signed query parameters for a Xiaoheihe endpoint."""
    used_nonce = (nonce or generate_nonce()).upper()
    params = dict(extra or {})
    params.update(
        {
            "_time": str(int(timestamp)),
            "nonce": used_nonce,
            "hkey": compute_hkey(path, int(timestamp), used_nonce),
        }
    )
    return params
