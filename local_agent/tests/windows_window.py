"""A small real Windows program for the desktop tests. It writes what reaches it as JSON lines."""

import ctypes
import json
import sys
from ctypes import wintypes

LRESULT = ctypes.c_ssize_t
PROCEDURE = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user = ctypes.WinDLL("user32")
user.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user.DefWindowProcW.restype = LRESULT
user.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user.CallWindowProcW.restype = LRESULT
user.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p]
user.CreateWindowExW.restype = wintypes.HWND
user.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
user.SetWindowLongPtrW.restype = ctypes.c_void_p
user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user.SetFocus.argtypes = [wintypes.HWND]
user.LoadCursorW.argtypes, user.LoadCursorW.restype = [wintypes.HINSTANCE, ctypes.c_void_p], wintypes.HANDLE
BUTTONS = {0x201: ("left", True), 0x202: ("left", False), 0x204: ("right", True), 0x205: ("right", False),
           0x207: ("middle", True), 0x208: ("middle", False)}


class WindowClass(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("procedure", PROCEDURE), ("extra", ctypes.c_int), ("more", ctypes.c_int),
                ("instance", wintypes.HINSTANCE), ("icon", wintypes.HANDLE), ("cursor", wintypes.HANDLE),
                ("background", wintypes.HANDLE), ("menu", wintypes.LPCWSTR), ("name", wintypes.LPCWSTR)]


def tell(kind, **values):
    print(json.dumps({"kind": kind, **values}), flush=True)


def main():
    title, left = sys.argv[1], int(sys.argv[2])
    user.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    fields, originals, kept = {}, {}, []

    def point(value):
        return ctypes.c_short(value & 0xffff).value, ctypes.c_short(value >> 16 & 0xffff).value

    def area(window, message, word, value):
        if message in BUTTONS:
            x, y = point(value)
            tell("button", button=BUTTONS[message][0], down=BUTTONS[message][1], x=x, y=y)
        elif message == 0x200 and word & 1:
            tell("drag", x=point(value)[0], y=point(value)[1])
        elif message in (0x20a, 0x20e):
            tell("wheel", sideways=message == 0x20e, amount=ctypes.c_short(word >> 16 & 0xffff).value)
        elif message == 0x111 and word >> 16 == 0x300:
            text = ctypes.create_unicode_buffer(2000)
            user.GetWindowTextW(value, text, 2000)
            tell("text", field=fields[value], text=text.value)
        elif message in (0x100, 0x104):
            tell("key", code=word)
        elif message == 2:
            user.PostQuitMessage(0)
        return user.DefWindowProcW(window, message, word, value)

    def control(window, message, word, value):
        if message == 7:
            tell("focus", field=fields[window])
        elif message in (0x100, 0x104):
            tell("key", code=word, extended=bool(value >> 24 & 1))
        elif message in (0x101, 0x105):
            tell("key up", code=word)
        return user.CallWindowProcW(originals[window], window, message, word, value)

    area, control = PROCEDURE(area), PROCEDURE(control)
    look = WindowClass(procedure=area, name="NexTestWindow", background=6, cursor=user.LoadCursorW(None, 32512))
    user.RegisterClassW(ctypes.byref(look))
    window = user.CreateWindowExW(0, "NexTestWindow", title, 0x10CF0000, left, 60, 500, 400, None, None, None, None)
    for name, style, top in (("Notes", 0x4, 160), ("Hidden", 0x20, 205), ("Access code", 0, 240),
                             ("Fixed", 0x800, 275), ("More", 0, 310)):
        kept.append(user.CreateWindowExW(0, "STATIC", name, 0x50000000, 10, top, 90, 24, window, None, None, None))
        field = user.CreateWindowExW(0x200, "EDIT", "", 0x50010080 | style, 110, top, 340, 30 if top > 160 else 42,
                                     window, None, None, None)
        fields[field] = name
        originals[field] = user.SetWindowLongPtrW(field, -4, ctypes.cast(control, ctypes.c_void_p))
    tell("ready", window=window, fields={name: field for field, name in fields.items()})
    message = wintypes.MSG()
    while user.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
        user.TranslateMessage(ctypes.byref(message))
        user.DispatchMessageW(ctypes.byref(message))


if __name__ == "__main__":
    main()
