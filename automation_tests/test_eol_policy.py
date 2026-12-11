from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class EolPolicyTests(unittest.TestCase):
    def test_gitattributes_normalizes_text_and_preserves_windows_scripts(self):
        attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8")

        self.assertIn("* text=auto eol=lf", attributes)
        for extension in ("ps1", "bat", "cmd"):
            self.assertIn(f"*.{extension} text eol=crlf", attributes)

    def test_common_binary_formats_are_excluded_from_text_conversion(self):
        attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8")

        for extension in ("png", "jpg", "gif", "pdf", "sqlite3", "woff2", "zip"):
            self.assertIn(f"*.{extension} binary", attributes)

    def test_editorconfig_matches_worktree_line_endings(self):
        editorconfig = (ROOT / ".editorconfig").read_text(encoding="utf-8")

        self.assertIn("[*.{py,html,css,js,json,md,yml,yaml}]\nend_of_line = lf", editorconfig)
        self.assertIn("[*.{ps1,bat,cmd}]\nend_of_line = crlf", editorconfig)


if __name__ == "__main__":
    unittest.main()
