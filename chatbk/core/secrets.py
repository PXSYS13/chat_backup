"""Local encrypted secret store for connector credentials (DPAPI on Windows, Fernet/HMAC-CTR fallback)."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import json
import os
import secrets
import sys
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from chatbk.core.media import safe_fs_path

_DPAPI_ENTROPY = b"chatbk-vault-v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_LOCAL_KEY_VERSION = b"v1"
_PRIMARY_SECRET_KEYS = (
    "token",
    "bot_token",
    "access_token",
    "api_key",
    "session",
    "session_string",
    "webhook_secret",
    "password",
    "secret",
)


def mask_secret(value: str) -> str:
    """Return a non-reversible masked representation like ``••••••ab12``."""
    cleaned = str(value or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) >= 8:
        return f"••••••{cleaned[-4:]}"
    return "••••••"


def _extract_hint_from_dict(data: dict[str, Any]) -> str:
    for key in _PRIMARY_SECRET_KEYS:
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return mask_secret(val)
    for val in data.values():
        if isinstance(val, str) and val.strip():
            return mask_secret(val)
    return "••••••" if data else ""


# ---------------------------------------------------------------------------
# Backend 1: Windows DPAPI via stdlib ctypes (crypt32.dll + kernel32.dll)
# ---------------------------------------------------------------------------


def _dpapi_available() -> bool:
    return sys.platform == "win32"


if sys.platform == "win32":
    from ctypes import wintypes

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32

    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),  # pDataIn
        wintypes.LPCWSTR,            # szDataDescr
        ctypes.POINTER(_DATA_BLOB),  # pOptionalEntropy
        ctypes.c_void_p,             # pvReserved
        ctypes.c_void_p,             # pPromptStruct
        wintypes.DWORD,              # dwFlags
        ctypes.POINTER(_DATA_BLOB),  # pDataOut
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL

    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),  # pDataIn
        ctypes.c_void_p,             # ppszDataDescr
        ctypes.POINTER(_DATA_BLOB),  # pOptionalEntropy
        ctypes.c_void_p,             # pvReserved
        ctypes.c_void_p,             # pPromptStruct
        wintypes.DWORD,              # dwFlags
        ctypes.POINTER(_DATA_BLOB),  # pDataOut
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL

    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p


def _make_blob(raw: bytes) -> tuple[Any, Any]:
    buf = ctypes.create_string_buffer(raw, len(raw))
    blob = _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    return blob, buf


def _dpapi_protect(plaintext: bytes) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI is only available on Windows.")
    in_blob, _in_buf = _make_blob(plaintext)
    ent_blob, _ent_buf = _make_blob(_DPAPI_ENTROPY)
    out_blob = _DATA_BLOB()
    ok = _crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "ChatBK Secret",
        ctypes.byref(ent_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError(ctypes.get_last_error(), "CryptProtectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            _kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(ciphertext: bytes) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI is only available on Windows.")
    in_blob, _in_buf = _make_blob(ciphertext)
    ent_blob, _ent_buf = _make_blob(_DPAPI_ENTROPY)
    out_blob = _DATA_BLOB()
    ok = _crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(ent_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError(ctypes.get_last_error(), "CryptUnprotectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            _kernel32.LocalFree(out_blob.pbData)


# ---------------------------------------------------------------------------
# Backend 2: cryptography.fernet (optional cross-platform)
# ---------------------------------------------------------------------------

try:
    from cryptography.fernet import Fernet as _Fernet  # type: ignore[import-not-found]

    _HAS_FERNET = True
except Exception:  # pragma: no cover - optional dependency
    _Fernet = None  # type: ignore[assignment]
    _HAS_FERNET = False


# ---------------------------------------------------------------------------
# Backend 3: Pure-stdlib authenticated HMAC-SHA256 + CTR stream cipher
# ---------------------------------------------------------------------------


def _hmac_ctr_keystream(enc_key: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(enc_key, counter.to_bytes(8, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def _local_key_encrypt(master_key: bytes, plaintext: bytes) -> bytes:
    nonce = secrets.token_bytes(16)
    enc_key = hmac.new(master_key, b"enc|" + nonce, hashlib.sha256).digest()
    mac_key = hmac.new(master_key, b"mac|" + nonce, hashlib.sha256).digest()
    stream = _hmac_ctr_keystream(enc_key, len(plaintext))
    ciphertext = bytes(a ^ b for a, b in zip(plaintext, stream))
    tag = hmac.new(mac_key, _LOCAL_KEY_VERSION + nonce + ciphertext, hashlib.sha256).digest()
    return _LOCAL_KEY_VERSION + nonce + tag + ciphertext


def _local_key_decrypt(master_key: bytes, blob: bytes) -> bytes:
    header_len = len(_LOCAL_KEY_VERSION) + 16 + 32
    if len(blob) < header_len or not blob.startswith(_LOCAL_KEY_VERSION):
        raise ValueError("Corrupted local-key secret blob.")
    offset = len(_LOCAL_KEY_VERSION)
    nonce = blob[offset : offset + 16]
    tag = blob[offset + 16 : offset + 48]
    ciphertext = blob[offset + 48 :]
    mac_key = hmac.new(master_key, b"mac|" + nonce, hashlib.sha256).digest()
    expected_tag = hmac.new(mac_key, _LOCAL_KEY_VERSION + nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise ValueError("Secret integrity verification failed.")
    enc_key = hmac.new(master_key, b"enc|" + nonce, hashlib.sha256).digest()
    stream = _hmac_ctr_keystream(enc_key, len(ciphertext))
    return bytes(a ^ b for a, b in zip(ciphertext, stream))


def _chmod_owner_only(path: Path) -> None:
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


class SecretStore:
    """Thread-safe local encrypted credential vault persisted in ``<data_dir>/secrets.vault.json``."""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        force_backend: str | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.data_dir = Path(os.path.abspath(os.fspath(Path(data_dir))))
        safe_fs_path(self.data_dir).mkdir(parents=True, exist_ok=True)
        self.vault_path = self.data_dir / "secrets.vault.json"
        self.key_path = self.data_dir / ".vault.key"
        self._backend = self._select_backend(force_backend)

    @staticmethod
    def _select_backend(force_backend: str | None) -> str:
        if force_backend is not None:
            fb = force_backend.strip().lower()
            if fb == "dpapi":
                if not _dpapi_available():
                    raise RuntimeError("DPAPI backend requested on non-Windows OS.")
                return "dpapi"
            if fb == "fernet":
                if not _HAS_FERNET:
                    raise RuntimeError("Fernet backend requested, but cryptography is not installed.")
                return "fernet"
            if fb == "local-key":
                return "local-key"
            raise ValueError(f"Unknown SecretStore backend: {force_backend!r}")
        if _dpapi_available():
            return "dpapi"
        if _HAS_FERNET:
            return "fernet"
        return "local-key"

    def backend_name(self) -> str:
        """Return active encryption backend identifier: ``dpapi`` | ``fernet`` | ``local-key``."""
        return self._backend

    @staticmethod
    def mask_secret(value: str) -> str:
        return mask_secret(value)

    def _ensure_local_key_bytes(self) -> bytes:
        safe_key = safe_fs_path(self.key_path)
        if safe_key.is_file():
            raw = safe_key.read_bytes().strip()
            if len(raw) >= 32:
                try:
                    decoded = base64.urlsafe_b64decode(raw)
                    if len(decoded) == 32:
                        return decoded
                except Exception:
                    pass
                return hashlib.sha256(raw).digest()

        key_bytes = secrets.token_bytes(32)
        encoded = base64.urlsafe_b64encode(key_bytes)
        safe_fs_path(self.data_dir).mkdir(parents=True, exist_ok=True)
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=os.fspath(safe_fs_path(self.data_dir)),
                prefix=".tmp_key_",
                delete=False,
            ) as fp:
                tmp_path = fp.name
                fp.write(encoded)
            _chmod_owner_only(Path(tmp_path))
            os.replace(tmp_path, os.fspath(safe_key))
            tmp_path = None
            _chmod_owner_only(self.key_path)
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        return key_bytes

    def _encrypt_payload(self, plaintext: bytes) -> tuple[str, bytes]:
        if self._backend == "dpapi":
            return "dpapi", _dpapi_protect(plaintext)
        key_bytes = self._ensure_local_key_bytes()
        if self._backend == "fernet" and _Fernet is not None:
            fernet = _Fernet(base64.urlsafe_b64encode(key_bytes))
            return "fernet", fernet.encrypt(plaintext)
        return "local-key", _local_key_encrypt(key_bytes, plaintext)

    def _decrypt_payload(self, scheme: str, blob: bytes) -> bytes:
        if scheme == "dpapi":
            return _dpapi_unprotect(blob)
        key_bytes = self._ensure_local_key_bytes()
        if scheme == "fernet":
            if _Fernet is None:
                raise RuntimeError("Secret encrypted with Fernet, but cryptography is unavailable.")
            fernet = _Fernet(base64.urlsafe_b64encode(key_bytes))
            try:
                return fernet.decrypt(blob)
            except Exception as exc:
                raise ValueError("Secret integrity verification failed.") from exc
        if scheme == "local-key":
            return _local_key_decrypt(key_bytes, blob)
        raise ValueError(f"Unsupported secret scheme: {scheme!r}")

    def _load_vault_locked(self) -> dict[str, dict[str, Any]]:
        safe_vault = safe_fs_path(self.vault_path)
        if not safe_vault.is_file():
            return {}
        try:
            raw = safe_vault.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except (OSError, json.JSONDecodeError):
            return {}
        if isinstance(parsed, dict):
            entries = parsed.get("entries")
            if isinstance(entries, dict):
                return entries
        return {}

    def _save_vault_locked(self, entries: dict[str, dict[str, Any]]) -> None:
        safe_fs_path(self.data_dir).mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "version": 1,
                "backend": self._backend,
                "entries": entries,
            },
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=os.fspath(safe_fs_path(self.data_dir)),
                prefix=".tmp_vault_",
                suffix=".json",
                delete=False,
            ) as fp:
                tmp_path = fp.name
                fp.write(payload)
            _chmod_owner_only(Path(tmp_path))
            os.replace(tmp_path, os.fspath(safe_fs_path(self.vault_path)))
            tmp_path = None
            _chmod_owner_only(self.vault_path)
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def set_secret(self, ref: str | None, data: dict[str, Any]) -> str:
        """Encrypt and persist a secret dict under ``ref`` (generating an opaque ref if None)."""
        if not isinstance(data, dict):
            raise ValueError("Secret payload must be a dict.")
        secret_ref = (str(ref).strip() if ref else "") or uuid.uuid4().hex
        plaintext = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        hint = _extract_hint_from_dict(data)
        now_iso = datetime.now(timezone.utc).isoformat()

        with self._lock:
            scheme, cipher = self._encrypt_payload(plaintext)
            entries = self._load_vault_locked()
            entries[secret_ref] = {
                "scheme": scheme,
                "blob": base64.b64encode(cipher).decode("ascii"),
                "hint": hint,
                "updated_at": now_iso,
            }
            self._save_vault_locked(entries)
        return secret_ref

    def get_secret(self, ref: str | None) -> dict[str, Any] | None:
        """Decrypt and return the secret dict for ``ref``, or None if missing."""
        if not ref:
            return None
        with self._lock:
            entries = self._load_vault_locked()
            entry = entries.get(str(ref))
            if not isinstance(entry, dict):
                return None
            scheme = str(entry.get("scheme") or "")
            raw_b64 = entry.get("blob")
            if not scheme or not isinstance(raw_b64, str):
                return None
            cipher = base64.b64decode(raw_b64.encode("ascii"))
            plaintext = self._decrypt_payload(scheme, cipher)
        parsed = json.loads(plaintext.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None

    def delete_secret(self, ref: str | None) -> bool:
        """Remove a stored secret entry by ``ref``; returns True if deleted."""
        if not ref:
            return False
        with self._lock:
            entries = self._load_vault_locked()
            if str(ref) not in entries:
                return False
            del entries[str(ref)]
            self._save_vault_locked(entries)
            return True

    def has_secret(self, ref: str | None) -> bool:
        """Return True if ``ref`` exists in the local vault."""
        if not ref:
            return False
        with self._lock:
            entries = self._load_vault_locked()
            return str(ref) in entries

    def get_secret_hint(self, ref: str | None) -> str:
        """Return the safe masked hint (e.g. ``••••••ab12``) without exposing plaintext."""
        if not ref:
            return ""
        with self._lock:
            entries = self._load_vault_locked()
            entry = entries.get(str(ref))
            if not isinstance(entry, dict):
                return ""
            return str(entry.get("hint") or "••••••")
