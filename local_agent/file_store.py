"""No-follow, workspace-confined text and file operations for Linux and POSIX."""

import os
import re
import secrets
import stat
from pathlib import Path


MAX_TEXT_BYTES = 16 * 1024
MAX_FILE_BYTES = 10 * 1024 * 1024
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
    if any(
        part.lower() in SENSITIVE_PARTS
        or part.lower().startswith((".env", "id_rsa", "id_ed25519"))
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
        os.chmod(root, 0o700)
        self.root = root.resolve(strict=True)
        if self.root.stat().st_mode & 0o077:
            raise FileOperationError("Workspace permissions must be private")

    def _open_parent(self, parts):
        if not parts:
            raise FileOperationError("A file path is required")
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.root, flags)
        try:
            for part in parts[:-1]:
                next_fd = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = next_fd
            return fd, parts[-1]
        except BaseException:
            os.close(fd)
            raise

    @staticmethod
    def _ensure_regular(fd, *, maximum=MAX_FILE_BYTES):
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise FileOperationError("Only private regular files are available")
        if info.st_size > maximum:
            raise FileOperationError("File exceeds the operation size limit")
        return info

    def list(self, relative_path: str):
        parts = validate_relative_path(relative_path)
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.root, flags)
        try:
            for part in parts:
                next_fd = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = next_fd
            result = []
            for name in sorted(os.listdir(fd)):
                if name.startswith(".") or name.lower() in SENSITIVE_PARTS:
                    continue
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(info.st_mode) or not (
                    stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)
                ):
                    continue
                result.append({
                    "name": name[:255],
                    "kind": "directory" if stat.S_ISDIR(info.st_mode) else "file",
                    "size": info.st_size if stat.S_ISREG(info.st_mode) else None,
                })
                if len(result) >= 200:
                    break
            return result
        finally:
            os.close(fd)

    def read(self, relative_path: str):
        data = self.read_bytes(relative_path, MAX_TEXT_BYTES)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise FileOperationError("Only UTF-8 text files are available") from None

    def read_bytes(self, relative_path: str, maximum=MAX_FILE_BYTES):
        parts = validate_relative_path(relative_path)
        parent, name = self._open_parent(parts)
        try:
            fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent)
            try:
                self._ensure_regular(fd, maximum=maximum)
                chunks = []
                remaining = maximum + 1
                while remaining:
                    chunk = os.read(fd, min(65536, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                data = b"".join(chunks)
                if len(data) > maximum:
                    raise FileOperationError("File exceeds the operation size limit")
                return data
            finally:
                os.close(fd)
        finally:
            os.close(parent)

    def write_bytes_new(self, relative_path: str, data: bytes):
        parts = validate_relative_path(relative_path)
        if not isinstance(data, bytes):
            raise FileOperationError("Invalid file content")
        return self._write_new(parts, data)

    @staticmethod
    def read_external_file(path, maximum):
        path = Path(path)
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
            raise FileOperationError("Downloaded file exceeds its safe limits")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            WorkspaceFiles._ensure_regular(fd, maximum=maximum)
            chunks = []
            total = 0
            while total <= maximum:
                chunk = os.read(fd, min(65536, maximum + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            if total > maximum:
                raise FileOperationError("Downloaded file exceeds its safe limits")
            return b"".join(chunks)
        finally:
            os.close(fd)

    def write_new(self, relative_path: str, content: str):
        parts = validate_relative_path(relative_path)
        if not isinstance(content, str) or "\x00" in content:
            raise FileOperationError("Invalid UTF-8 text content")
        data = content.encode("utf-8")
        if len(data) > MAX_TEXT_BYTES:
            raise FileOperationError("Text file exceeds the 16 KiB limit")
        return self._write_new(parts, data)

    def copy(self, source: str, destination: str):
        src = validate_relative_path(source)
        src_parent, src_name = self._open_parent(src)
        try:
            source_fd = os.open(
                src_name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=src_parent,
            )
            try:
                info = self._ensure_regular(source_fd)
                data = bytearray()
                while len(data) <= MAX_FILE_BYTES:
                    chunk = os.read(source_fd, min(65536, MAX_FILE_BYTES + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                if len(data) > MAX_FILE_BYTES:
                    raise FileOperationError("File exceeds the 10 MiB copy limit")
            finally:
                os.close(source_fd)
        finally:
            os.close(src_parent)
        return self._write_new(validate_relative_path(destination), bytes(data))

    def move(self, source: str, destination: str):
        src = validate_relative_path(source)
        dst = validate_relative_path(destination)
        src_parent, src_name = self._open_parent(src)
        dst_parent, dst_name = self._open_parent(dst)
        try:
            src_fd = os.open(src_name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=src_parent)
            try:
                self._ensure_regular(src_fd)
            finally:
                os.close(src_fd)
            try:
                os.stat(dst_name, dir_fd=dst_parent, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise FileOperationError("Destination already exists")
            os.rename(
                src_name, dst_name, src_dir_fd=src_parent, dst_dir_fd=dst_parent,
            )
            os.fsync(src_parent)
            os.fsync(dst_parent)
            return {"source": source, "destination": destination}
        finally:
            os.close(src_parent)
            os.close(dst_parent)

    def delete_to_trash(self, relative_path: str):
        parts = validate_relative_path(relative_path)
        parent, name = self._open_parent(parts)
        trash_name = ".nex-trash"
        trash_fd = None
        try:
            root_fd = os.open(
                self.root,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
            )
            try:
                try:
                    os.mkdir(trash_name, mode=0o700, dir_fd=root_fd)
                except FileExistsError:
                    pass
                trash_fd = os.open(
                    trash_name,
                    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=root_fd,
                )
                trash_info = os.fstat(trash_fd)
                if not stat.S_ISDIR(trash_info.st_mode) or trash_info.st_mode & 0o077:
                    raise FileOperationError("Recovery directory permissions are unsafe")
            finally:
                os.close(root_fd)
            source_fd = os.open(
                name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent,
            )
            try:
                self._ensure_regular(source_fd)
            finally:
                os.close(source_fd)
            archive_name = secrets.token_hex(8) + "-" + name
            os.rename(name, archive_name, src_dir_fd=parent, dst_dir_fd=trash_fd)
            os.fsync(parent)
            os.fsync(trash_fd)
            return {"deleted": relative_path, "recovery_id": archive_name}
        finally:
            if trash_fd is not None:
                os.close(trash_fd)
            os.close(parent)

    def restore_from_trash(self, recovery_id: str, destination: str):
        if (not isinstance(recovery_id, str) or len(recovery_id) > 280
                or "/" in recovery_id or "\\" in recovery_id
                or not re.fullmatch(r"[0-9a-f]{16}-[^/]{1,255}", recovery_id)):
            raise FileOperationError("Invalid recovery ID")
        dst = validate_relative_path(destination)
        dst_parent, dst_name = self._open_parent(dst)
        root_fd = os.open(
            self.root,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            trash_fd = os.open(
                ".nex-trash",
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=root_fd,
            )
            try:
                if os.fstat(trash_fd).st_mode & 0o077:
                    raise FileOperationError("Recovery directory permissions are unsafe")
                source_fd = os.open(
                    recovery_id,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=trash_fd,
                )
                try:
                    self._ensure_regular(source_fd)
                finally:
                    os.close(source_fd)
                try:
                    os.stat(dst_name, dir_fd=dst_parent, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise FileOperationError("Restore destination already exists")
                os.rename(
                    recovery_id, dst_name, src_dir_fd=trash_fd, dst_dir_fd=dst_parent,
                )
                os.fsync(trash_fd)
                os.fsync(dst_parent)
            finally:
                os.close(trash_fd)
        finally:
            os.close(root_fd)
            os.close(dst_parent)
        return {"recovery_id": recovery_id, "restored_to": destination}

    def _write_new(self, parts: tuple[str, ...], data: bytes):
        if len(data) > MAX_FILE_BYTES:
            raise FileOperationError("File exceeds the 10 MiB write limit")
        parent, name = self._open_parent(parts)
        temporary = ".nex-" + secrets.token_hex(16) + ".tmp"
        try:
            fd = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=parent,
            )
            try:
                view = memoryview(data)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                os.link(
                    temporary, name, src_dir_fd=parent, dst_dir_fd=parent,
                    follow_symlinks=False,
                )
            except FileExistsError:
                raise FileOperationError("Refusing to overwrite an existing file") from None
            finally:
                os.unlink(temporary, dir_fd=parent)
            os.fsync(parent)
            return {"path": "/".join(parts), "bytes_written": len(data)}
        finally:
            try:
                os.unlink(temporary, dir_fd=parent)
            except OSError:
                pass
            os.close(parent)
