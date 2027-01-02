"""The documents an operator relies on must not fall behind the code."""
import re
from pathlib import Path

import pytest

from database.schema import VERSION
import main
import nex_config

ROOT = Path(__file__).resolve().parents[1]
DOCUMENTS = sorted([
    *ROOT.glob("*.md"), *ROOT.glob("docs/**/*.md"), ROOT / "deploy/README.md", ROOT / "local_agent/README.md",
])


def routes(items=None, prefix=""):
    for route in main.app.routes if items is None else items:
        if hasattr(route, "original_router"):
            inner = getattr(route, "include_context", None)
            yield from routes(route.original_router.routes, prefix + (getattr(inner, "prefix", "") or ""))
        elif getattr(route, "path", None):
            yield prefix + route.path


def anchors(path):
    return {re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-")
            for title in re.findall(r"^#+ (.+)$", path.read_text(encoding="utf-8"), re.M)}


@pytest.mark.parametrize("document", DOCUMENTS, ids=lambda path: path.relative_to(ROOT).as_posix())
def test_links_between_documents_work(document):
    for link in re.findall(r"\]\(([^)\s]+)\)", document.read_text(encoding="utf-8")):
        if "://" in link:
            continue
        name, _, anchor = link.partition("#")
        target = document.parent / name if name else document
        assert target.exists(), link
        assert not anchor or anchor in anchors(target), link


@pytest.mark.parametrize("name,sentence", [
    ("docs/backend-storage.md", r"schema is at revision \*\*(\d+)\*\*"),
    ("docs/backend-storage.md", r"Schema revision (\d+) was rehearsed"),
    ("docs/billing.md", r"database at schema revision (\d+)"),
    ("docs/releases/v1.0.0-rc.2.md", r"\*\*Database schema:\*\* revision (\d+)"),
])
def test_documents_name_the_current_schema(name, sentence):
    assert re.findall(sentence, (ROOT / name).read_text(encoding="utf-8")) == [str(VERSION)]


def test_access_table_covers_every_area_of_the_api():
    text = (ROOT / "docs/authentication.md").read_text(encoding="utf-8")
    table = text.split("## Access contract")[1].split("\n\n")[1]
    service_only = {"/", "/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}
    paths = {path for path in routes() if path not in service_only}
    assert len(paths) > 100
    missing = {path for path in paths if f"/{path.split('/')[1]}" not in table}
    assert not missing
    for path in paths:
        if path.startswith("/admin/"):
            assert re.sub(r"\{[^}]+\}", "{id}", path) in table


def test_readme_settings_start_a_development_server(tmp_path):
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    names = set(re.findall(r"^export (NEX_[A-Z_]+)=", readme, re.M))
    assert {"NEX_ENV", "NEX_DATABASE_PATH", "NEX_JWT_SECRET", "NEX_AI_CREDENTIAL_ENCRYPTION_KEY"} <= names
    key = "A" * 43 + "="
    values = {
        "NEX_ENV": "development", "NEX_DATABASE_PATH": str(tmp_path / "workforce.db"), "NEX_JWT_SECRET": key,
        "NEX_AI_CREDENTIAL_ENCRYPTION_KEY": key, "NEX_REQUIRE_EMAIL_VERIFICATION": "false",
        "NEX_AI_PROVIDER": "ollama",
    }
    assert names <= set(values)
    nex_config.validate_startup_config(values)


def test_every_setting_in_the_server_example_is_read_by_the_code():
    example = (ROOT / "deploy/nex-ai.env.example").read_text(encoding="utf-8")
    code = "\n".join(path.read_text(encoding="utf-8") for path in (ROOT / "backend").rglob("*.py")
                     if "test" not in path.name and "venv" not in path.parts)
    unknown = [name for name in re.findall(r"^#?\s?(NEX_[A-Z_]+)=", example, re.M) if name not in code]
    assert not unknown
