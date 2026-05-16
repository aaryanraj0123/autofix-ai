"""
AutoFix AI v5.0 — Security
JWT RS256 asymmetric signing, Argon2id password hashing,
SHA-256 API key management, JWKS endpoint support.

FIX (critical): JWT key directory moved from /tmp to settings.JWT_KEY_DIR
FIX (critical): /tmp is ephemeral in containers — all JWTs invalidated on restart
"""
from __future__ import annotations
import hashlib
import hmac
import json
import os
import secrets
import uuid
from base64 import urlsafe_b64encode, urlsafe_b64decode
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import structlog
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa, padding
from cryptography.hazmat.backends import default_backend
from passlib.context import CryptContext

log = structlog.get_logger(__name__)

# ── Password hashing (Argon2id) ───────────────────────────────────────────────
_pwd_ctx = CryptContext(
    schemes=["argon2"],
    deprecated="auto",
    argon2__memory_cost=65536,   # 64 MB
    argon2__time_cost=2,
    argon2__parallelism=2,
    argon2__type="ID",
)


def hash_password(plain: str) -> str:
    return _pwd_ctx.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return _pwd_ctx.verify(plain, hashed)
    except Exception:
        return False


# ── RSA key pair for JWT RS256 ────────────────────────────────────────────────
# FIX: Use settings.JWT_KEY_DIR (persistent volume) instead of /tmp
def _get_key_dir() -> Path:
    """Return key directory from settings (avoids circular import at module load)."""
    try:
        from app.core.config import settings
        return Path(settings.JWT_KEY_DIR)
    except Exception:
        # Fallback for test bootstrapping
        return Path(os.getenv("JWT_KEY_DIR", "/app/keys"))


_KID = "autofix-v5-rs256"

_private_key: rsa.RSAPrivateKey | None = None
_public_key: rsa.RSAPublicKey | None = None


def _load_or_generate_keys() -> tuple[rsa.RSAPrivateKey, rsa.RSAPublicKey]:
    global _private_key, _public_key
    if _private_key and _public_key:
        return _private_key, _public_key

    key_dir = _get_key_dir()
    private_path = key_dir / "private.pem"
    public_path  = key_dir / "public.pem"

    # FIX: 0o700 — only owner can read/enter; /tmp was 0o777
    key_dir.mkdir(parents=True, exist_ok=True)
    key_dir.chmod(0o700)

    if private_path.exists() and public_path.exists():
        with open(private_path, "rb") as f:
            _private_key = serialization.load_pem_private_key(f.read(), password=None)
        with open(public_path, "rb") as f:
            _public_key = serialization.load_pem_public_key(f.read())
    else:
        log.info("jwt_keys_generating")
        _private_key = rsa.generate_private_key(
            public_exponent=65537,
            key_size=2048,
            backend=default_backend(),
        )
        _public_key = _private_key.public_key()

        private_pem = _private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
        # FIX: chmod 600 before writing (private key must not be world-readable)
        private_path.write_bytes(private_pem)
        private_path.chmod(0o600)

        public_path.write_bytes(
            _public_key.public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        )
        public_path.chmod(0o644)
        log.info("jwt_keys_saved", path=str(key_dir))

    return _private_key, _public_key


def _b64url(data: bytes) -> str:
    return urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_decode(s: str) -> bytes:
    padding = 4 - len(s) % 4
    if padding != 4:
        s += "=" * padding
    return urlsafe_b64decode(s)


# ── JWT creation & verification ───────────────────────────────────────────────
def create_access_token(
    subject: str,
    org_id: str,
    role: str,
    scopes: list[str] | None = None,
    expires_minutes: int = 15,
) -> str:
    private_key, _ = _load_or_generate_keys()
    now = datetime.now(timezone.utc)
    exp = now + timedelta(minutes=expires_minutes)

    header = {"alg": "RS256", "typ": "JWT", "kid": _KID}
    payload: dict[str, Any] = {
        "sub": subject,
        "org": org_id,
        "role": role,
        "scopes": scopes or [],
        "iat": int(now.timestamp()),
        "exp": int(exp.timestamp()),
        "jti": str(uuid.uuid4()),
        "iss": "https://autofix.ai",
        "aud": "autofix-api",
    }

    encoded_header  = _b64url(json.dumps(header, separators=(",", ":")).encode())
    encoded_payload = _b64url(json.dumps(payload, separators=(",", ":")).encode())
    signing_input   = f"{encoded_header}.{encoded_payload}".encode()

    signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    encoded_sig = _b64url(signature)

    return f"{encoded_header}.{encoded_payload}.{encoded_sig}"


def create_refresh_token() -> tuple[str, str]:
    """Returns (raw_token, hash_to_store)."""
    raw = secrets.token_urlsafe(48)
    h   = hashlib.sha256(raw.encode()).hexdigest()
    return raw, h


def verify_access_token(token: str) -> dict[str, Any]:
    """Verify JWT and return payload dict. Raises ValueError on failure."""
    _, public_key = _load_or_generate_keys()

    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("Malformed JWT")

    header_b64, payload_b64, sig_b64 = parts

    header = json.loads(_b64url_decode(header_b64))
    if header.get("alg") != "RS256":
        raise ValueError(f"Unexpected algorithm: {header.get('alg')}")

    signing_input = f"{header_b64}.{payload_b64}".encode()
    signature     = _b64url_decode(sig_b64)

    try:
        public_key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
    except Exception:
        raise ValueError("Invalid JWT signature")

    payload = json.loads(_b64url_decode(payload_b64))
    now_ts  = int(datetime.now(timezone.utc).timestamp())

    if payload.get("exp", 0) < now_ts:
        raise ValueError("JWT expired")
    if payload.get("iss") != "https://autofix.ai":
        raise ValueError("Invalid issuer")
    if payload.get("aud") != "autofix-api":
        raise ValueError("Invalid audience")

    return payload


# ── JWKS endpoint ─────────────────────────────────────────────────────────────
def get_jwks() -> dict:
    _, public_key = _load_or_generate_keys()
    pub_numbers = public_key.public_numbers()

    def _int_to_b64url(n: int) -> str:
        length = (n.bit_length() + 7) // 8
        return _b64url(n.to_bytes(length, "big"))

    return {
        "keys": [{
            "kty": "RSA",
            "use": "sig",
            "alg": "RS256",
            "kid": _KID,
            "n": _int_to_b64url(pub_numbers.n),
            "e": _int_to_b64url(pub_numbers.e),
        }]
    }


# ── API Key management ────────────────────────────────────────────────────────
def generate_api_key() -> tuple[str, str]:
    """Returns (raw_key_for_user, hash_to_store). Raw key shown ONCE only."""
    raw = "af_" + secrets.token_urlsafe(32)
    h   = hashlib.sha256(raw.encode()).hexdigest()
    return raw, h


def verify_api_key(raw: str, stored_hash: str) -> bool:
    expected = hashlib.sha256(raw.encode()).hexdigest()
    return hmac.compare_digest(expected, stored_hash)


# ── Audit log hash chain ──────────────────────────────────────────────────────
def compute_audit_entry_hash(
    entry_id: str,
    org_id: str | None,
    action: str,
    metadata: dict,
    prev_hash: str | None,
) -> str:
    """SHA-256 hash chain for tamper-evident audit logs."""
    content = json.dumps({
        "id": entry_id,
        "org": org_id,
        "action": action,
        "metadata": metadata,
        "prev": prev_hash,
    }, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(content.encode()).hexdigest()
