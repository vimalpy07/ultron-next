"""Negative probes use only fictional targets, never the owner's database."""
import isolated_test_env as guard

import asyncio
import ast
from pathlib import Path
import socket
import sqlite3
import unittest


class Safety(unittest.TestCase):
    def test_guard_before_application_imports(self):
        for module in Path(__file__).parent.glob("test_*.py"):
            tree = ast.parse(module.read_text(encoding="utf-8-sig"))
            first = tree.body[1 if ast.get_docstring(tree) else 0]
            self.assertIsInstance(first, ast.Import, module.name)
            self.assertEqual(first.names[0].name,"isolated_test_env",module.name)

    def test_disposable_path(self):
        path = guard.ROOT / "example.sqlite3"
        conn = sqlite3.connect(path)
        conn.close()
        conn = sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)
        conn.close()

    def test_memory(self):
        db = sqlite3.connect(":memory:")
        db.close()

    def test_escape(self):
        self.assertFalse(guard.database_allowed(guard.ROOT/".."/"outside.sqlite3"))
        self.assertFalse(guard.database_allowed("relative.sqlite3"))

    def test_blocked_uri(self):
        for value in ["file:outside.db", "file://example.invalid/share.db?mode=ro",
                      guard.ROOT.as_uri()+"/%2e%2e/outside?mode=ro"]:
            self.assertFalse(guard.database_allowed(value))

    def test_sqlite_hook(self):
        with self.assertRaises(guard.IsolationError):
            sqlite3.connect("file:outside.sqlite3?mode=ro",uri=True)

    def test_loopback_blocked(self):
        with socket.socket() as sock, self.assertRaises(guard.IsolationError):
            sock.connect(("127.0.0.1",11434))

    def test_dns_blocked(self):
        with self.assertRaises(guard.IsolationError):
            socket.getaddrinfo("example.invalid",443)

    def test_asyncio(self):
        asyncio.run(asyncio.sleep(0))
