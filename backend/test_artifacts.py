"""Extraction and validation rules for files written by a model."""

import pytest

from agent_executor import strip_handoff
from workforce import artifacts


def spec(name):
    return {"name": name, "format": name.rpartition(".")[2], "criteria": []}


def block(name, content):
    return f"=== FILE: {name} ===\n{content}\n=== END FILE ==="


def one(name, text):
    return artifacts.extract(text, [spec(name)])[0][1]


@pytest.mark.parametrize("heading", [
    "NEXT AGENT CONTEXT", "## NEXT AGENT CONTEXT", "**NEXT AGENT CONTEXT**", "**NEXT AGENT CONTEXT:**",
    "5. NEXT AGENT CONTEXT", "### 5. **Next Agent Context**", "NEXT AGENT CONTEXT: ship it", "  NEXT AGENT CONTEXT  ",
    "NEXT AGENT CONTEXT\r",
])
def test_handoff_heading_variants_are_removed(heading):
    assert strip_handoff(f"Body\n\n---\n\n{heading}\nsecret").rstrip() == "Body"
    assert one("a.md", block("a.md", f"Body\n\n{heading}\nsecret")) == "Body\n"


def test_prose_that_mentions_the_heading_is_kept():
    text = "The phrase NEXT AGENT CONTEXT appears inside a sentence."
    assert strip_handoff(text) == text


@pytest.mark.parametrize("name,text", [
    ("a.json", "{'a': 1}"), ("a.json", '{"a": NaN}'), ("a.json", "[" * 50000), ("a.json", ""),
    ("a.csv", 'a,b\n1,2,3'), ("a.csv", 'a,"b\n1'), ("a.py", "def broken(:"), ("a.py", "(" * 5000),
    ("a.html", "<p>fragment</p>"), ("a.md", "   \n "), ("a.md", "bad \0 byte"), ("a.md", "bad \ud800"),
])
def test_invalid_content_is_rejected(name, text):
    with pytest.raises(artifacts.ArtifactError):
        one(name, block(name, text))


@pytest.mark.parametrize("path", [
    "../evil.txt", "/etc/passwd", "a/../../b", "a\\b", "C:/x", "a//b", "./a", "a/ b", "x" * 201, "a/" * 11 + "b",
])
def test_unsafe_archive_paths_are_rejected(path):
    with pytest.raises(artifacts.ArtifactError):
        one("site.zip", block(f"site.zip/{path}", "x"))


@pytest.mark.parametrize("paths", [("a.txt", "A.txt"), ("a", "a/b.txt")])
def test_archive_path_collisions_are_rejected(paths):
    with pytest.raises(artifacts.ArtifactError):
        one("site.zip", "\n".join(block(f"site.zip/{path}", "x") for path in paths))


@pytest.mark.parametrize("text", [
    "=== FILE: a.md ===\ncut off", block("a.md", "x") + "\n" + block("a.md", "y"),
    "=== FILE: a.md ===\n" + block("b.md", "x"), block("a.md", "x") + "\n" + block("other.md", "x"),
    block("b.md", "x"),
])
def test_malformed_or_undeclared_blocks_are_rejected(text):
    with pytest.raises(artifacts.ArtifactError):
        one("a.md", text)


def test_fences_inside_a_document_survive():
    document = "# Setup\n\n```sh\nmake\n```\n\nDone."
    assert one("a.md", document) == document + "\n"
    assert one("a.md", block("a.md", "```sh\nmake\n```")) == "```sh\nmake\n```\n"
    assert one("a.md", block("a.md", f"```markdown\n# Hi\n```")) == "# Hi\n"


def test_ambiguous_unmarked_code_is_rejected():
    with pytest.raises(artifacts.ArtifactError):
        one("a.js", "```js\na()\n```\nor\n```js\nb()\n```")


def test_pdf_markup_cannot_load_or_run_anything():
    html = artifacts._markup("a.pdf", "<script>x</script>\n\n![<b>alt](https://t.invalid/x.png)\n\n[l](javascript:x)")
    body = html.partition("<body>")[2]
    assert "<script" not in body and "<img" not in body and "<b>" not in body and 'href="javascript' not in body


def test_pdf_failure_is_reported_without_internal_detail(monkeypatch):
    import playwright.sync_api

    def broken():
        raise RuntimeError("/private/path")

    monkeypatch.setattr(playwright.sync_api, "sync_playwright", broken)
    with pytest.raises(artifacts.ArtifactError, match="PDF rendering is unavailable") as error:
        artifacts.build([(spec("a.pdf"), "# Hi\n")])
    assert "/private" not in str(error.value)


def test_an_installed_chrome_makes_the_pdf_when_the_own_browser_may_not_start():
    from types import SimpleNamespace

    asked = []

    def launch(**options):
        asked.append(options)
        if "channel" not in options:
            raise RuntimeError("Target closed")
        return "chrome"

    assert artifacts._browser(SimpleNamespace(chromium=SimpleNamespace(launch=launch))) == "chrome"
    assert [item.get("channel") for item in asked] == [None, "chrome"]
    assert all(item["chromium_sandbox"] is True for item in asked)


def test_archive_bytes_are_reproducible():
    source = [(spec("a.zip"), {"b.txt": "b", "a.txt": "a"})]
    assert artifacts.build(source)[0]["content"] == artifacts.build(source)[0]["content"]
