"""Cross-platform secure credential storage (Windows DPAPI / macOS Keychain / Fernet fallback).

Passwords are NEVER stored in plaintext in source code, config files, or logs.
"""

from __future__ import annotations

import base64
import ctypes
import getpass
import hashlib
import json
import os
import platform
import subprocess
import uuid
from pathlib import Path
from typing import Dict, Optional

SERVICE_NAME = "CampusGuard.Credentials"


def get_app_data_dir() -> Path:
    """Return a per-user persistent directory for encrypted secrets and local state."""
    system = platform.system()
    if system == "Windows":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        target = base / "CampusGuard"
    elif system == "Darwin":
        target = Path.home() / "Library" / "Application Support" / "CampusGuard"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        target = base / "campus_guard"
    target.mkdir(parents=True, exist_ok=True)
    return target


def mask_account(account: str) -> str:
    if not account:
        return "<empty>"
    if len(account) <= 4:
        return "*" * len(account)
    return f"{account[:3]}{'*' * (len(account) - 5)}{account[-2:]}"


# ---------------------------------------------------------------------------
# Windows DPAPI backend (bound to current Windows user & machine)
# ---------------------------------------------------------------------------

class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_protect(plaintext: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    in_buf = ctypes.create_string_buffer(plaintext, len(plaintext))
    in_blob = _DATA_BLOB(len(plaintext), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()

    # CRYPTPROTECT_UI_FORBIDDEN = 0x1
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "CampusGuard",
        None,
        None,
        None,
        0x1,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise RuntimeError(f"Windows DPAPI CryptProtectData failed (err={ctypes.GetLastError()})")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(ciphertext: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    in_buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    in_blob = _DATA_BLOB(len(ciphertext), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()

    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0x1,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise RuntimeError(f"Windows DPAPI CryptUnprotectData failed (err={ctypes.GetLastError()})")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


# ---------------------------------------------------------------------------
# macOS Keychain backend
# ---------------------------------------------------------------------------

def _macos_keychain_set(key: str, secret: str) -> None:
    subprocess.run(
        [
            "security",
            "add-generic-password",
            "-U",
            "-s",
            SERVICE_NAME,
            "-a",
            key,
            "-w",
            secret,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )


def _macos_keychain_get(key: str) -> Optional[str]:
    proc = subprocess.run(
        [
            "security",
            "find-generic-password",
            "-s",
            SERVICE_NAME,
            "-a",
            key,
            "-w",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _macos_keychain_delete(key: str) -> None:
    subprocess.run(
        ["security", "delete-generic-password", "-s", SERVICE_NAME, "-a", key],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


# ---------------------------------------------------------------------------
# Fernet fallback backend (Linux / non-DPAPI environments)
# ---------------------------------------------------------------------------

def _derive_machine_fernet_key() -> bytes:
    seed = f"{platform.node()}|{getpass.getuser()}|{uuid.getnode()}|{SERVICE_NAME}".encode("utf-8")
    digest = hashlib.pbkdf2_hmac("sha256", seed, b"campus-guard-v1-salt", 200_000, dklen=32)
    return base64.urlsafe_b64encode(digest)


def _fernet_encrypt(plaintext: bytes) -> bytes:
    from cryptography.fernet import Fernet

    return Fernet(_derive_machine_fernet_key()).encrypt(plaintext)


def _fernet_decrypt(ciphertext: bytes) -> bytes:
    from cryptography.fernet import Fernet

    return Fernet(_derive_machine_fernet_key()).decrypt(ciphertext)


# ---------------------------------------------------------------------------
# Public SecretVault API
# ---------------------------------------------------------------------------

class SecretVault:
    """Unified secure secret store across Windows, macOS, and Linux."""

    def __init__(self, data_dir: Optional[Path] = None) -> None:
        self.data_dir = data_dir or get_app_data_dir()
        self.vault_file = self.data_dir / "secrets.enc"
        self.system = platform.system()

    @property
    def backend_name(self) -> str:
        if self.system == "Windows":
            return "Windows DPAPI"
        if self.system == "Darwin":
            return "macOS Keychain"
        return "PBKDF2-Fernet"

    def _load_blob_dict(self) -> Dict[str, str]:
        if not self.vault_file.exists():
            return {}
        raw = self.vault_file.read_bytes()
        if not raw:
            return {}
        try:
            if self.system == "Windows":
                decrypted = _dpapi_unprotect(base64.b64decode(raw))
            else:
                decrypted = _fernet_decrypt(raw)
            data = json.loads(decrypted.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_blob_dict(self, data: Dict[str, str]) -> None:
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        if self.system == "Windows":
            encrypted = base64.b64encode(_dpapi_protect(payload))
        else:
            encrypted = _fernet_encrypt(payload)
        tmp = self.vault_file.with_suffix(".enc.tmp")
        tmp.write_bytes(encrypted)
        if self.system != "Windows":
            os.chmod(tmp, 0o600)
        tmp.replace(self.vault_file)

    def set_secret(self, key: str, value: str) -> None:
        if self.system == "Darwin":
            try:
                _macos_keychain_set(key, value)
                return
            except Exception:
                pass
        data = self._load_blob_dict()
        data[key] = value
        self._save_blob_dict(data)

    def get_secret(self, key: str) -> str:
        if self.system == "Darwin":
            val = _macos_keychain_get(key)
            if val is not None:
                return val
        return self._load_blob_dict().get(key, "")

    def delete_secret(self, key: str) -> None:
        if self.system == "Darwin":
            _macos_keychain_delete(key)
        data = self._load_blob_dict()
        if key in data:
            del data[key]
            self._save_blob_dict(data)

    def set_campus_credentials(self, username: str, password: str) -> None:
        self.set_secret("campus_username", username.strip())
        self.set_secret("campus_password", password)

    def get_campus_credentials(self) -> tuple[str, str]:
        return self.get_secret("campus_username"), self.get_secret("campus_password")

    def set_checkin_token(self, token: str) -> None:
        self.set_secret("checkin_token", token)

    def get_checkin_token(self) -> str:
        return self.get_secret("checkin_token")
