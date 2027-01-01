"""Security primitives: password hashing, tokens, credential encryption and SSRF checks."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from cryptography.fernet import Fernet, InvalidToken

from .config import Settings


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 310_000)
    return digest.hex(), salt


def verify_password(password: str, expected_hash: str, salt: str) -> bool:
    actual, _ = hash_password(password, salt)
    return hmac.compare_digest(actual, expected_hash)


def generate_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def generate_gateway_key() -> tuple[str, str, str]:
    raw = "nr_" + secrets.token_urlsafe(32)
    return raw, raw[:11], hash_secret(raw)


class CredentialError(RuntimeError):
    pass


class CredentialVault:
    """Application-layer encrypted credential store backed by files outside the database."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.root = settings.data_dir / "credentials"
        self.root.mkdir(parents=True, exist_ok=True)
        self._fernet = Fernet(self._load_key(settings))

    @staticmethod
    def _load_key(settings: Settings) -> bytes:
        raw = settings.encryption_key or os.environ.get("NEOROUTER_ENCRYPTION_KEY")
        if raw:
            try:
                Fernet(raw.encode("ascii"))
                return raw.encode("ascii")
            except Exception as exc:  # noqa: BLE001
                raise CredentialError("NEOROUTER_ENCRYPTION_KEY must be a Fernet key (urlsafe base64, 32 bytes)") from exc
        key_path = settings.data_dir / "master.key"
        if settings.is_production:
            raise CredentialError("NEOROUTER_ENCRYPTION_KEY is required in production")
        if key_path.exists():
            return key_path.read_bytes().strip()
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        key = Fernet.generate_key()
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(key)
        return key

    def put(self, ref: str, payload: dict[str, Any]) -> None:
        token = self._fernet.encrypt(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        path = self.root / f"{ref}.cred"
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(token)
        os.replace(tmp, path)

    def get(self, ref: str | None) -> dict[str, Any]:
        if not ref:
            raise CredentialError("account has no credential reference")
        path = self.root / f"{ref}.cred"
        if not path.exists():
            raise CredentialError("credential not found")
        try:
            data = self._fernet.decrypt(path.read_bytes())
        except InvalidToken as exc:
            raise CredentialError("credential cannot be decrypted with the current key") from exc
        return json.loads(data.decode("utf-8"))

    def delete(self, ref: str | None) -> None:
        if not ref:
            return
        try:
            (self.root / f"{ref}.cred").unlink(missing_ok=True)
        except OSError:
            pass


class UnsafeURLError(ValueError):
    pass


def _is_forbidden_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def validate_url_syntax(url: str) -> str:
    url = url.strip()
    if any(ord(c) < 33 for c in url) or "\\" in url:
        raise UnsafeURLError("invalid characters in upstream URL")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UnsafeURLError("invalid upstream URL") from exc
    if parts.scheme not in {"http", "https"}:
        raise UnsafeURLError("upstream URL must use http or https")
    if not parts.hostname:
        raise UnsafeURLError("upstream URL is missing a host")
    if parts.username is not None or parts.password is not None:
        raise UnsafeURLError("upstream URL must not contain embedded credentials")
    if port == 0 or parts.fragment or "%" in parts.hostname:
        raise UnsafeURLError("invalid upstream port, host or fragment")
    return url


async def validate_upstream_url(url: str, allow_private: bool) -> str:
    url = validate_url_syntax(url)
    if not allow_private:
        await resolve_public_upstream(url)
    return url


async def resolve_public_upstream(url: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        infos = await __import__("asyncio").get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UnsafeURLError(f"cannot resolve upstream host: {host}") from exc
    if not infos:
        raise UnsafeURLError(f"cannot resolve upstream host: {host}")
    addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
    if any(_is_forbidden_ip(ip) for ip in addresses):
        raise UnsafeURLError("upstream host resolves to a private or reserved address")
    return str(addresses[0])


def strip_url_credentials(url: str) -> str:
    parts = urlsplit(url)
    netloc = parts.hostname or ""
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


@dataclass
class UpstreamResponse:
    status_code: int
    headers: dict[str, str]
    content: bytes
    url: str


def redact_mapping(data: dict[str, Any], sensitive: set[str] | None = None) -> dict[str, Any]:
    sensitive = sensitive or {"password", "token", "access_token", "refresh_token", "api_key", "secret", "cookie", "authorization", "code_verifier"}
    out: dict[str, Any] = {}
    for key, value in data.items():
        if key.lower() in sensitive:
            out[key] = "***"
        elif isinstance(value, dict):
            out[key] = redact_mapping(value, sensitive)
        else:
            out[key] = value
    return out


def mask_secret(secret: str) -> str:
    if len(secret) <= 8:
        return "••••"
    return f"{secret[:3]}••••{secret[-4:]}"


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def encode_basic(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
