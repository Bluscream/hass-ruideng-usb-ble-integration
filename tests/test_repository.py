"""Repository-wide checks: size limits, translations and manifest consistency."""

from __future__ import annotations

import ast
import json
from pathlib import Path

from custom_components.ruideng_usb_meter.config_flow import BLE_NAME_PATTERNS
from custom_components.ruideng_usb_meter.const import DOMAIN

ROOT = Path(__file__).parent.parent
COMPONENT = ROOT / "custom_components" / DOMAIN
FILE_LIMIT = 1000
FUNCTION_LIMIT = 200


def _sources() -> list[Path]:
    return sorted([*COMPONENT.rglob("*.py"), *(ROOT / "tests").rglob("*.py")])


def test_source_glob_matches_files() -> None:
    # Guards the limits below: an empty glob would make them pass vacuously.
    assert len(_sources()) > 15


def test_no_file_over_limit() -> None:
    over = [
        f"{path.relative_to(ROOT)}: {lines} lines"
        for path in _sources()
        if (lines := len(path.read_text(encoding="utf-8").splitlines())) > FILE_LIMIT
    ]
    assert not over, "files over the size limit:\n" + "\n".join(over)


def test_no_function_over_limit() -> None:
    over = []
    for path in _sources():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                length = (node.end_lineno or node.lineno) - node.lineno + 1
                if length > FUNCTION_LIMIT:
                    over.append(f"{path.relative_to(ROOT)}:{node.lineno} {node.name}: {length}")
    assert not over, "functions over the size limit:\n" + "\n".join(over)


def _key_paths(tree: object, prefix: str = "") -> set[str]:
    if not isinstance(tree, dict):
        return {prefix}
    return {path for key, value in tree.items() for path in _key_paths(value, f"{prefix}/{key}")}


def test_translations_match_strings() -> None:
    strings = json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))
    english = json.loads((COMPONENT / "translations" / "en.json").read_text(encoding="utf-8"))
    german = json.loads((COMPONENT / "translations" / "de.json").read_text(encoding="utf-8"))
    assert english == strings
    assert _key_paths(german) == _key_paths(strings)


def test_manifest_matchers_match_flow() -> None:
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["domain"] == DOMAIN
    assert tuple(m["local_name"] for m in manifest["bluetooth"]) == BLE_NAME_PATTERNS
    assert all(m["connectable"] for m in manifest["bluetooth"])
