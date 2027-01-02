"""Files and folders that only the person who runs the Local Agent can open.

Linux and macOS use file modes. Windows ignores those, so there the access list is set and
read: only this person, the system and administrators may appear in it.
"""

import os
import re
import stat


def is_private(path):
    """`path` must not be a link. Callers check that first."""
    if os.name == "nt":
        return _windows_list_is_private(_windows_access_list(path), _windows_user())
    return not stat.S_IMODE(os.stat(path, follow_symlinks=False).st_mode) & 0o077


def make_private(path):
    if os.name == "nt":
        _windows_restrict(path)
    else:
        os.chmod(path, 0o700 if os.path.isdir(path) else 0o600)


def make_folder(path):
    """Create a private folder. One that exists already is left as it is, for the caller to check."""
    if not os.path.lexists(path):
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        make_private(path)


_ENTRY = re.compile(r"\(([^()]*(?:\([^()]*\))*[^()]*)\)")
# The system, administrators, the owner of the file, and the placeholder for whoever creates one.
_TRUSTED = {"SY", "BA", "OW", "CO", "S-1-5-18", "S-1-5-32-544", "S-1-3-4", "S-1-3-0"}


def _windows_list_is_private(access_list, user):
    """Read an access list in the text form of Windows, such as D:P(A;;FA;;;SY)(A;;FA;;;BA)."""
    control = access_list.partition("(")[0]
    if not access_list.startswith("D:") or "NO_ACCESS_CONTROL" in control:
        return False  # No list at all means that everybody has access.
    entries = access_list[len(control):]
    if _ENTRY.sub("", entries).strip("\x00"):
        return False  # Something that this code does not understand.
    for entry in _ENTRY.findall(entries):
        fields = entry.split(";")
        if len(fields) < 6:
            return False
        if fields[0] in {"D", "OD", "XD"}:  # Takes access away.
            continue
        if fields[5] not in _TRUSTED | user:
            return False
    return True


def _windows():
    import ctypes
    from ctypes import wintypes

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    pointer = ctypes.POINTER
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    security.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, pointer(wintypes.HANDLE)]
    security.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, pointer(wintypes.DWORD)]
    security.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, pointer(ctypes.c_void_p)]
    security.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, pointer(ctypes.c_void_p), ctypes.c_void_p]
    security.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, pointer(ctypes.c_void_p), ctypes.c_void_p]
    security.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, pointer(ctypes.c_void_p)]
    security.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    return ctypes, wintypes, security, kernel


_FILE, _DACL, _PROTECTED, _REVISION = 1, 0x4, 0x80000000, 1


def _text_of(descriptor):
    ctypes, _, security, kernel = _windows()
    text = ctypes.c_void_p()
    if not security.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, _REVISION, _DACL, ctypes.byref(text), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.wstring_at(text.value)
    finally:
        kernel.LocalFree(text)


def _descriptor(text):
    ctypes, _, security, _ = _windows()
    descriptor = ctypes.c_void_p()
    if not security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            text, _REVISION, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return descriptor


def _windows_access_list(path):
    ctypes, _, security, kernel = _windows()
    descriptor = ctypes.c_void_p()
    error = security.GetNamedSecurityInfoW(
        str(path), _FILE, _DACL, None, None, None, None, ctypes.byref(descriptor))
    if error:
        raise ctypes.WinError(error)
    try:
        return _text_of(descriptor)
    finally:
        kernel.LocalFree(descriptor)


def _windows_user():
    """The ID of this person, in every way in which an access list can write it."""
    ctypes, wintypes, security, kernel = _windows()
    token = wintypes.HANDLE()
    if not security.OpenProcessToken(kernel.GetCurrentProcess(), 0x8, ctypes.byref(token)):  # TOKEN_QUERY
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        buffer, size = ctypes.create_string_buffer(256), wintypes.DWORD()
        if not security.GetTokenInformation(token, 1, buffer, len(buffer), ctypes.byref(size)):  # TokenUser
            raise ctypes.WinError(ctypes.get_last_error())
        text = ctypes.c_void_p()
        if not security.ConvertSidToStringSidW(
                ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            user = ctypes.wstring_at(text.value)
        finally:
            kernel.LocalFree(text)
    finally:
        kernel.CloseHandle(token)
    # Windows shortens the IDs of some built-in accounts, such as LA for the administrator.
    descriptor = _descriptor(f"D:(A;;FA;;;{user})")
    try:
        return {user, _ENTRY.findall(_text_of(descriptor))[0].split(";")[5]}
    finally:
        kernel.LocalFree(descriptor)


def _windows_restrict(path):
    user = next(iter(_windows_user()))
    # A folder passes its list on to everything that is created in it.
    inherit = "OICI" if os.path.isdir(path) else ""
    _windows_set_access_list(path, "D:P" + "".join(f"(A;{inherit};FA;;;{who})" for who in ("SY", "BA", user)))


def _windows_set_access_list(path, text):
    ctypes, _, security, kernel = _windows()
    descriptor = _descriptor(text)
    try:
        # Sets exactly this list. SetNamedSecurityInfoW would also look at the folder above.
        if not security.SetFileSecurityW(str(path), _DACL | _PROTECTED, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.LocalFree(descriptor)
