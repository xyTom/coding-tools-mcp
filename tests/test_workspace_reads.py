"""Cross-engine contract tests, using real rg and fd when installed."""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from coding_tools_mcp.server import Runtime


class WorkspaceReadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.runtime = Runtime(self.root)
        self.addCleanup(self.runtime.close)

    def put(self, name, content="needle\n"):
        path = self.root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(content.encode())
        return path

    def call(self, tool, **args):
        result = self.runtime.call_tool(tool, args)
        self.assertFalse(result["isError"], result)
        self.text = result["content"][0]["text"]
        return result["structuredContent"]

    def engines(self, name):
        helper = "_list_files_with_fd" if name == "fd" else "_search_text_with_rg"
        yield "python", patch.object(self.runtime, helper, return_value=None)
        if shutil.which(name) or (name == "fd" and shutil.which("fdfind")):
            yield name, nullcontext()

    def test_read_after_disappearance_is_not_an_internal_error(self):
        path = self.put("rotating.txt")
        resolve = self.runtime.resolve_existing

        def disappear(raw):
            resolved = resolve(raw)
            path.unlink()
            return resolved

        with patch.object(self.runtime, "resolve_existing", side_effect=disappear):
            result = self.runtime.call_tool("read_file", {"path": path.name})
        self.assertEqual(result["structuredContent"]["error"]["code"], "NOT_FOUND")

    def test_oversized_first_line_has_no_lossy_continuation(self):
        self.put("long", "abcdefghijklmnop\nnext\n")
        data = self.call("read_file", path="long", max_bytes=8)
        self.assertTrue(data["first_line_exceeds_limit"])
        self.assertIsNone(data.get("next_start_line"))
        self.assertNotIn("next_action", data)
        self.assertIn("raise max_bytes", self.text)
        self.assertNotIn("start_line=2", self.text)

    def test_directory_error_is_not_a_clean_empty_listing(self):
        self.put("keep")
        self.put("nested/hidden")
        original = Path.iterdir

        def fail(path):
            if path == self.root / "nested":
                raise OSError(errno.EIO, "simulated read failure")
            return original(path)

        with patch.object(Path, "iterdir", fail):
            result = self.runtime.call_tool("list_dir", {"path": "nested"})
            self.assertTrue(result["isError"])
            self.assertEqual(result["structuredContent"]["error"]["code"], "READ_FAILED")
            data = self.call("list_dir", recursive=True, max_depth=2)
            self.assertIn("keep", [item["path"] for item in data["entries"]])
            self.assertTrue(data["incomplete"])
            self.assertEqual(data["skipped"]["io_error"], 1)
            self.assertIn("incomplete", self.text.lower())

    def test_disappearing_or_unreadable_sibling_does_not_drop_results(self):
        self.put("keep")
        missing = self.put("gone")
        unreadable = self.put("busy")
        lstat = Path.lstat

        def fail(path):
            if path == missing:
                raise FileNotFoundError
            if path == unreadable:
                raise OSError(errno.EIO, "simulated failure")
            return lstat(path)

        with patch.object(Path, "lstat", fail):
            for engine, context in self.engines("fd"):
                with self.subTest(engine=engine), context:
                    data = self.call("list_files", max_results=1)
                    self.assertEqual([item["path"] for item in data["files"]], ["keep"])
                    self.assertFalse(data["truncated"])
                    self.assertEqual(data["skipped"]["io_error"], 1)
                    self.assertIn("incomplete", self.text.lower())

    def test_exact_cap_only_counts_eligible_files(self):
        name = "notes" if os.name == "nt" else " notes\nfile\r "
        self.put(name)
        self.put(".hidden")
        self.assertFalse(self.call("list_dir", max_entries=1)["truncated"])
        self.put("node_modules/demo/output.txt")
        for engine, context in self.engines("fd"):
            with self.subTest(engine=engine), context:
                data = self.call("list_files", max_results=1)
                self.assertEqual(data.get("engine", "python"), engine)
                self.assertEqual([x["path"] for x in data["files"]], [name])
                self.assertFalse(data["truncated"])
                data = self.call("list_files", include_ignored=True, max_results=2)
                self.assertCountEqual([x["path"] for x in data["files"]], [name, "node_modules/demo/output.txt"])
                self.assertFalse(data["truncated"])
                self.assertTrue(self.call("list_files", include_ignored=True, max_results=1)["truncated"])
        self.put("second")
        self.assertTrue(self.call("list_dir", max_entries=1)["truncated"])

    def test_search_read_roundtrip_and_unicode_columns(self):
        self.put("windows", "start\r\nneedle\r\nlast\r\n")
        self.put("classic", "start\rneedle\rlast\r")
        self.put("mixed", "start\rnext\nmore\nneedle\n")
        self.put("separators", "a\fb\u2028c\nneedle\ncontrol")
        self.put("unicode", "é🙂中文needle")
        for engine, context in self.engines("rg"):
            with self.subTest(engine=engine), context:
                data = self.call("search_text", query="^needle$", regex=True)
                hits = {hit["path"]: hit["line"] for hit in data["matches"]}
                self.assertEqual(hits, {"windows": 2, "classic": 2, "mixed": 4, "separators": 2})
                for name, line in hits.items():
                    self.assertEqual(self.call("read_file", path=name, start_line=line, max_lines=1)["content"].strip(), "needle")
                data = self.call("search_text", path="windows", query="^needle$", regex=True)
                self.assertEqual(data.get("engine", "python"), engine)
                self.assertEqual(data["matches"][0]["line"], 2)
                data = self.call("search_text", path="unicode", query="needle")
                self.assertEqual(data.get("engine", "python"), engine)
                self.assertEqual(data["matches"][0]["column"], 5)

    def test_incomplete_search_never_reports_exact_zero(self):
        self.put("busy")
        with patch.object(self.runtime, "_search_text_with_rg", return_value=None), \
             patch.object(Path, "read_bytes", side_effect=OSError(errno.EIO, "simulated failure")):
            data = self.call("search_text", query="needle")
        self.assertEqual(data["total_matches"], 0)
        self.assertFalse(data["total_matches_exact"])
        self.assertEqual(data["skipped"]["io_error"], 1)
        self.assertIn("incomplete", self.text.lower())

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_exclusions_and_ignore_win_over_positive_globs(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        self.put(".gitignore", "generated/\nignored.py\n")
        for path in ("src/ok.py", "src/deep/also.py", "generated/bad.py", "ignored.py", "other.py"):
            self.put(path)
        cases = [("*.py", {"src/ok.py", "src/deep/also.py", "other.py"}),
                 ("src/*.py", {"src/ok.py"}), ("src/**/*.py", {"src/ok.py", "src/deep/also.py"})]
        for binary, tool, key in (("fd", "list_files", "files"), ("rg", "search_text", "matches")):
            for engine, context in self.engines(binary):
                with self.subTest(engine=engine, tool=tool), context:
                    for pattern, expected in cases:
                        extra = {"query": "needle"} if tool == "search_text" else {}
                        data = self.call(tool, glob=pattern, **extra)
                        self.assertEqual(data.get("engine", "python"), engine)
                        self.assertEqual({row["path"] for row in data[key]}, expected)
