"""Fail when the generated Flask fallback diverges from the canonical page."""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path

if __package__:
    from .build_dashboard import build_dashboard_page
else:
    from build_dashboard import build_dashboard_page


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "pages" / "dashboard" / "index.html"
FALLBACK = ROOT / "webui" / "index_fallback.py"


def _load_fallback() -> str:
    tree = ast.parse(FALLBACK.read_text(encoding="utf-8"), filename=str(FALLBACK))
    body = tree.body[1:] if ast.get_docstring(tree) is not None else tree.body
    if len(body) == 1:
        assignment = body[0]
        if (isinstance(assignment, ast.Assign) and len(assignment.targets) == 1
                and isinstance(assignment.targets[0], ast.Name)
                and assignment.targets[0].id == "INDEX_HTML"
                and isinstance(assignment.value, ast.Constant)
                and isinstance(assignment.value.value, str)):
            return assignment.value.value
    raise RuntimeError(f"回退产物必须只包含 INDEX_HTML 字符串常量：{FALLBACK}")


def main() -> int:
    if not build_dashboard_page(check=True):
        print("dashboard page out of date: regenerate it from the editable sources")
        return 1
    source = SOURCE.read_text(encoding="utf-8")
    fallback = _load_fallback()
    source_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
    fallback_hash = hashlib.sha256(fallback.encode("utf-8")).hexdigest()
    if source_hash != fallback_hash:
        print(f"dashboard fallback out of date: source={source_hash} fallback={fallback_hash}")
        return 1
    print(f"dashboard fallback matches {source_hash}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
