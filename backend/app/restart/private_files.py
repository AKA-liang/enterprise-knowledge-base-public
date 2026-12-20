"""Private local key files: reject links and verify actual OS permissions."""

import ctypes
import os
import re
import stat
import subprocess
from functools import cache
from pathlib import Path

from app.core.errors import ApiError


@cache
def current_sid():
    try:
        output = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"])
    except subprocess.SubprocessError as exc:
        raise OSError("Current account SID unavailable.") from exc
    match = re.search(rb"S-1-5-(?:\d+-)*\d+", output)
    if not match:
        raise OSError("Current account SID unavailable.")
    return match[0].decode("ascii")


def windows_acl(path):
    from ctypes import wintypes

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get = security.GetNamedSecurityInfoW
    get.argtypes = [wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD] + [ctypes.c_void_p] * 5
    get.restype = wintypes.DWORD
    convert = security.ConvertSecurityDescriptorToStringSecurityDescriptorW
    convert.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    convert.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    descriptor, text = ctypes.c_void_p(), wintypes.LPWSTR()
    try:
        if get(str(path), 1, 4, None, None, None, None, ctypes.byref(descriptor)):
            raise OSError("Key permission information unavailable.")
        if not convert(descriptor, 1, 4, ctypes.byref(text), None):
            raise OSError("Key permission information unavailable.")
        return text.value
    finally:
        if text:
            kernel.LocalFree(ctypes.cast(text, ctypes.c_void_p))
        if descriptor:
            kernel.LocalFree(descriptor)


def no_links(path):
    path = Path(path).absolute()
    if any(p.is_symlink() or os.path.isjunction(p) for p in (path, *path.parents)):
        raise OSError("Key storage cannot use links.")
    return path.resolve()


def verify_private(path):
    path = no_links(path)
    info = path.stat()
    if not (path.is_file() or path.is_dir()) or path.is_file() and info.st_nlink != 1:
        raise OSError("Private regular storage required.")
    if os.name == "nt":
        entries = [entry.split(";") for entry in re.findall(r"\(([^)]+)\)", windows_acl(path))]
        allowed = {current_sid(), "SY", "S-1-5-18"}
        grants = [entry for entry in entries if entry[0] == "A"]
        if not grants or any(len(e) != 6 or e[-1] not in allowed for e in grants):
            raise OSError("Key storage grants access to other accounts.")
        if any(entry[0] not in {"A", "D"} for entry in entries):
            raise OSError("Unrecognized key storage access rule.")
    elif info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise OSError("Key storage must be owned by this account with private permissions.")


def restrict_new(path):
    """Only call for an empty file or directory just created by this operation."""
    path = no_links(path)
    if os.name == "nt":
        inheritance = "(OI)(CI)" if path.is_dir() else ""
        try:
            subprocess.run(
                [
                    "icacls",
                    str(path),
                    "/inheritance:r",
                    "/grant:r",
                    f"*{current_sid()}:{inheritance}F",
                    f"*S-1-5-18:{inheritance}F",
                ],
                check=True,
                capture_output=True,
            )
        except subprocess.SubprocessError as exc:
            raise OSError("Private key permissions could not be established.") from exc
    else:
        path.chmod(0o700 if path.is_dir() else 0o600)
    verify_private(path)


def key_unavailable():
    return ApiError(503, "BACKUP_KEY_UNAVAILABLE", "A valid private backup keyring is required.")
