"""Read one PDF or Word file in a throwaway process and print its text as JSON.

Run only through attachments.text_of(). A hostile file can at worst end this
process: it has its own memory and CPU limits, no secrets in its environment,
and it never runs macros, scripts or links from the file.
"""

import io
import json
import logging
import resource
import sys
import zipfile
from xml.etree import ElementTree

MAX_PAGES = 500
MAX_CHARS = 400_000
MAX_XML = 32 * 1024 * 1024
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class Unreadable(Exception):
    pass


def pdf(content):
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(content), strict=False)
    # Many files only restrict printing and open with an empty password.
    if reader.is_encrypted and not reader.decrypt(""):
        raise Unreadable("encrypted")
    pages, size = [], 0
    for number, page in enumerate(reader.pages, 1):
        if number > MAX_PAGES or size >= MAX_CHARS:
            break
        text = (page.extract_text() or "").strip()
        if text:
            pages.append(f"[Page {number}]\n{text}")
            size += len(text)
    if not pages:
        raise Unreadable("no_text")
    return "\n\n".join(pages)


def _inline(node):
    parts = []
    for item in node.iter():
        if item.tag == WORD + "t":
            parts.append(item.text or "")
        elif item.tag == WORD + "tab":
            parts.append("\t")
        elif item.tag in (WORD + "br", WORD + "cr"):
            parts.append("\n")
    return "".join(parts)


def _blocks(node, lines):
    for item in node:
        if item.tag == WORD + "p":
            lines.append(_inline(item))
        elif item.tag == WORD + "tr":
            cells = []
            for cell in item.iter(WORD + "tc"):
                cells.append(" ".join(_inline(cell).split()))
            lines.append(" | ".join(cells))
        else:
            _blocks(item, lines)


def docx(content):
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        member = archive.getinfo("word/document.xml")
        if member.file_size > MAX_XML:
            raise Unreadable("too_large")
        with archive.open(member) as source:
            xml = source.read(MAX_XML + 1)
    if len(xml) > MAX_XML:
        raise Unreadable("too_large")
    if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
        raise Unreadable("invalid")
    lines = []
    _blocks(ElementTree.fromstring(xml), lines)
    return "\n".join(lines)


def main():
    resource.setrlimit(resource.RLIMIT_AS, (1024 ** 3, 1024 ** 3))
    resource.setrlimit(resource.RLIMIT_CPU, (20, 20))
    logging.disable(logging.CRITICAL)
    try:
        text = {"pdf": pdf, "docx": docx}[sys.argv[1]](sys.stdin.buffer.read())[:MAX_CHARS]
        text = text.replace("\0", "").strip()
        answer = {"text": text} if text else {"error": "no_text"}
    except Unreadable as exc:
        answer = {"error": str(exc)}
    except BaseException:
        answer = {"error": "invalid"}
    sys.stdout.buffer.write(json.dumps(answer, ensure_ascii=True).encode())


if __name__ == "__main__":
    main()
