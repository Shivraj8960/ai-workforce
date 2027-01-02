"""Work inside one folder without ever following a link out of it.

Each system has its own way to make sure that nobody exchanges a folder while it is in use.
Linux and macOS open everything relative to a folder that is open already. Windows cannot do
that. There the folders on the way are kept open, which stops anyone from renaming or
replacing them, and every link is refused.
"""

import os
import re
import stat
from contextlib import contextmanager


NO_FOLLOW = getattr(os, "O_NOFOLLOW", 0)
BINARY = getattr(os, "O_BINARY", 0)


class PosixFolder:
    _FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | NO_FOLLOW

    def __init__(self, root):
        self._fd = os.open(root, self._FLAGS)

    def enter(self, name):
        inner = os.open(name, self._FLAGS, dir_fd=self._fd)
        os.close(self._fd)
        self._fd = inner

    def close(self):
        os.close(self._fd)

    def names(self):
        return os.listdir(self._fd)

    def info(self, name):
        return os.stat(name, dir_fd=self._fd, follow_symlinks=False)

    def is_private(self):
        return not os.fstat(self._fd).st_mode & 0o077

    def open(self, name):
        return os.open(name, os.O_RDONLY | NO_FOLLOW, dir_fd=self._fd)

    def create(self, name):
        return os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NO_FOLLOW, 0o600, dir_fd=self._fd)

    def make_folder(self, name):
        os.mkdir(name, mode=0o700, dir_fd=self._fd)

    def publish(self, temporary, name):
        """Give a finished file its name. Raises FileExistsError if the name is taken."""
        os.link(temporary, name, src_dir_fd=self._fd, dst_dir_fd=self._fd, follow_symlinks=False)
        self.remove(temporary)

    def remove(self, name):
        os.unlink(name, dir_fd=self._fd)

    def move(self, name, target, new_name):
        os.rename(name, new_name, src_dir_fd=self._fd, dst_dir_fd=target._fd)

    def sync(self):
        os.fsync(self._fd)


@contextmanager
def _without_paths():
    """Errors go back to NEX AI, so they must not name folders of this person."""
    try:
        yield
    except OSError as exc:
        raise type(exc)(exc.errno, exc.strerror) from None


class WindowsFolder:
    def __init__(self, root):
        root = str(root)
        # With this prefix Windows takes names as they are: no short forms, devices or limits on length.
        if not root.startswith("\\\\?\\"):
            root = "\\\\?\\UNC" + root[1:] if root.startswith("\\\\") else "\\\\?\\" + root
        self._path, self._handles = root, []
        self._hold(root)

    @staticmethod
    def _open(path, *, folder):
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        read, share_read_write, existing = 0x80000000, 0x3, 3
        link_itself, folders_too = 0x00200000, 0x02000000
        # Others may not delete or rename it while it is open.
        handle = kernel.CreateFileW(
            path, read, share_read_write, None, existing, link_itself | (folders_too if folder else 0), None)
        if handle == wintypes.HANDLE(-1).value:
            error = ctypes.WinError(ctypes.get_last_error())
            raise type(error)(error.errno, error.strerror)
        return handle

    @staticmethod
    def _release(handle):
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle(handle)

    @staticmethod
    def _is_link(info):
        # Junctions are not symbolic links for Python, but lead elsewhere all the same.
        return bool(info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)

    def _hold(self, path):
        handle = self._open(path, folder=True)
        try:
            with _without_paths():
                info = os.lstat(path)
            if self._is_link(info) or not stat.S_ISDIR(info.st_mode):
                raise NotADirectoryError(20, "Not a folder")
        except BaseException:
            self._release(handle)
            raise
        self._handles.append(handle)
        self._path = path

    def _at(self, name):
        return self._path + "\\" + name

    def enter(self, name):
        self._hold(self._at(name))

    def close(self):
        while self._handles:
            self._release(self._handles.pop())

    def names(self):
        with _without_paths():
            return os.listdir(self._path)

    def info(self, name):
        with _without_paths():
            info = os.lstat(self._at(name))
        if self._is_link(info):
            raise OSError(40, "A link is not available")
        return info

    def is_private(self):
        from .private_files import is_private
        with _without_paths():
            return is_private(self._path)

    def open(self, name):
        import msvcrt
        handle = self._open(self._at(name), folder=False)
        try:
            self.info(name)
            return msvcrt.open_osfhandle(handle, os.O_RDONLY)
        except BaseException:
            self._release(handle)
            raise

    def create(self, name):
        with _without_paths():
            return os.open(self._at(name), os.O_WRONLY | os.O_CREAT | os.O_EXCL | BINARY, 0o600)

    def make_folder(self, name):
        from .private_files import make_private
        with _without_paths():
            os.mkdir(self._at(name), 0o700)
            make_private(self._at(name))

    def publish(self, temporary, name):
        # Unlike on other systems, this never replaces a file.
        with _without_paths():
            os.rename(self._at(temporary), self._at(name))

    def remove(self, name):
        with _without_paths():
            os.unlink(self._at(name))

    def move(self, name, target, new_name):
        with _without_paths():
            os.rename(self._at(name), target._at(new_name))

    def sync(self):
        """Windows writes folders on its own."""


Folder = WindowsFolder if os.name == "nt" else PosixFolder

_DEVICE = re.compile(r"(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9¹²³])(?:\..*)?\Z", re.IGNORECASE)


def usable_on_windows(name):
    """Windows gives other meanings to some names, such as file:stream, NUL, or NEX-TR~1 for a longer one."""
    return not (re.search(r'[<>:"|?*\x00-\x1f]', name) or name[-1:] in {".", " "}
                or _DEVICE.match(name) or re.search(r"~[0-9]", name))
