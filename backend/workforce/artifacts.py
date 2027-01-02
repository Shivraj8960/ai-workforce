"""Turn a reviewed model reply into customer files.

A model only ever writes text. This module extracts the declared files from the
reply, validates them, and builds binary formats on the server. Anything outside
a declared file, including the internal agent handoff, is never published.
"""

import ast
import csv
import io
import json
import logging
import re
import unicodedata
import warnings
import zipfile
from html import escape

import pypdf

from agent_executor import strip_handoff


logger = logging.getLogger(__name__)
FORMATS = {
    "md": "text/markdown",
    "txt": "text/plain",
    "pdf": "application/pdf",
    "csv": "text/csv",
    "json": "application/json",
    "py": "text/x-python",
    "js": "text/javascript",
    "html": "text/html",
    "zip": "application/zip",
}
CODE_FORMATS = {"csv", "json", "py", "js", "html"}
MAX_BYTES = 1024 * 1024
MAX_MEMBERS = 200
_OPEN = re.compile(r"=== FILE: (.{1,400}?) ===[ \t]*\r?")
_CLOSE = re.compile(r"=== END FILE ===[ \t]*\r?")
_FENCE = re.compile(r"^(`{3,}|~{3,})([^\n`]*)\n(.*?)^\1[ \t]*$", re.MULTILINE | re.DOTALL)


class ArtifactError(ValueError):
    """The reply cannot be published. The message is safe for customers and authors."""


def instructions(specs, tested=False):
    """Output contract for the authoring agent. The reviewer gets review_notes instead."""
    lines = [
        "", "", "Write every required file in full, before any summary or handoff, exactly like this:",
        "=== FILE: <file name> ===", "<complete file content>", "=== END FILE ===",
        "Only the content between these markers is delivered to the customer. Keep notes, "
        "summaries and the handoff outside the markers. Do not use placeholders or base64.",
    ]
    for spec in specs:
        name = spec["name"]
        if spec["format"] == "pdf":
            lines.append(f"- {name}: write Markdown. The server converts it to PDF.")
        elif spec["format"] == "zip":
            if tested:
                lines.append(
                    f"- Include automated tests in {name}: test_*.py for pytest, or *.test.js for node --test. They "
                    "run before delivery in a sandbox without internet or extra packages, so test the logic "
                    "without third-party packages, servers or browsers. Plain pages without logic need no tests.")
            lines.append(f"- {name}: write one FILE block for each file inside the archive, named "
                         f"{name}/<relative path>, for example {name}/index.html.")
        else:
            lines.append(f"- {name}: write raw {spec['format']} content.")
    return "\n".join(lines)


def review_notes(specs, files=()):
    """What a reviewer must know about files that the server makes from the reviewed text."""
    lines = []
    for spec in specs:
        name = spec["name"]
        if spec["format"] == "pdf":
            pages = next((len(pypdf.PdfReader(io.BytesIO(item["content"])).pages)
                          for item in files if item["name"] == name), None)
            lines.append(
                f"- {name}: the draft holds the Markdown source, which is correct. The server makes the real PDF from it"
                + (f", which has {pages} page{'s' * (pages != 1)}." if pages else "."))
        elif spec["format"] == "zip":
            lines.append(f"- {name}: the draft holds one block for each file inside. The server packs the archive.")
    return ("How the server delivers this draft. Judge the content, and never ask for a converted or binary file:\n"
            + "\n".join(lines) + "\n\n") if lines else ""


def _blocks(text):
    found, name, content = {}, None, []
    for line in text.split("\n"):
        opened = _OPEN.fullmatch(line)
        if opened:
            if name is not None:
                raise ArtifactError("A file was started before the previous file was closed.")
            name, content = opened[1].strip(), []
            if name in found:
                raise ArtifactError("The same file was written more than once.")
        elif name is not None and _CLOSE.fullmatch(line):
            found[name] = "\n".join(content)
            name = None
            if len(found) > MAX_MEMBERS:
                raise ArtifactError("Too many files were written.")
        elif name is not None:
            content.append(line)
    if name is not None:
        raise ArtifactError("The last file was cut off before its END FILE marker. Write a shorter file.")
    return found


