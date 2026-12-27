"""Non-regular workspace entries must not hang the file tools.

A FIFO has no writer in these tests, so opening it for reading would block
forever; every tool below has to refuse or skip it instead. The tests are
POSIX-only because ``os.mkfifo`` is.
"""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from coding_tools_mcp import server as server_module
from coding_tools_mcp.patching import FileBaseline
from coding_tools_mcp.server import Runtime


@unittest.skipUnless(hasattr(os, "mkfifo"), "requires POSIX FIFOs")
class NonRegularFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / "a.txt").write_text("hello needle\n", encoding="utf-8")
        os.mkfifo(self.root / "pipe")
        self.runtime = Runtime(self.root)
        self.addCleanup(self.runtime.close)

    def error_code(self, tool: str, args: dict) -> str:
        result = self.runtime.call_tool(tool, args)
        self.assertTrue(result["isError"], result)
        return result["structuredContent"]["error"]["code"]

    def test_read_file_refuses_a_fifo(self) -> None:
        self.assertEqual(
            self.error_code("read_file", {"path": "pipe"}), "NOT_A_REGULAR_FILE"
        )

    def test_view_image_refuses_a_fifo(self) -> None:
        self.assertEqual(
            self.error_code("view_image", {"path": "pipe"}), "NOT_A_REGULAR_FILE"
        )

    def test_search_text_refuses_a_fifo_path(self) -> None:
        self.assertEqual(
            self.error_code("search_text", {"query": "needle", "path": "pipe"}),
            "NOT_A_REGULAR_FILE",
        )

    def test_search_fallback_skips_a_fifo_in_the_tree(self) -> None:
        with patch.object(server_module, "cached_which", return_value=None):
            result = self.runtime.search_text({"query": "needle"})
        self.assertEqual([m["path"] for m in result["matches"]], ["a.txt"])

    def test_list_fallback_skips_a_fifo_in_the_tree(self) -> None:
        with patch.object(server_module, "cached_which", return_value=None):
            result = self.runtime.list_files({})
        self.assertEqual([f["path"] for f in result["files"]], ["a.txt"])

    def test_git_blame_refuses_a_fifo(self) -> None:
        self.assertEqual(
            self.error_code("git_blame", {"path": "pipe"}), "NOT_A_REGULAR_FILE"
        )

    def test_baseline_matches_treats_a_fifo_as_changed(self) -> None:
        baseline = FileBaseline.capture(self.root / "a.txt")
        (self.root / "a.txt").unlink()
        os.mkfifo(self.root / "a.txt")
        self.assertFalse(baseline.matches(self.root / "a.txt"))

    def test_non_git_diff_fallback_does_not_read_a_fifo(self) -> None:
        # A baseline recorded for a path that is now a FIFO: the fallback
        # must treat it as deleted instead of opening (and hanging on) it.
        self.runtime.patch_baselines = {
            "a.txt": "hello needle\n",
            "pipe": "old\n",
        }
        result = self.runtime.git_diff({})
        self.assertIn("non-git diff fallback", result["warnings"])
        self.assertEqual(
            [(f["path"], f["status"]) for f in result["files"]],
            [("pipe", "deleted")],
        )

    def test_apply_changes_refuses_a_fifo_target(self) -> None:
        # write/edit/delete each capture a baseline of the existing target
        # first, so each must hit the non-regular guard in capture (a
        # "create" would only fail later as already-exists).
        changes = [
            {"action": "write", "path": "pipe", "content": "x", "revision": "r"},
            {
                "action": "edit",
                "path": "pipe",
                "revision": "r",
                "edits": [{"op": "replace", "start_line": 1, "end_line": 1, "content": "x"}],
            },
            {"action": "delete", "path": "pipe", "revision": "r"},
        ]
        for change in changes:
            with self.subTest(action=change["action"]):
                result = self.runtime.call_tool(
                    "apply_changes", {"changes": [change]}
                )
                self.assertTrue(result["isError"], result)
                error = result["structuredContent"]["error"]
                self.assertEqual(error["code"], "PATCH_FAILED")
                self.assertIn("non-regular", error["message"])
                self.assertTrue((self.root / "pipe").exists())

    def test_apply_patch_refuses_a_fifo_target(self) -> None:
        for patch_text in (
            "*** Begin Patch\n*** Update File: pipe\n@@\n-old\n+new\n*** End Patch\n",
            "*** Begin Patch\n*** Delete File: pipe\n*** End Patch\n",
        ):
            with self.subTest(patch=patch_text.splitlines()[1]):
                result = self.runtime.call_tool("apply_patch", {"patch": patch_text})
                self.assertTrue(result["isError"], result)
                error = result["structuredContent"]["error"]
                self.assertEqual(error["code"], "PATCH_FAILED")
                self.assertIn("non-regular", error["message"])


if __name__ == "__main__":
    unittest.main()
