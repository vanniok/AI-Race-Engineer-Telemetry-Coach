# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Project-local Garage 61 credentials encrypted for the current Windows user.

Only DPAPI ciphertext is persisted. Tests can inject a protect/unprotect codec.
Use ``python -m credential_store --save`` for a hidden token prompt, or
``--check-only`` to print only configured/not_configured.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import getpass
import os
from pathlib import Path
import re
import sys
import tempfile
import warnings

from runtime_paths import app_root

PROJECT_DIR = app_root()
DEFAULT_CREDENTIAL_PATH = PROJECT_DIR / "data" / "credentials" / "garage61.dpapi"
_MAGIC = b"G61DPAPI\x00\x01"
MAX_TOKEN_BYTES = 4096
MAX_CREDENTIAL_BYTES = 64 * 1024


class CredentialStoreError(RuntimeError):
    """Sanitized error safe for user-facing messages."""


def local_path(value: str | Path) -> Path:
    """Reject lexical escapes and resolved symlinks/junctions outside project."""
    try:
        candidate = Path(value)
        lexical = Path(os.path.abspath(candidate if candidate.is_absolute() else PROJECT_DIR / candidate))
        if not lexical.is_relative_to(PROJECT_DIR):
            raise ValueError
        resolved = lexical.resolve()
        if not resolved.is_relative_to(PROJECT_DIR):
            raise ValueError
        return resolved
    except (OSError, ValueError, TypeError, RuntimeError):
        raise CredentialStoreError("Credential storage must stay inside the project folder.") from None


def validate_token(token: str) -> str:
    """Validate RFC 6750 bearer syntax without reflecting rejected input."""
    if not isinstance(token, str):
        raise CredentialStoreError("Enter a valid Garage 61 personal access token.")
    token = token.strip()
    if not token or len(token) > MAX_TOKEN_BYTES or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
        raise CredentialStoreError("Enter a valid Garage 61 personal access token.")
    return token


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


class WindowsDPAPICodec:
    """DPAPI user scope with UI prohibited; no machine-wide/plaintext fallback."""

    def _crypt(self, value: bytes, *, decrypt: bool) -> bytes:
        if sys.platform != "win32":
            raise CredentialStoreError("Encrypted credential storage requires Windows DPAPI.")
        if not isinstance(value, bytes) or not value or len(value) > MAX_CREDENTIAL_BYTES:
            raise CredentialStoreError("The encrypted Garage 61 credential is invalid.")
        output = _DataBlob()
        buffer = (ctypes.c_ubyte * len(value)).from_buffer_copy(value)
        incoming = _DataBlob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
        kernel32 = None
        try:
            crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            protect = crypt32.CryptProtectData
            protect.argtypes = [ctypes.POINTER(_DataBlob), wintypes.LPCWSTR, ctypes.c_void_p,
                                ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob)]
            protect.restype = wintypes.BOOL
            unprotect = crypt32.CryptUnprotectData
            unprotect.argtypes = [ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
                                  ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob)]
            unprotect.restype = wintypes.BOOL
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p
            if decrypt:
                success = unprotect(ctypes.byref(incoming), None, None, None, None, 1, ctypes.byref(output))
            else:
                success = protect(ctypes.byref(incoming), "Garage 61 personal access token", None,
                                  None, None, 1, ctypes.byref(output))
            if not success or not output.pbData or output.cbData > MAX_CREDENTIAL_BYTES:
                raise CredentialStoreError("Windows could not unlock the Garage 61 credential for this user."
                                           if decrypt else "Windows could not encrypt the Garage 61 credential.")
            return ctypes.string_at(output.pbData, output.cbData)
        except CredentialStoreError:
            raise
        except Exception:
            raise CredentialStoreError("Windows DPAPI credential protection is unavailable.") from None
        finally:
            ctypes.memset(buffer, 0, len(value))
            if output.pbData and kernel32 is not None:
                ctypes.memset(output.pbData, 0, output.cbData)
                kernel32.LocalFree(output.pbData)

    def protect(self, value: bytes) -> bytes:
        return self._crypt(value, decrypt=False)

    def unprotect(self, value: bytes) -> bytes:
        return self._crypt(value, decrypt=True)


