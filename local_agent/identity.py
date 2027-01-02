import os
import uuid
from pathlib import Path

from .private_files import make_private


def state_directory() -> Path:
    base = os.getenv("XDG_STATE_HOME")
    root = Path(base) if base else Path.home() / ".local" / "state"
    directory = root / "nex-ai-agent"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    make_private(directory)
    return directory


def get_device_id() -> str:
    path = state_directory() / "device_id"

    try:
        value = path.read_text(encoding="ascii").strip()
        parsed = uuid.UUID(value)
        return str(parsed)
    except FileNotFoundError:
        pass
    except (ValueError, UnicodeError):
        raise RuntimeError("Device identity file is invalid; refusing to replace it")

    device_id = str(uuid.uuid4())

    try:
        fd = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
    except FileExistsError:
        return get_device_id()

    with os.fdopen(fd, "w", encoding="ascii") as file:
        file.write(device_id + "\n")

    make_private(path)
    return device_id
