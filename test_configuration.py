"""Configuration and identity tests use only disposable SQLite databases."""
import isolated_test_env as guard

from dataclasses import replace
import os
from pathlib import Path
import secrets
import tempfile
import unittest
from unittest.mock import patch

from ultron_next import config
from ultron_next.store import Store


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=guard.ROOT)))
        self.file = self.root / "owner.local.txt"
        self.enterContext(patch.object(config, "_OWNER_FILE", self.file))
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.root),
                                     NEXT_TOKEN=secrets.token_hex(32)))
        os.environ.pop("NEXT_OWNER", None)
        os.environ.pop("NEXT_DATABASE_URL", None)

    def test_missing_file_uses_generic_owner_and_original_location(self):
        cfg = config.Settings.load()
        self.assertEqual(cfg.owner, "Owner")
        path = self.root / "ULTRON_NEXT" / "core.sqlite3"
        self.assertEqual(cfg.database, "sqlite:///" + path.as_posix())
        self.assertFalse(path.exists())

    def test_private_setting(self):
        self.file.write_text("Example Person\n", encoding="utf-8")
        cfg = config.Settings.load()
        self.assertEqual(cfg.owner, "Example Person")
        self.assertNotIn(cfg.owner, repr(cfg))
        self.assertEqual(config.Settings(cfg.database, cfg.token).owner, cfg.owner)

    def test_environment_overrides_file_and_preserves_custom_path(self):
        self.file.write_text("Example Person", encoding="utf-8")
        url = "sqlite:///" + (self.root / "custom.sqlite3").as_posix()
        os.environ.update(NEXT_OWNER="Other Example", NEXT_DATABASE_URL=url)
        cfg = config.Settings.load()
        self.assertEqual(cfg.owner, "Other Example")
        self.assertEqual(cfg.database, url)
        self.assertEqual(replace(cfg, owner="Explicit").owner, "Explicit")

    def test_invalid_file_does_not_fall_back(self):
        for data in (b"", b" ", b"two\nlines", b"X"*61, b"\xff", b"name\x00"):
            self.file.write_bytes(data)
            with self.assertRaises(ValueError):
                config.Settings.load()

    def test_unreadable_setting_fails_closed(self):
        self.file.mkdir()
        with self.assertRaises(ValueError):
            config.Settings.load()

    def test_blank_environment_does_not_fall_back(self):
        self.file.write_text("Example Person", encoding="utf-8")
        os.environ["NEXT_OWNER"] = ""
        with self.assertRaises(ValueError):
            config.Settings.load()

    def test_invalid_path_never_redirected(self):
        os.environ["NEXT_DATABASE_URL"] = "sqlite:///relative.sqlite3"
        with self.assertRaises(ValueError):
            config.Settings.load()

    def existing(self):
        cfg = replace(config.Settings.load(), owner="Synthetic Owner")
        store = Store(cfg)
        try:
            store.initialize()
            return store.profile()
        finally:
            store.close()

    def test_reopens_same_identity(self):
        before = self.existing()
        self.file.write_text("Synthetic Owner", encoding="utf-8")
        store = Store(config.Settings.load())
        try:
            store.initialize()
            self.assertEqual(store.profile(), before)
        finally:
            store.close()

    def test_missing_or_mismatched_owner_never_replaces_identity(self):
        before = self.existing()
        for owner in (None, "Different Example"):
            if owner:
                self.file.write_text(owner, encoding="utf-8")
            store = Store(config.Settings.load())
            try:
                with self.assertRaisesRegex(ValueError, "identity mismatch"):
                    store.initialize()
                self.assertEqual(store.profile(), before)
            finally:
                store.close()
