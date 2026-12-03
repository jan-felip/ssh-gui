"""
Passphrase vault for ssh-gui secrets.

Open-source-safe: secrecy is the user passphrase, not anything baked in at
install time. Non-secret inventory fields stay plaintext in servers.yaml.

KDF: Argon2id (argon2-cffi). AEAD: AES-256-GCM (cryptography).
macOS system Python often lacks hashlib.scrypt (LibreSSL), so Argon2id is
the portable choice here.

Encrypted YAML values look like:  enc:v1:<base64(nonce || ciphertext+tag)>
Vault metadata lives under the reserved top-level key `_ssh_gui`.
"""

from __future__ import annotations

import base64
import os
import time
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from argon2.low_level import Type, hash_secret_raw
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

META_KEY = "_ssh_gui"
ENC_PREFIX = "enc:v1:"
SECRET_YAML_KEYS: Tuple[str, ...] = ("pass", "git_token", "mysql_pass")

# Argon2id defaults — interactive unlock, not offline-hardening extreme
_ARGON2_TIME = 3
_ARGON2_MEMORY_KIB = 64 * 1024  # 64 MiB
_ARGON2_PARALLELISM = 1
_KEY_LEN = 32
_NONCE_LEN = 12

DEFAULT_CACHE_MINUTES = 15
DEFAULT_ACTIONS: Dict[str, bool] = {
    "git": True,
    "deploy": True,
    "vendor": True,
    "mysql": True,
}
ACTION_LABELS: Dict[str, str] = {
    "git": "Git (pull / history)",
    "deploy": "Deploy (rsync / permissions)",
    "vendor": "Vendor (Drush)",
    "mysql": "MySQL",
}


class VaultError(Exception):
    """Base vault error."""


class WrongPassphrase(VaultError):
    """Passphrase does not unlock the vault."""


class VaultLocked(VaultError):
    """Encrypted secrets present but session key missing/expired."""


@dataclass
class VaultSettings:
    cache_minutes: int = DEFAULT_CACHE_MINUTES
    actions: Dict[str, bool] = field(default_factory=lambda: dict(DEFAULT_ACTIONS))

    def normalized_actions(self) -> Dict[str, bool]:
        out = dict(DEFAULT_ACTIONS)
        for k, v in (self.actions or {}).items():
            if k in out:
                out[k] = bool(v)
        return out


@dataclass
class _Session:
    key: Optional[bytes] = None
    unlocked_at: float = 0.0
    cache_minutes: int = DEFAULT_CACHE_MINUTES

    def clear(self) -> None:
        self.key = None
        self.unlocked_at = 0.0

    def set_key(self, key: bytes, cache_minutes: int) -> None:
        self.key = key
        self.unlocked_at = time.monotonic()
        self.cache_minutes = max(1, int(cache_minutes))

    def get_key(self) -> Optional[bytes]:
        if self.key is None:
            return None
        age = time.monotonic() - self.unlocked_at
        if age > self.cache_minutes * 60.0:
            self.clear()
            return None
        return self.key

    def is_unlocked(self) -> bool:
        return self.get_key() is not None

    def ms_until_lock(self) -> Optional[int]:
        """
        Milliseconds until cache expiry.
        0 = already locked / no key; None = unlocked with no TTL (unused).
        """
        if self.key is None:
            return 0
        remaining = self.cache_minutes * 60.0 - (time.monotonic() - self.unlocked_at)
        if remaining <= 0:
            self.clear()
            return 0
        return max(1, int(remaining * 1000))


_session = _Session()


def get_session() -> _Session:
    return _session