def _unwrap(fmt, text, *, whole=False):
    """Remove a Markdown fence that wraps the file rather than belonging to it."""
    fences = list(_FENCE.finditer(text))
    if len(fences) == 1:
        fence = fences[0]
        only = fence[0].strip() == text.strip()
        if fmt in CODE_FORMATS and (only or not whole):
            return fence[3]
        if only and fence[2].strip().lower() in {"", "md", "markdown", "text", "txt"}:
            return fence[3]
    elif fences and fmt in CODE_FORMATS and not whole:
        raise ArtifactError("Several code blocks were written, so the file content is ambiguous.")
    return text


def unfence(text):
    """Accept one fence around a whole JSON reply; any other text stays invalid JSON."""
    return _unwrap("json", text, whole=True)


def _clean(fmt, text, *, whole):
    text = strip_handoff(text)
    text = _unwrap(fmt, text, whole=whole).strip("\r\n")
    return text + "\n" if text.strip() else ""


def _size(name, text):
    try:
        size = len(text.encode("utf-8"))
    except UnicodeError:
        raise ArtifactError(f"{name} contains invalid characters.") from None
    if "\0" in text:
        raise ArtifactError(f"{name} contains invalid characters.")
    if size > MAX_BYTES:
        raise ArtifactError(f"{name} is larger than 1 MiB.")


def _refuse_constant(_value):
    raise ValueError


def _validate(name, fmt, text):
    if not text:
        raise ArtifactError(f"{name} is empty.")
    _size(name, text)
    if fmt == "json":
        try:
            json.loads(text, parse_constant=_refuse_constant)
        except (ValueError, RecursionError):
            raise ArtifactError(f"{name} is not valid JSON.") from None
    elif fmt == "csv":
        try:
            rows = [row for row in csv.reader(io.StringIO(text, newline=""), strict=True) if row]
        except csv.Error:
            raise ArtifactError(f"{name} is not valid CSV.") from None
        if not rows or len(rows[0]) > 256:
            raise ArtifactError(f"{name} is not valid CSV.")
        if any(len(row) != len(rows[0]) for row in rows):
            raise ArtifactError(f"{name} is not valid CSV: every row needs the same number of columns.")
    elif fmt == "py":
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            raise ArtifactError(f"{name} is not valid Python.") from None
    elif fmt == "html" and not re.search(r"<(?:!doctype\s+html|html)\b", text, re.IGNORECASE):
        raise ArtifactError(f"{name} is not a complete HTML page.")


def _member(path):
    parts = path.split("/")
    if (not path or len(path) > 200 or len(parts) > 10 or "\\" in path or ":" in path
            or any(part in {"", ".", ".."} or part != part.strip() for part in parts)
            or any(unicodedata.category(char).startswith("C") for char in path)):
        raise ArtifactError("An archive contains an unsafe file path.")
    return path


def _archive(name, blocks):
    members, seen = {}, set()
    for path, text in blocks.items():
        _member(path)
        folded = path.casefold()
        if folded in seen:
            raise ArtifactError(f"{name} contains the same path twice.")
        seen.add(folded)
        text = _clean(path.rpartition(".")[2].lower(), text, whole=True)
        _size(path, text)
        members[path] = text
    if any(folded.startswith(other + "/") for folded in seen for other in seen):
        raise ArtifactError(f"{name} uses one path as both a file and a folder.")
    if not any(members.values()):
        raise ArtifactError(f"{name} has no files. Write one FILE block for each file, named {name}/<path>.")
    return members


def extract(text, specs):
    """Validate a draft. Returns [(spec, source)]; raises ArtifactError with a reason."""
    blocks = _blocks(text)
    result, used = [], set()
    for spec in specs:
        name, fmt = spec["name"], spec["format"]
        if fmt not in FORMATS:
            raise ArtifactError(f"{name} uses an unsupported format.")
        if fmt == "zip":
            members = {key[len(name) + 1:]: value for key, value in blocks.items()
                       if key.startswith(name + "/")}
            used.update(name + "/" + path for path in members)
            result.append((spec, _archive(name, members)))
            continue
        if name in blocks:
            used.add(name)
            source = _clean(fmt, blocks[name], whole=True)
        elif not blocks and len(specs) == 1:
            # A reply without markers is unambiguous only for a single file.
            source = _clean(fmt, text, whole=False)
        else:
            raise ArtifactError(f"{name} is missing. Write it in its own FILE block.")
        _validate(name, fmt, source)
        result.append((spec, source))
    if set(blocks) - used:
        raise ArtifactError("A file was written that the plan does not include.")
    return result


