"""Validate private Windows storage with the native security descriptor APIs."""

import ctypes
import os
import stat
from ctypes import wintypes

PVOID = ctypes.c_void_p
PPVOID = ctypes.POINTER(PVOID)
PDWORD = ctypes.POINTER(wintypes.DWORD)

_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_security = ctypes.WinDLL("advapi32", use_last_error=True)

_kernel.GetCurrentProcess.restype = wintypes.HANDLE
_kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
_kernel.LocalFree.argtypes = (PVOID,)
_kernel.LocalFree.restype = PVOID
_security.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
_security.GetTokenInformation.argtypes = (wintypes.HANDLE, ctypes.c_int, PVOID, wintypes.DWORD, PDWORD)
_security.GetNamedSecurityInfoW.argtypes = (
    wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, PPVOID, PPVOID, PPVOID, PPVOID, PPVOID,
)
_security.GetNamedSecurityInfoW.restype = wintypes.DWORD
_security.EqualSid.argtypes = (PVOID, PVOID)
_security.IsWellKnownSid.argtypes = (PVOID, ctypes.c_int)
_security.GetAce.argtypes = (PVOID, wintypes.DWORD, PPVOID)
_security.GetAclInformation.argtypes = (PVOID, PVOID, wintypes.DWORD, ctypes.c_int)

_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_ERROR_INSUFFICIENT_BUFFER = 122
_SE_FILE_OBJECT = 1
_OWNER_AND_DACL = 0x00000005
_ACL_SIZE_INFORMATION = 2
_ACCESS_ALLOWED_ACE = 0
_ACCESS_DENIED_ACE = 1
_INHERIT_ONLY_ACE = 0x08
_SYSTEM = 22
_ADMINISTRATORS = 26
_CREATOR_OWNER = 3


def _current_user() -> ctypes.Array:
    token = wintypes.HANDLE()
    if not _security.OpenProcessToken(_kernel.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD()
        _security.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(size))
        if ctypes.get_last_error() != _ERROR_INSUFFICIENT_BUFFER or not size.value:
            raise ctypes.WinError(ctypes.get_last_error())
        user = ctypes.create_string_buffer(size.value)
        if not _security.GetTokenInformation(token, _TOKEN_USER, user, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return user
    finally:
        _kernel.CloseHandle(token)


def _trusted_sid(sid: PVOID, user: PVOID) -> bool:
    return bool(sid and (
        _security.EqualSid(sid, user)
        or _security.IsWellKnownSid(sid, _SYSTEM)
        or _security.IsWellKnownSid(sid, _ADMINISTRATORS)
    ))


def _private_dacl(dacl: PVOID, user: PVOID, directory: bool) -> bool:
    # ACL_SIZE_INFORMATION contains AceCount, AclBytesInUse and AclBytesFree.
    sizes = (wintypes.DWORD * 3)()
    if not dacl or not _security.GetAclInformation(dacl, sizes, ctypes.sizeof(sizes), _ACL_SIZE_INFORMATION):
        return False
    for index in range(sizes[0]):
        ace = PVOID()
        if not _security.GetAce(dacl, index, ctypes.byref(ace)):
            return False
        # ACCESS_ALLOWED_ACE: four-byte ACE_HEADER, four-byte access mask,
        # then the SID. Unknown ACE encodings fail closed.
        header = (ctypes.c_ubyte * 2).from_address(ace.value)
        if header[0] == _ACCESS_DENIED_ACE:
            continue
        if header[0] != _ACCESS_ALLOWED_ACE:
            return False
        sid = PVOID(ace.value + 8)
        if not _trusted_sid(sid, user) and not (
            directory and header[1] & _INHERIT_ONLY_ACE and _security.IsWellKnownSid(sid, _CREATOR_OWNER)
        ):
            return False
    return True


def require_private_acl(path: str, *, directory: bool = False) -> None:
    """Require a private owner and verify grants inherited by future sidecars."""
    error = "memory storage requires a private Windows ACL for the current user"
    info = os.lstat(path)
    if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(error)
    try:
        token_user = _current_user()
        user = ctypes.cast(token_user, PPVOID)[0]
        descriptor, owner, dacl = PVOID(), PVOID(), PVOID()
        result = _security.GetNamedSecurityInfoW(
            path, _SE_FILE_OBJECT, _OWNER_AND_DACL, ctypes.byref(owner), None,
            ctypes.byref(dacl), None, ctypes.byref(descriptor),
        )
        if result:
            raise ctypes.WinError(result)
        try:
            if not _trusted_sid(owner, user) or not _private_dacl(dacl, user, directory):
                raise ValueError(error)
        finally:
            _kernel.LocalFree(descriptor)
    except OSError as exc:
        raise ValueError(error) from exc
