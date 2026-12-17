"""Import boundaries for the shared contracts and their consumers."""
import isolated_test_env

import ast
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parent
CONSUMERS = ("interaction", "orchestration", "voice")
NAMES = ("Payload", "Scope", "Correction", "Note")


class ArchitectureTests(unittest.TestCase):
    def test_reexports_are_identical(self):
        from ultron_next import api, contracts
        for name in NAMES:
            self.assertIs(getattr(api, name), getattr(contracts, name))
        self.assertIs(api.Note.__base__, contracts.Correction)
        self.assertIs(api.Chat.__base__, api.Ask)
        self.assertIs(api.Ask.__base__, contracts.Payload)

    def test_single_definitions(self):
        locations = {name: [] for name in NAMES}
        for file in (ROOT / "ultron_next").glob("*.py"):
            for node in ast.parse(file.read_bytes()).body:
                if isinstance(node, ast.ClassDef) and node.name in locations:
                    locations[node.name].append(file.name)
                if isinstance(node, ast.Assign) and any(
                        isinstance(t, ast.Name) and t.id == "Scope" for t in node.targets):
                    locations["Scope"].append(file.name)
        self.assertEqual(locations, {name:["contracts.py"] for name in NAMES})

    def test_direct_imports(self):
        for name in CONSUMERS:
            tree = ast.parse((ROOT / "ultron_next" / (name + ".py")).read_bytes())
            imports = [n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
            self.assertFalse(any(n.module in ("api", "ultron_next.api") for n in imports))
            names = {a.name for n in imports if n.module == "contracts" for a in n.names}
            self.assertIn("Correction", names)
            if name == "interaction":
                self.assertIn("Note", names)

    def test_fresh_imports(self):
        # -I removes the project path. Restore only this checkout, then install
        # its test guard before importing any application code in each process.
        probe = """
import sys
sys.path.insert(0, sys.argv[1])
import isolated_test_env as guard
import importlib
importlib.import_module("ultron_next." + sys.argv[2])
for name in ("fastapi", "ultron_next.api", "tkinter"):
    if name in sys.modules:
        raise RuntimeError("Unexpected dependency: " + name)
if guard.databases or guard.blocked:
    raise RuntimeError("Import attempted I/O")
"""
        for name in ("contracts", *CONSUMERS):
            with self.subTest(module=name):
                result = subprocess.run([sys.executable, "-I", "-B", "-c", probe, str(ROOT), name],
                                        cwd=ROOT, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, f"Import boundary failed for {name}")
