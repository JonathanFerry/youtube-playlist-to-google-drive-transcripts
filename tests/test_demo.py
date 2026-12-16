"""The README quotes the offline demo's output, as text and as an image."""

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
        self.assertEqual(block, out.getvalue().rstrip("\n"))

    def test_readme_image_matches_demo(self):
        """docs/demo.svg is rendered from the demo; regenerate it when the output changes."""
        import importlib.util

        root = Path(__file__).resolve().parent.parent
        path = root / "examples" / "render_demo_svg.py"
        spec = importlib.util.spec_from_file_location("render_demo_svg", path)
        render = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(render)
        svg = (root / "docs" / "demo.svg").read_text(encoding="utf-8")
        self.assertEqual(
            svg,
            render.render(render.demo_output()),
            "docs/demo.svg is stale: run python examples/render_demo_svg.py",
        )
