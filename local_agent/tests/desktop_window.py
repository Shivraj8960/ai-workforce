"""A small real program for test_real_desktop.py. It writes down everything that reaches it."""

import json
import sys

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402


def say(**event):
    print(json.dumps(event, ensure_ascii=False), flush=True)


def main(title):
    window = Gtk.Window(title=title)
    window.set_default_size(420, 320)
    window.connect("destroy", Gtk.main_quit)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    window.add(box)
    area = Gtk.DrawingArea(hexpand=True, vexpand=True)
    area.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                    | Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.SCROLL_MASK)
    area.connect("button-press-event", lambda _w, e: say(
        kind="press", button=e.button, double=e.type == Gdk.EventType._2BUTTON_PRESS, x=int(e.x_root), y=int(e.y_root)))
    area.connect("button-release-event", lambda _w, e: say(
        kind="release", button=e.button, x=int(e.x_root), y=int(e.y_root)))
    area.connect("motion-notify-event", lambda _w, e: say(
        kind="motion", held=bool(e.state & Gdk.ModifierType.BUTTON1_MASK)))
    area.connect("scroll-event", lambda _w, e: say(kind="scroll", direction=e.direction.value_nick))
    box.pack_start(area, True, True, 0)
    for name, secret in (("Notes", False), ("Access", True)):
        entry = Gtk.Entry(visibility=not secret)
        entry.get_accessible().set_name(name)
        entry.connect("changed", lambda e, name=name: say(kind="text", field=name, text=e.get_text()))
        entry.connect("focus-in-event", lambda _e, _v, name=name: say(kind="focus", field=name))
        box.pack_start(entry, False, False, 0)
        entry.connect("size-allocate", lambda e, _a, name=name: GLib.idle_add(where, e, name))
    window.connect("key-press-event", lambda _w, e: say(
        kind="key", key=Gdk.keyval_name(e.keyval), ctrl=bool(e.state & Gdk.ModifierType.CONTROL_MASK)))
    area.connect("size-allocate", lambda w, _a: GLib.idle_add(where, w, "area"))
    window.connect("configure-event", lambda *_: [where(w, n) for w, n in zip(
        box.get_children(), ("area", "Notes", "Access"))] and False)
    window.show_all()
    Gtk.main()


def where(widget, name):
    if widget.get_window():
        _, x, y = widget.get_window().get_origin()
        size = widget.get_allocation()
        # An entry reports the origin of its parent window.
        offset = (0, 0) if isinstance(widget, Gtk.DrawingArea) else (size.x, size.y)
        say(kind="place", name=name, x=x + offset[0], y=y + offset[1], width=size.width, height=size.height)
    return False


if __name__ == "__main__":
    main(sys.argv[1])
