"""No-follow, workspace-confined text and file operations."""

import os
import re
import secrets
import stat
from contextlib import contextmanager
from pathlib import Path

from .folders import BINARY, NO_FOLLOW, Folder, usable_on_windows
from .private_files import is_private, make_private


MAX_TEXT_BYTES = 16 * 1024
MAX_FILE_BYTES = 10 * 1024 * 1024
TRASH = ".nex-trash"
SENSITIVE_PARTS = {
    ".ssh", ".gnupg", ".aws", ".azure", ".config", ".nex-trash",
    "credentials", "passwords", "keyrings", "browser", "profiles", "wallet",
}


class FileOperationError(RuntimeError):
    pass


def validate_relative_path(value: str) -> tuple[str, ...]:
    if value == ".":
        return ()
    if (not isinstance(value, str) or not value or len(value) > 1024
            or value.startswith("/") or "\\" in value or "\x00" in value):
        raise FileOperationError("Invalid workspace-relative path")
    parts = tuple(value.split("/"))
    if any(part in {"", ".", ".."} for part in parts):
        raise FileOperationError("Invalid workspace-relative path")
    if os.name == "nt" and not all(map(usable_on_windows, parts)):
        raise FileOperationError("This name cannot be used on Windows")
    # Windows and macOS do not tell capital letters apart, whatever way they are written.
    if any(
        part.casefold() in SENSITIVE_PARTS
        or part.casefold().startswith((".env", "id_rsa", "id_ed25519"))
        for part in parts
    ):
        raise FileOperationError("Sensitive paths are not available")
    return parts


