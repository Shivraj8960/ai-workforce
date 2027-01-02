"""The control that has the keyboard focus in Windows, read through UI Automation.

Positions of the methods come from uiautomationclient.h and never change: that is how COM works.
"""

import ctypes
import threading
import uuid
from ctypes import wintypes

_CONTROL_TYPE, _KIND, _NAME, _FOCUSED, _ENABLED, _ID, _HELP, _PASSWORD = (
    30003, 30004, 30005, 30008, 30010, 30011, 30013, 30019)
_IDENTITY, _VALUE, _READ_ONLY = 30000, 30045, 30046
_EDIT, _DOCUMENT = 50004, 50030
_RELEASE, _FOCUSED_ELEMENT, _PROPERTY = 2, 8, 11
_this_thread = threading.local()


class _Variant(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ushort), ("reserved", ctypes.c_ushort * 3),
                ("value", ctypes.c_void_p), ("more", ctypes.c_void_p)]


def _ole():
    ole, automation = ctypes.WinDLL("ole32"), ctypes.WinDLL("oleaut32")
    ole.CoCreateInstance.argtypes = [
        ctypes.c_char_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
    ole.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    automation.VariantClear.argtypes = [ctypes.POINTER(_Variant)]
    automation.SafeArrayUnaccessData.argtypes = [ctypes.c_void_p]
    automation.SafeArrayAccessData.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    automation.SafeArrayGetUBound.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(wintypes.LONG)]
    return ole, automation


def _numbers(array):
    _, automation = _ole()
    data, last = ctypes.c_void_p(), wintypes.LONG()
    if (automation.SafeArrayGetUBound(array, 1, ctypes.byref(last)) < 0
            or automation.SafeArrayAccessData(array, ctypes.byref(data)) < 0):
        return None
    try:
        return tuple(ctypes.cast(data, ctypes.POINTER(wintypes.LONG))[:last.value + 1])
    finally:
        automation.SafeArrayUnaccessData(array)


class _Object:
    """A COM object. It is released together with this one."""

    def __init__(self, pointer):
        self.pointer = pointer

    def call(self, position, types, *arguments):
        table = ctypes.cast(self.pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        method = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *types)(table[position])
        result = method(self.pointer, *arguments)
        if result < 0:
            raise OSError("Windows could not read the focused control.")

    def __del__(self):
        table = ctypes.cast(self.pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(table[_RELEASE])(self.pointer)


def _automation():
    ole, _ = _ole()
    if not getattr(_this_thread, "ready", False):
        # Windows keeps this until the thread ends. An error means that it was done before.
        ole.CoInitializeEx(None, 0)
        _this_thread.ready = True
    found = ctypes.c_void_p()
    if ole.CoCreateInstance(
            uuid.UUID("ff48dba4-60ef-4201-aa87-54103eef594e").bytes_le, None, 1,
            uuid.UUID("30cbe57d-d9d0-452a-ab13-7ac5ac4825ee").bytes_le, ctypes.byref(found)) < 0:
        raise OSError("UI Automation is unavailable.")
    return _Object(found)


class Field:
    def __init__(self, element):
        self._element = element
        # The numbers that Windows gives this control and no other one on the desktop.
        self.identity = self._read(_IDENTITY)
        if not self.identity:
            raise OSError("Windows did not say which control has the focus.")

    def _read(self, which):
        value = _Variant()
        # False: where a program says nothing, take what Windows has as its default.
        self._element.call(_PROPERTY, [ctypes.c_int, wintypes.BOOL, ctypes.POINTER(_Variant)],
                           which, False, ctypes.byref(value))
        try:
            data = value.value or 0
            if value.type == 3:  # A whole number.
                return ctypes.c_int(data & 0xffffffff).value
            if value.type == 11:
                return bool(data & 0xffff)
            if value.type == 8:
                return ctypes.wstring_at(data) if data else ""
            if value.type == 0x2003:
                return _numbers(data)
            return None
        finally:
            _ole()[1].VariantClear(ctypes.byref(value))

    def is_editable(self):
        """Every answer has to be there: a missing one is no permission."""
        return (self._read(_CONTROL_TYPE) in {_EDIT, _DOCUMENT} and self._read(_FOCUSED) is True
                and self._read(_ENABLED) is True and self._read(_PASSWORD) is False
                and self._read(_READ_ONLY) is False)

    def descriptions(self):
        return [self._read(which) or "" for which in (_NAME, _ID, _HELP, _KIND)]

    def text(self):
        return self._read(_VALUE) or ""

    def __eq__(self, other):
        return self.identity == other.identity if isinstance(other, Field) else NotImplemented

    __hash__ = None


def available():
    try:
        _automation()
        return True
    except (OSError, AttributeError):
        return False


def focused():
    """The focused control, or None."""
    automation, found = _automation(), ctypes.c_void_p()
    automation.call(_FOCUSED_ELEMENT, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(found))
    return Field(_Object(found)) if found else None
