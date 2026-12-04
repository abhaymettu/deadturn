"""C1 (core imports) and C8 (no harness names in the core)."""

import ast
import os

CORE = os.path.join(os.path.dirname(__file__), "..", "src", "deadturn", "core")
ALLOWED = {"__future__", "dataclasses", "enum", "hashlib", "json", "re", "typing", "math"}


def _core_files():
    return sorted(os.path.join(CORE, f) for f in os.listdir(CORE) if f.endswith(".py"))


def test_C1_core_imports_only_pure_modules():
    bad = []
    for path in _core_files():
        tree = ast.parse(open(path, encoding="utf-8").read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:  # relative: inside the core
                    continue
                mods = [(node.module or "").split(".")[0]]
            elif isinstance(node, ast.Call) and getattr(node.func, "id", "") == "__import__":
                mods = ["__import__"]
            else:
                continue
            bad += [f"{os.path.basename(path)}: {m}" for m in mods if m not in ALLOWED]
    assert not bad, bad
    assert len(_core_files()) >= 5


def test_C8_core_names_no_harness():
    for path in _core_files():
        text = open(path, encoding="utf-8").read().lower()
        for word in ("statev2", "orchestration_v2", "t3code", ".t3/"):
            assert word not in text, (path, word)
