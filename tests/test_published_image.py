"""The published image knows its own version whatever the service's variables say."""

from __future__ import annotations

import importlib.util
import os
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


class ImageVersionTests(unittest.TestCase):
    def load(self, stamp: str | None):
        tmp = tempfile.TemporaryDirectory(prefix="hermes-image-")
        self.addCleanup(tmp.cleanup)
        app = Path(tmp.name) / "app"
        app.mkdir()
        shutil.copy(ROOT / "server.py", app / "server.py")
        shutil.copytree(ROOT / "templates", app / "templates")
        shutil.copytree(ROOT / "template_helpers", app / "template_helpers")
        if stamp is not None:
            (app / "HERMES_VERSION").write_text(stamp + "\n", encoding="utf-8")
            (app / "TEMPLATE_BUILD").write_text("trial-3-abc1234", encoding="utf-8")
        home = Path(tmp.name) / ".hermes"
        home.mkdir()
        env = {"HERMES_HOME": str(home), "ADMIN_PASSWORD": "test-password", "HERMES_REF": "v0.20.1"}
        with patch.dict(os.environ, env, clear=True):
            spec = importlib.util.spec_from_file_location(f"image_{uuid.uuid4().hex}", app / "server.py")
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        return module

    def test_leftover_variable_does_not_change_the_version(self):
        self.assertEqual(self.load("v0.23.4").HERMES_VERSION, "v0.23.4")

    def test_build_name_is_read_from_the_image(self):
        self.assertEqual(self.load("v0.23.4").TEMPLATE_BUILD, "trial-3-abc1234")
        self.assertEqual(self.load(None).TEMPLATE_BUILD, "")

    def test_variable_is_the_fallback_outside_the_image(self):
        self.assertEqual(self.load(None).HERMES_VERSION, "v0.20.1")


if __name__ == "__main__":
    unittest.main()
