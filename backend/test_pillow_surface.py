"""Keep ImageMath out of shipped code until the Pillow fix is available."""
import ast
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP = {"venv", ".venv", "__pycache__", "tests", ".git", "node_modules", "build"}


def image_math_references(source):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            if any(alias.name == "PIL.ImageMath" for alias in node.names):
                yield node.lineno
        elif isinstance(node, ast.ImportFrom):
            if (node.module == "PIL.ImageMath" or
                    node.module == "PIL" and any(a.name == "ImageMath" for a in node.names)):
                yield node.lineno
        elif isinstance(node, ast.Attribute) and node.attr == "ImageMath":
            yield node.lineno


def test_shipped_code_does_not_use_pillow_image_math():
    found = []
    for directory in ("backend", "local_agent"):
        for base, dirs, files in os.walk(ROOT / directory):
            dirs[:] = [name for name in dirs if name not in SKIP and not name.startswith(".")]
            for name in files:
                if not name.endswith(".py") or name.startswith("test_"):
                    continue
                path = Path(base) / name
                found.extend(f"{path.relative_to(ROOT)}:{line}"
                             for line in image_math_references(path.read_text(encoding="utf-8")))
    assert not found, "Pillow ImageMath requires a patched Pillow release: " + ", ".join(found)


def test_image_math_reference_detector():
    for source in ("from PIL import ImageMath", "import PIL.ImageMath",
                   "from PIL.ImageMath import lambda_eval", "PIL.ImageMath.eval"):
        assert list(image_math_references(source))
