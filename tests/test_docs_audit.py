from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


class DocsAndNotebookAuditTests(unittest.TestCase):
    def test_relative_markdown_links_exist(self) -> None:
        files = [REPO_ROOT / "README.md"]
        files += sorted((REPO_ROOT / "docs").glob("*.md"))
        files += sorted((REPO_ROOT / "codelab").glob("*.md"))
        files += sorted((REPO_ROOT / "qnx" / "runtime").glob("*.md"))
        broken: list[str] = []
        for path in files:
            text = path.read_text(encoding="utf-8", errors="replace")
            for match in re.finditer(r"!?\[[^\]]*\]\(([^)]+)\)", text):
                target = match.group(1).strip()
                if target.startswith(("http://", "https://", "#", "mailto:")):
                    continue
                target = target.split("#", 1)[0]
                if not target:
                    continue
                if not (path.parent / target).resolve().exists():
                    broken.append(f"{path.relative_to(REPO_ROOT)} -> {target}")
        self.assertEqual(broken, [])

    def test_readme_does_not_duplicate_colab_badge_block(self) -> None:
        text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertEqual(text.count("https://colab.research.google.com/assets/colab-badge.svg"), 1)

    def test_notebook_outputs_are_present_and_error_free(self) -> None:
        notebook = json.loads(
            (REPO_ROOT / "codelab" / "QVM_Guard_Colab.ipynb").read_text(encoding="utf-8")
        )
        code_cells = [cell for cell in notebook["cells"] if cell["cell_type"] == "code"]
        self.assertGreater(len(code_cells), 5)
        for index, cell in enumerate(code_cells):
            self.assertIsNotNone(cell.get("execution_count"), f"code cell {index} not executed")
            self.assertTrue(cell.get("outputs"), f"code cell {index} has no saved outputs")
            for output in cell["outputs"]:
                self.assertNotEqual(output.get("output_type"), "error", f"code cell {index} error output")

        # Colab clones into a relative "qvm-guard" directory; the bootstrap
        # must resolve it BEFORE chdir/sys.path or Python cells fail with
        # ModuleNotFoundError in a fresh Colab runtime.
        bootstrap = "".join(code_cells[0].get("source", []))
        self.assertIn("os.chdir(repo)", bootstrap)
        before_chdir = bootstrap[: bootstrap.index("os.chdir(repo)")]
        self.assertGreaterEqual(before_chdir.count(".resolve()"), 3)
        self.assertNotIn('repo = pathlib.Path("qvm-guard")', bootstrap)
        self.assertIn('src_dir = str(repo / "src")', bootstrap)
        self.assertIn('sys.path.insert(0, src_dir)', bootstrap)
        markdown = "\n".join(
            "".join(cell.get("source", []))
            for cell in notebook["cells"]
            if cell["cell_type"] == "markdown"
        )
        self.assertNotIn("](../qnx/", markdown)


if __name__ == "__main__":
    unittest.main()