class CredentialStore:
    def __init__(self, path: str | Path | None = None, codec=None):
        self.path = local_path(DEFAULT_CREDENTIAL_PATH if path is None else path)
        self._codec = WindowsDPAPICodec() if codec is None else codec

    def __repr__(self) -> str:
        return "<CredentialStore encrypted credential storage>"

    def save_token(self, token: str) -> None:
        token = validate_token(token)
        temporary = None
        try:
            # Encrypt before opening any file; interrupted writes contain ciphertext.
            try:
                ciphertext = self._codec.protect(token.encode("ascii"))
            except Exception:
                raise CredentialStoreError("Windows could not encrypt the Garage 61 credential.") from None
            if not isinstance(ciphertext, bytes) or not ciphertext or len(ciphertext) > MAX_CREDENTIAL_BYTES - len(_MAGIC):
                raise CredentialStoreError("Windows could not encrypt the Garage 61 credential.")
            path = local_path(self.path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path = local_path(path)
            with tempfile.NamedTemporaryFile(mode="wb", prefix=".garage61-", suffix=".dpapi",
                                             dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(_MAGIC + ciphertext)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(local_path(temporary), local_path(path))
        except CredentialStoreError:
            raise
        except Exception:
            raise CredentialStoreError("Could not save the encrypted Garage 61 credential.") from None
        finally:
            if temporary is not None:
                try:
                    local_path(temporary).unlink(missing_ok=True)
                except (OSError, CredentialStoreError):
                    pass

    def load_token(self) -> str | None:
        try:
            path = local_path(self.path)
            if not path.exists():
                return None
            with path.open("rb") as stream:
                payload = stream.read(MAX_CREDENTIAL_BYTES + 1)
            if len(payload) > MAX_CREDENTIAL_BYTES or not payload.startswith(_MAGIC) or len(payload) == len(_MAGIC):
                raise CredentialStoreError("The encrypted Garage 61 credential is invalid; enter it again.")
            try:
                plain = self._codec.unprotect(payload[len(_MAGIC):])
            except Exception:
                raise CredentialStoreError("Could not unlock the Garage 61 credential for this Windows user.") from None
            if not isinstance(plain, bytes) or len(plain) > MAX_TOKEN_BYTES:
                raise CredentialStoreError("The encrypted Garage 61 credential is invalid; enter it again.")
            return validate_token(plain.decode("ascii"))
        except CredentialStoreError:
            raise
        except Exception:
            raise CredentialStoreError("Could not unlock the Garage 61 credential for this Windows user.") from None

    def delete_token(self) -> None:
        try:
            local_path(self.path).unlink(missing_ok=True)
        except CredentialStoreError:
            raise
        except Exception:
            raise CredentialStoreError("Could not remove the encrypted Garage 61 credential.") from None

    def is_configured(self) -> bool:
        return self.load_token() is not None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Manage the project-local, Windows-encrypted Garage 61 token.")
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--save", action="store_true", help="Enter a token using a hidden prompt.")
    actions.add_argument("--delete", action="store_true", help="Remove this project's encrypted token.")
    actions.add_argument("--check-only", action="store_true", help="Print only configured or not_configured.")
    args = parser.parse_args(argv)
    try:
        store = CredentialStore()
        if args.check_only:
            print("configured" if store.is_configured() else "not_configured")
        elif args.delete:
            store.delete_token()
            print("Encrypted Garage 61 credential removed.")
        else:
            # Disallow getpass's fallback to an input mode that echoes the token.
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                token = getpass.getpass("Garage 61 personal access token (hidden): ")
            store.save_token(token)
            print("Garage 61 credential saved with Windows DPAPI.")
        return 0
    except (CredentialStoreError, getpass.GetPassWarning, EOFError, KeyboardInterrupt):
        if args.check_only:
            print("not_configured")
        else:
            print("Credential operation failed. Use a hidden terminal prompt under your Windows account.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
