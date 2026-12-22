"""Path failures that should not turn ordinary tool calls into internal errors."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from coding_tools_mcp.server import Runtime


class WorkspacePathTests(unittest.TestCase):
    def setUp(self) -> None:
        """Start a runtime in a workspace with one ordinary file."""
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / "file.txt").write_bytes(b"original")
        self.runtime = Runtime(self.root)
        self.addCleanup(self.runtime.close)

    def test_list_dir_keeps_siblings_if_an_entry_vanishes(self) -> None:
        """Remove a real file between enumeration and lstat without relying on timing."""
        transient = self.root / "build.tmp"
        transient.touch()

        def remove_temp_file(paths: list[str]) -> set[str]:
            self.assertIn(transient.name, paths)
            transient.unlink()
            return set()

        with patch.object(self.runtime.workspace, "git_ignored_paths", side_effect=remove_temp_file):
            result = self.runtime.call_tool("list_dir", {})
        self.assertFalse(result["isError"], result)
        self.assertEqual([e["path"] for e in result["structuredContent"]["entries"]], ["file.txt"])

    def test_entry_permission_errors_are_not_treated_as_disappearances(self) -> None:
        """An inaccessible entry must leave a visible diagnostic, not an exact empty result."""
        with patch("coding_tools_mcp.server.entry_for_path", side_effect=PermissionError):
            result = self.runtime.call_tool("list_dir", {})
        self.assertFalse(result["isError"])
        self.assertTrue(result["structuredContent"]["incomplete"])
        self.assertEqual(result["structuredContent"]["skipped"], {"permission_denied": 1})
        self.assertIn("incomplete", result["content"][0]["text"].lower())

    def test_file_as_ancestor_fails_before_any_write_even_in_dry_run(self) -> None:
        """Both write tools must reject impossible destinations during validation."""
        dest = "file.txt/missing/new.txt"
        changes = [
            {"action": "create", "path": "other.txt", "content": "valid"},
            {"action": "create", "path": dest, "content": "new"},
        ]
        for tool, args in (
            ("apply_changes", {"changes": changes}),
            ("apply_patch", {"patch": f"*** Begin Patch\n*** Add File: {dest}\n+new\n*** End Patch\n"}),
        ):
            for dry_run in (True, False):
                with self.subTest(tool=tool, dry_run=dry_run):
                    result = self.runtime.call_tool(tool, {**args, "dry_run": dry_run})
                    self.assertTrue(result["isError"], result)
                    self.assertEqual(result["structuredContent"]["error"]["code"], "NOT_A_DIRECTORY")
        self.assertFalse((self.root / "other.txt").exists())
        self.assertEqual((self.root / "file.txt").read_bytes(), b"original")
        # Historical Git filters need not exist in today's working tree.
        self.assertEqual(self.runtime.git_path_filter(dest), dest)

    def test_missing_directories_can_still_be_created(self) -> None:
        """Checking the nearest existing ancestor must not require every folder to exist."""
        path = "new/sub/file.txt"
        args = {"changes": [{"action": "create", "path": path, "content": "ok"}]}
        for dry_run in (True, False):
            result = self.runtime.call_tool("apply_changes", {**args, "dry_run": dry_run})
            self.assertFalse(result["isError"], result)
            self.assertEqual((self.root / path).exists(), not dry_run)

    def test_read_below_a_file_reports_a_path_error(self) -> None:
        """Some platforms report a missing path instead of ENOTDIR."""
        result = self.runtime.call_tool("read_file", {"path": "file.txt/nested.txt"})
        self.assertTrue(result["isError"], result)
        self.assertIn(result["structuredContent"]["error"]["code"], {"NOT_A_DIRECTORY", "NOT_FOUND"})