def is_encrypted_value(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(ENC_PREFIX)


def _b64e(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"), validate=True)


def is_meta_key(name: str) -> bool:
    return name == META_KEY or str(name).startswith("_")


def iter_host_entries(raw: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    out: List[Tuple[str, Dict[str, Any]]] = []
    for name, data in raw.items():
        if is_meta_key(str(name)):
            continue
        if isinstance(data, dict):
            out.append((str(name), data))
    return out


def has_plaintext_secrets(raw: Dict[str, Any]) -> bool:
    for _name, data in iter_host_entries(raw):
        for key in SECRET_YAML_KEYS:
            val = data.get(key)
            if isinstance(val, str) and val and not is_encrypted_value(val):
                return True
    return False


def has_encrypted_secrets(raw: Dict[str, Any]) -> bool:
    for _name, data in iter_host_entries(raw):
        for key in SECRET_YAML_KEYS:
            if is_encrypted_value(data.get(key)):
                return True
    return False


def has_any_secrets(raw: Dict[str, Any]) -> bool:
    for _name, data in iter_host_entries(raw):
        for key in SECRET_YAML_KEYS:
            val = data.get(key)
            if isinstance(val, str) and val:
                return True
    return False


def get_meta(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    meta = raw.get(META_KEY)
    return meta if isinstance(meta, dict) else None


def vault_configured(raw: Dict[str, Any]) -> bool:
    meta = get_meta(raw)
    return bool(meta and meta.get("salt") and meta.get("kdf"))


def read_settings(raw: Dict[str, Any]) -> VaultSettings:
    meta = get_meta(raw) or {}
    try:
        cache = int(meta.get("cache_minutes", DEFAULT_CACHE_MINUTES))
    except (TypeError, ValueError):
        cache = DEFAULT_CACHE_MINUTES
    cache = max(1, min(cache, 24 * 60))
    actions_raw = meta.get("actions") if isinstance(meta.get("actions"), dict) else {}
    actions = dict(DEFAULT_ACTIONS)
    for k in DEFAULT_ACTIONS:
        if k in actions_raw:
            actions[k] = bool(actions_raw[k])
    return VaultSettings(cache_minutes=cache, actions=actions)


def read_settings_from_path(config_path: Path) -> VaultSettings:
    if not config_path.is_file():
        return VaultSettings()
    try:
        import yaml

        with config_path.open("r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
        if not isinstance(raw, dict):
            return VaultSettings()
        return read_settings(raw)
    except Exception:  # noqa: BLE001 — settings are non-critical
        return VaultSettings()


def _argon2_params(meta: Dict[str, Any]) -> Tuple[int, int, int]:
    block = meta.get("argon2") if isinstance(meta.get("argon2"), dict) else {}
    time_cost = int(block.get("time_cost", meta.get("time_cost", _ARGON2_TIME)))
    memory = int(block.get("memory_cost", meta.get("memory_cost", _ARGON2_MEMORY_KIB)))
    parallel = int(block.get("parallelism", meta.get("parallelism", _ARGON2_PARALLELISM)))
    return max(1, time_cost), max(8 * 1024, memory), max(1, parallel)


def derive_key(passphrase: str, meta: Dict[str, Any]) -> bytes:
    if not passphrase:
        raise VaultError("Passphrase required.")
    salt_b64 = meta.get("salt")
    if not salt_b64:
        raise VaultError("Vault metadata missing salt.")
    salt = _b64d(str(salt_b64))
    kdf = str(meta.get("kdf") or "argon2id").lower()
    if kdf not in ("argon2id", "argon2"):
        raise VaultError(f"Unsupported KDF: {kdf}")
    time_cost, memory, parallel = _argon2_params(meta)
    return hash_secret_raw(
        secret=passphrase.encode("utf-8"),
        salt=salt,
        time_cost=time_cost,
        memory_cost=memory,
        parallelism=parallel,
        hash_len=_KEY_LEN,
        type=Type.ID,
    )


def encrypt_str(key: bytes, plaintext: str) -> str:
    nonce = os.urandom(_NONCE_LEN)
    ct = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), None)
    return ENC_PREFIX + _b64e(nonce + ct)


def decrypt_str(key: bytes, blob: str) -> str:
    if not is_encrypted_value(blob):
        raise VaultError("Not an encrypted value.")
    raw = _b64d(blob[len(ENC_PREFIX) :])
    if len(raw) <= _NONCE_LEN:
        raise VaultError("Truncated ciphertext.")
    nonce, ct = raw[:_NONCE_LEN], raw[_NONCE_LEN:]
    try:
        pt = AESGCM(key).decrypt(nonce, ct, None)
    except Exception as exc:  # noqa: BLE001 — cryptography raises InvalidTag
        raise WrongPassphrase("Wrong passphrase or corrupted secret.") from exc
    return pt.decode("utf-8")


def create_meta(
    passphrase: str,
    *,
    cache_minutes: int = DEFAULT_CACHE_MINUTES,
    actions: Optional[Dict[str, bool]] = None,
) -> Tuple[Dict[str, Any], bytes]:
    """Build `_ssh_gui` metadata and return (meta, derived_key)."""
    if not passphrase:
        raise VaultError("Passphrase required.")
    salt = os.urandom(16)
    meta: Dict[str, Any] = {
        "version": 1,
        "kdf": "argon2id",
        "salt": _b64e(salt),
        "argon2": {
            "time_cost": _ARGON2_TIME,
            "memory_cost": _ARGON2_MEMORY_KIB,
            "parallelism": _ARGON2_PARALLELISM,
        },
        "cache_minutes": max(1, int(cache_minutes)),
        "actions": dict(DEFAULT_ACTIONS if actions is None else {**DEFAULT_ACTIONS, **actions}),
    }
    key = derive_key(passphrase, meta)
    return meta, key


def verify_passphrase(passphrase: str, raw: Dict[str, Any]) -> bytes:
    """
    Derive key and prove it by decrypting one encrypted secret if present.
    If vault exists but no encrypted secrets yet, derivation alone is accepted
    only when a verifier blob exists; otherwise we store none and accept derive.
    """
    meta = get_meta(raw)
    if not meta:
        raise VaultError("Vault is not configured.")
    key = derive_key(passphrase, meta)
    # Prefer decrypting a real secret as proof
    for _name, data in iter_host_entries(raw):
        for sk in SECRET_YAML_KEYS:
            val = data.get(sk)
            if is_encrypted_value(val):
                decrypt_str(key, str(val))
                return key
    # Optional verifier in meta (set on empty vault)
    verifier = meta.get("verifier")
    if is_encrypted_value(verifier):
        if decrypt_str(key, str(verifier)) != "ssh-gui-ok":
            raise WrongPassphrase("Wrong passphrase.")
        return key
    # No ciphertext to check — accept derived key (fresh vault / no secrets)
    return key


def ensure_verifier(meta: Dict[str, Any], key: bytes) -> None:
    """Store an encrypted canary so empty vaults can still verify passphrases."""
    meta["verifier"] = encrypt_str(key, "ssh-gui-ok")


def encrypt_secrets_in_raw(raw: Dict[str, Any], key: bytes) -> Dict[str, Any]:
    """Return a deep copy with every plaintext secret field encrypted."""
    out = deepcopy(raw)
    for _name, data in iter_host_entries(out):
        for sk in SECRET_YAML_KEYS:
            val = data.get(sk)
            if isinstance(val, str) and val and not is_encrypted_value(val):
                data[sk] = encrypt_str(key, val)
    return out


def decode_secret_field(value: Any, *, require_unlock: bool = True) -> Optional[str]:
    """Decode one YAML secret field to plaintext (or None)."""
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        return None
    if not is_encrypted_value(value):
        return value
    key = _session.get_key()
    if not key:
        if require_unlock:
            raise VaultLocked("Unlock the vault to use encrypted secrets.")
        return None
    return decrypt_str(key, value)


def encode_secret_field(plaintext: Optional[str], raw: Dict[str, Any]) -> Optional[str]:
    """Encode a secret for YAML write. Encrypts when vault is configured + unlocked."""
    if not plaintext:
        return None
    if not vault_configured(raw):
        return plaintext
    key = _session.get_key()
    if not key:
        raise VaultLocked("Unlock the vault before saving secrets.")
    return encrypt_str(key, plaintext)


def patch_meta_settings(
    raw: Dict[str, Any],
    *,
    cache_minutes: Optional[int] = None,
    actions: Optional[Dict[str, bool]] = None,
) -> Dict[str, Any]:
    out = deepcopy(raw)
    meta = dict(get_meta(out) or {})
    if not meta:
        raise VaultError("Vault is not configured.")
    if cache_minutes is not None:
        meta["cache_minutes"] = max(1, min(int(cache_minutes), 24 * 60))
        # Keep live session TTL in sync when already unlocked
        if _session.key is not None:
            _session.cache_minutes = meta["cache_minutes"]
    if actions is not None:
        merged = dict(DEFAULT_ACTIONS)
        for k, v in actions.items():
            if k in merged:
                merged[k] = bool(v)
        meta["actions"] = merged
    out[META_KEY] = meta
    return out


def bootstrap_vault(
    raw: Dict[str, Any],
    passphrase: str,
    *,
    cache_minutes: int = DEFAULT_CACHE_MINUTES,
) -> Tuple[Dict[str, Any], bytes]:
    """Create vault metadata, encrypt plaintext secrets, set session key."""
    settings = read_settings(raw)
    meta, key = create_meta(
        passphrase,
        cache_minutes=cache_minutes or settings.cache_minutes,
        actions=settings.normalized_actions(),
    )
    ensure_verifier(meta, key)
    out = deepcopy(raw)
    out[META_KEY] = meta
    out = encrypt_secrets_in_raw(out, key)
    _session.set_key(key, int(meta["cache_minutes"]))
    return out, key


def unlock_raw(raw: Dict[str, Any], passphrase: str) -> bytes:
    key = verify_passphrase(passphrase, raw)
    settings = read_settings(raw)
    _session.set_key(key, settings.cache_minutes)
    return key


def migrate_leftover_plaintext(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Encrypt any plaintext secrets when vault + session are ready."""
    if not vault_configured(raw) or not has_plaintext_secrets(raw):
        return raw
    key = _session.get_key()
    if not key:
        raise VaultLocked("Unlock before migrating plaintext secrets.")
    return encrypt_secrets_in_raw(raw, key)


def change_passphrase(
    raw: Dict[str, Any],
    current_passphrase: str,
    new_passphrase: str,
) -> Tuple[Dict[str, Any], bytes]:
    """Verify current passphrase, then re-key the vault with a new salt."""
    if not new_passphrase:
        raise VaultError("New passphrase required.")
    old_key = verify_passphrase(current_passphrase, raw)
    # Decrypt all secrets with old key
    plain = deepcopy(raw)
    for _name, data in iter_host_entries(plain):
        for sk in SECRET_YAML_KEYS:
            val = data.get(sk)
            if is_encrypted_value(val):
                data[sk] = decrypt_str(old_key, str(val))
    settings = read_settings(raw)
    meta, new_key = create_meta(
        new_passphrase,
        cache_minutes=settings.cache_minutes,
        actions=settings.normalized_actions(),
    )
    ensure_verifier(meta, new_key)
    out = plain
    out[META_KEY] = meta
    out = encrypt_secrets_in_raw(out, new_key)
    _session.set_key(new_key, settings.cache_minutes)
    return out, new_key


def needs_setup(raw: Dict[str, Any]) -> bool:
    """True when plaintext secrets exist and vault is not configured yet."""
    return has_plaintext_secrets(raw) and not vault_configured(raw)


def needs_unlock(raw: Dict[str, Any]) -> bool:
    """True when vault has ciphertext (or verifier) and session is locked."""
    if not vault_configured(raw):
        return False
    if _session.is_unlocked():
        return False
    if has_encrypted_secrets(raw):
        return True
    meta = get_meta(raw) or {}
    return is_encrypted_value(meta.get("verifier"))


def needs_plaintext_sweep(raw: Dict[str, Any]) -> bool:
    """Vault exists but some secrets were re-added as plaintext."""
    return vault_configured(raw) and has_plaintext_secrets(raw)