class WorkspaceFiles:
    def __init__(self, root: Path):
        root = Path(root).expanduser()
        if not root.is_absolute():
            raise FileOperationError("Workspace must be an absolute path")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if root.is_symlink() or not root.is_dir():
            raise FileOperationError("Workspace must be a real directory")
        make_private(root)
        self.root = root.resolve(strict=True)
        if not is_private(self.root):
            raise FileOperationError("Workspace permissions must be private")

    @contextmanager
    def _folder(self, parts):
        folder = Folder(self.root)
        try:
            for part in parts:
                folder.enter(part)
            yield folder
        finally:
            folder.close()

    def _parent(self, parts):
        if not parts:
            raise FileOperationError("A file path is required")
        return self._folder(parts[:-1])

    @staticmethod
    def _read(fd, maximum, message="File exceeds the operation size limit"):
        """Read a private regular file and close it."""
        with os.fdopen(fd, "rb", buffering=0) as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise FileOperationError("Only private regular files are available")
            data = bytearray()
            while info.st_size <= maximum and len(data) <= maximum:
                chunk = stream.read(min(65536, maximum + 1 - len(data)))
                if not chunk:
                    return bytes(data)
                data += chunk
            raise FileOperationError(message)

    @classmethod
    def _check(cls, folder, name):
        fd = folder.open(name)
        try:
            info = os.fstat(fd)
        finally:
            os.close(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise FileOperationError("Only private regular files are available")
        if info.st_size > MAX_FILE_BYTES:
            raise FileOperationError("File exceeds the operation size limit")

    @staticmethod
    def _must_be_free(folder, name, message):
        try:
            folder.info(name)
        except FileNotFoundError:
            return
        raise FileOperationError(message)

    def list(self, relative_path: str):
        result = []
        with self._folder(validate_relative_path(relative_path)) as folder:
            for name in sorted(folder.names()):
                if name.startswith(".") or name.casefold() in SENSITIVE_PARTS:
                    continue
                try:
                    info = folder.info(name)
                except OSError:
                    continue
                if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                    continue
                result.append({
                    "name": name[:255],
                    "kind": "directory" if stat.S_ISDIR(info.st_mode) else "file",
                    "size": info.st_size if stat.S_ISREG(info.st_mode) else None,
                })
                if len(result) >= 200:
                    break
        return result

    def read(self, relative_path: str):
        data = self.read_bytes(relative_path, MAX_TEXT_BYTES)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise FileOperationError("Only UTF-8 text files are available") from None

    def read_bytes(self, relative_path: str, maximum=MAX_FILE_BYTES):
        parts = validate_relative_path(relative_path)
        with self._parent(parts) as folder:
            return self._read(folder.open(parts[-1]), maximum)

    def write_bytes_new(self, relative_path: str, data: bytes):
        parts = validate_relative_path(relative_path)
        if not isinstance(data, bytes):
            raise FileOperationError("Invalid file content")
        return self._write_new(parts, data)

    @staticmethod
    def read_external_file(path, maximum):
        message = "Downloaded file exceeds its safe limits"
        info = Path(path).lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
            raise FileOperationError(message)
        return WorkspaceFiles._read(os.open(path, os.O_RDONLY | NO_FOLLOW | BINARY), maximum, message)

    def write_new(self, relative_path: str, content: str):
        parts = validate_relative_path(relative_path)
        if not isinstance(content, str) or "\x00" in content:
            raise FileOperationError("Invalid UTF-8 text content")
        data = content.encode("utf-8")
        if len(data) > MAX_TEXT_BYTES:
            raise FileOperationError("Text file exceeds the 16 KiB limit")
        return self._write_new(parts, data)

    def copy(self, source: str, destination: str):
        data = self.read_bytes(source)
        return self._write_new(validate_relative_path(destination), data)

    def move(self, source: str, destination: str):
        src = validate_relative_path(source)
        dst = validate_relative_path(destination)
        with self._parent(src) as src_folder, self._parent(dst) as dst_folder:
            self._check(src_folder, src[-1])
            self._must_be_free(dst_folder, dst[-1], "Destination already exists")
            src_folder.move(src[-1], dst_folder, dst[-1])
            src_folder.sync()
            dst_folder.sync()
        return {"source": source, "destination": destination}

    @contextmanager
    def _trash(self):
        with self._folder((TRASH,)) as trash:
            if not trash.is_private():
                raise FileOperationError("Recovery directory permissions are unsafe")
            yield trash

    def delete_to_trash(self, relative_path: str):
        parts = validate_relative_path(relative_path)
        with self._parent(parts) as folder:
            self._check(folder, parts[-1])
            with self._folder(()) as root:
                try:
                    root.make_folder(TRASH)
                except FileExistsError:
                    pass
            with self._trash() as trash:
                recovery_id = secrets.token_hex(8) + "-" + parts[-1]
                folder.move(parts[-1], trash, recovery_id)
                folder.sync()
                trash.sync()
        return {"deleted": relative_path, "recovery_id": recovery_id}

    def restore_from_trash(self, recovery_id: str, destination: str):
        if (not isinstance(recovery_id, str) or len(recovery_id) > 280
                or not re.fullmatch(r"[0-9a-f]{16}-[^/\\]{1,255}", recovery_id)
                or os.name == "nt" and not usable_on_windows(recovery_id)):
            raise FileOperationError("Invalid recovery ID")
        dst = validate_relative_path(destination)
        with self._parent(dst) as folder, self._trash() as trash:
            self._check(trash, recovery_id)
            self._must_be_free(folder, dst[-1], "Restore destination already exists")
            trash.move(recovery_id, folder, dst[-1])
            trash.sync()
            folder.sync()
        return {"recovery_id": recovery_id, "restored_to": destination}

    def _write_new(self, parts: tuple[str, ...], data: bytes):
        if len(data) > MAX_FILE_BYTES:
            raise FileOperationError("File exceeds the 10 MiB write limit")
        temporary = ".nex-" + secrets.token_hex(16) + ".tmp"
        with self._parent(parts) as folder:
            try:
                with os.fdopen(folder.create(temporary), "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    folder.publish(temporary, parts[-1])
                except FileExistsError:
                    raise FileOperationError("Refusing to overwrite an existing file") from None
            finally:
                try:
                    folder.remove(temporary)
                except OSError:
                    pass
            folder.sync()
        return {"path": "/".join(parts), "bytes_written": len(data)}