def build(sources):
    """Produce final bytes. May launch the PDF renderer, so never call it in a transaction."""
    files = []
    for spec, source in sources:
        if spec["format"] == "zip":
            content = _zip(source)
        elif spec["format"] == "pdf":
            content = _pdf(spec["name"], source)
        else:
            content = source.encode("utf-8")
        if not 0 < len(content) <= MAX_BYTES:
            raise ArtifactError(f"{spec['name']} is larger than 1 MiB.")
        files.append({
            "name": spec["name"], "format": spec["format"], "content_type": FORMATS[spec["format"]],
            "content": content, "criteria": spec.get("criteria", []),
        })
    return files


def _zip(members):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(members):
            # A fixed timestamp keeps the published digest reproducible.
            info = zipfile.ZipInfo(path, (1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, members[path])
    return stream.getvalue()


_STYLE = """
body{font:11pt/1.5 "Noto Sans","DejaVu Sans",Arial,sans-serif;color:#1b1f24;overflow-wrap:anywhere}
h1{font-size:22pt;line-height:1.2;margin:0 0 14pt}h2{font-size:15pt;margin:18pt 0 6pt}
h3{font-size:12pt;margin:14pt 0 4pt}h1,h2,h3,h4{break-after:avoid}
table{border-collapse:collapse;width:100%;margin:10pt 0;font-size:10pt}tr,img{break-inside:avoid}
th,td{border:1px solid #c9ced6;padding:5pt 7pt;text-align:left;vertical-align:top}th{background:#f1f3f6}
pre,code{font-family:"Noto Sans Mono","DejaVu Sans Mono",monospace;font-size:9pt}
pre{background:#f6f7f9;padding:8pt;white-space:pre-wrap}blockquote{margin:0;padding-left:10pt;border-left:3pt solid #c9ced6}
a{color:#0b57d0}
"""


def _markup(name, text):
    from markdown_it import MarkdownIt

    # Raw HTML stays text, and images are replaced by their description, so a
    # document cannot load or run anything while it is rendered.
    parser = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
    parser.add_render_rule("image", lambda self, tokens, index, options, env: escape(tokens[index].content))
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">"
        f"<title>{escape(name)}</title><style>{_STYLE}</style></head><body>{parser.render(text)}</body></html>"
    )


def _browser(runtime):
    """The browser of this installation, or else an installed Google Chrome.

    Ubuntu lets only programs it knows use the sandbox. It knows an installed Chrome.
    """
    try:
        return runtime.chromium.launch(chromium_sandbox=True, timeout=15000)
    except Exception as exc:
        logger.warning("The own browser could not start: %s. Trying Google Chrome.", type(exc).__name__)
        return runtime.chromium.launch(channel="chrome", chromium_sandbox=True, timeout=15000)


def _pdf(name, text):
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as runtime:
            browser = _browser(runtime)
            try:
                page = browser.new_page(java_script_enabled=False, offline=True, service_workers="block")
                page.route("**/*", lambda route: route.abort())
                page.set_content(_markup(name, text), timeout=10000)
                content = page.pdf(
                    format="A4", print_background=True, display_header_footer=True,
                    header_template="<span></span>",
                    footer_template='<div style="width:100%;text-align:center;font-size:8px;color:#667">'
                                    '<span class="pageNumber"></span> / <span class="totalPages"></span></div>',
                    margin={"top": "18mm", "right": "18mm", "bottom": "20mm", "left": "18mm"},
                )
            finally:
                browser.close()
    except Exception as exc:
        logger.error("PDF rendering failed: %s", type(exc).__name__)
        raise ArtifactError(f"{name} could not be created because PDF rendering is unavailable "
                            "on this server.") from None
    if not (content.startswith(b"%PDF-") and b"%%EOF" in content[-1024:]):
        raise ArtifactError(f"{name} could not be rendered as a valid PDF.")
    return content
