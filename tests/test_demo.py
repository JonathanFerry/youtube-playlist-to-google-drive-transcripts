"""The README quotes the offline demo's output."""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path


class Demo(unittest.TestCase):
    """The README shows the demo's real output; keep the two in step."""

    def test_readme_matches_demo(self):
        import importlib.util

        root = Path(__file__).resolve().parent.parent
        spec = importlib.util.spec_from_file_location("demo", root / "examples" / "demo.py")
        demo = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(demo)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(demo.main(), 0)
        readme = (root / "README.md").read_text(encoding="utf-8")
        block = readme.split("```text\n", 1)[1].split("```", 1)[0].rstrip("\n")
        # The first line names the Python version and commit, which vary.
        first, *rest = out.getvalue().rstrip("\n").splitlines()
        shown_first, *shown_rest = block.splitlines()
        pattern = r"Python \d+\.\d+\.\d+\S*, commit \S+"
        self.assertRegex(first, pattern)
        self.assertRegex(shown_first, pattern)
        self.assertEqual(shown_rest, rest)
