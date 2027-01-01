"""Plain text of a customer's own files, for employees to read."""

import json
import subprocess
import sys
import threading
from pathlib import Path


MAX_CHARS = 400_000
TIMEOUT = 30
_READER = Path(__file__).with_name("document_reader.py")
_parsers = threading.BoundedSemaphore(2)
_ERRORS = {
    "encrypted": "This PDF is protected with a password. Remove the password and upload it again.",
    "no_text": "This file has no readable text. A scanned document needs text recognition first.",
    "too_large": "This document is too large to read.",
    "invalid": "This file is damaged or is not a valid document.",
}


class AttachmentError(ValueError):
    """The message is a fixed string that is safe to show to the customer."""


def _parse(kind, content, timeout):
    timeout = max(1, min(TIMEOUT, timeout))
    if not _parsers.acquire(timeout=min(10, timeout)):
        raise AttachmentError("The server is busy reading other documents. Try again shortly.")
    try:
        # -I ignores the working directory and Python settings; the environment holds no secrets.
        done = subprocess.run(
            [sys.executable, "-I", str(_READER), kind], input=content, capture_output=True,
            timeout=timeout, env={}, check=False,
        )
        answer = json.loads(done.stdout)
    except subprocess.TimeoutExpired:
        raise AttachmentError("This document takes too long to read.") from None
    except (OSError, ValueError):
        answer = {"error": "invalid"}
    finally:
        _parsers.release()
    if "text" not in answer:
        raise AttachmentError(_ERRORS.get(answer.get("error"), _ERRORS["invalid"]))
    return answer["text"]


def text_of(name, content, timeout=TIMEOUT):
    """Text of a UTF-8, PDF or Word file, or an AttachmentError that says why not."""
    suffix = name.lower().rpartition(".")[2]
    if content.startswith(b"%PDF-"):
        return _parse("pdf", content, timeout)
    if suffix == "docx" and content.startswith(b"PK"):
        return _parse("docx", content, timeout)
    if suffix in {"pdf", "docx"}:
        raise AttachmentError(_ERRORS["invalid"])
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = "\0"
    if "\0" in text:
        raise AttachmentError("This file type cannot be read. Use PDF, Word (.docx) or UTF-8 text.")
    if not text.strip():
        raise AttachmentError("This file is empty.")
    return text[:MAX_CHARS]
