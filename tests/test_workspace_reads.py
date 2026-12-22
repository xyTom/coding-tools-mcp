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

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_search_accepts_an_explicit_hidden_prefix_but_not_hidden_descendants(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        self.put(".editorconfig")
        self.put(".gitignore", ".github/workflows/generated.yml\n")
        self.put(".github/workflows/check.yml")
        self.put(".github/workflows/.local.yml")
        self.put(".github/workflows/.temp/nested.yml")
        self.put(".github/workflows/generated.yml")
        self.put(".github/build/output.yml")
        expected = {
            ".": [],
            ".editorconfig": [".editorconfig"],
            ".github": [".github/workflows/check.yml"],
            ".github/workflows": [".github/workflows/check.yml"],
            ".github/workflows/check.yml": [".github/workflows/check.yml"],
            ".github/workflows/generated.yml": [],
            ".github/build/output.yml": [],
        }
        for engine, context in self.engines("rg"):
            with context:
                for scope, files in expected.items():
                    with self.subTest(engine=engine, path=scope):
                        result = self.call("search_text", path=scope, query="needle")
                        self.assertEqual([row["path"] for row in result["matches"]], files)
        self.put(".github/workflows/legacy.yml", "before\rneedle\r")
        result = self.call("search_text", path=".github", query="needle")
        self.assertEqual({item["path"] for item in result["matches"]},
                         {".github/workflows/check.yml", ".github/workflows/legacy.yml"})

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_nested_repositories_do_not_reset_ignored_parent_directories(self):
        roots = (".", "vendor", "docs/example", "services/app", "services/app/samples")
        for repo in roots:
            subprocess.run(["git", "init", "-q", repo], cwd=self.root, check=True)
            self.put(f"{repo}/example.txt")
        self.put(".gitignore", "vendor/\ndocs/\n")
        self.put("services/app/.gitignore", "samples/\n")
        expected = {"example.txt", "services/app/example.txt"}
        for binary, tool, key in (("fd", "list_files", "files"), ("rg", "search_text", "matches")):
            for engine, context in self.engines(binary):
                with self.subTest(engine=engine), context:
                    args = {"query": "needle"} if tool == "search_text" else {}
                    self.assertEqual({item["path"] for item in self.call(tool, **args)[key]}, expected)
                    if tool == "list_files":
                        all_files = self.call(tool, include_ignored=True)[key]
                        self.assertEqual({item["path"] for item in all_files},
                                         {(Path(repo) / "example.txt").as_posix() for repo in roots})
        self.put("example.txt", "before\rneedle\r")
        self.assertEqual({item["path"] for item in self.call("search_text", query="needle")["matches"]}, expected)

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

    def test_read_does_not_suggest_exceeding_the_protocol_maximum(self):
        self.put("wide", "x" * (1_048_576 + 1))
        data = self.call("read_file", path="wide", max_bytes=1_048_576)
        self.assertTrue(data["first_line_exceeds_limit"])
        self.assertNotIn("raise max_bytes", self.text)
        self.assertIn("maximum", self.text)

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

    def test_search_reports_byte_columns_and_preserves_valid_context_on_fallback(self):
        self.put("force", "before\rneedle\rafter")
        (self.root / "legacy").write_bytes(b"caf\xe9\nneedle ascii\nneedle caf\xe9\n")
        data = self.call("search_text", query="needle", context_lines=1)
        matches = {(item["path"], item["line"]): item for item in data["matches"]}
        self.assertEqual(matches["legacy", 2]["preview"], "needle ascii")
        self.assertEqual(matches["legacy", 2]["before"], ["[non-UTF-8 context; preview omitted]"])
        self.assertEqual(matches["legacy", 2]["after"], ["[non-UTF-8 match; preview omitted]"])
        self.assertEqual(matches["legacy", 3]["column_unit"], "byte")
        self.assertIn("byte", self.text)
        self.assertTrue(data["incomplete"])
        self.assertFalse(data["total_matches_exact"])

    def test_no_phantom_line_on_terminal_cr_and_search_ignores_bom(self):
        self.put("end", "needle\r")
        self.put("bom", "\ufeffneedle\n")
        self.put("long", "needle" + ("x" * 1000))
        for engine, context in self.engines("rg"):
            with self.subTest(engine=engine), context:
                self.assertEqual(self.call("search_text", path="end", query="^$", regex=True)["matches"], [])
                self.assertEqual(self.call("search_text", path="bom", query="needle")["matches"][0]["column"], 1)
                data = self.call("search_text", path="long", query="needle")
                self.assertTrue(data["matches"][0]["preview_truncated"])
                self.assertIn("truncated", self.text)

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
    def test_nested_git_ignores_apply_to_list_and_search_fallbacks(self):
        for repo in ("first", "second"):
            subprocess.run(["git", "init", "-q", repo], cwd=self.root, check=True)
            self.put(f"{repo}/.gitignore", "generated/\n*.generated.py\n")
            self.put(f"{repo}/src/code.py")
            self.put(f"{repo}/generated/work.py")
            self.put(f"{repo}/src/code.generated.py")
        self.put("loose.py")
        expected = {"loose.py", "first/src/code.py", "second/src/code.py"}
        entries = self.call("list_dir", recursive=True, max_depth=4)["entries"]
        self.assertEqual({row["path"] for row in entries if row["type"] == "file"}, expected)
        for binary, tool, key in (("fd", "list_files", "files"), ("rg", "search_text", "matches")):
            for engine, context in self.engines(binary):
                with self.subTest(engine=engine), context:
                    args = {"query": "needle"} if tool == "search_text" else {}
                    self.assertEqual({row["path"] for row in self.call(tool, **args)[key]}, expected)
                    self.assertEqual({row["path"] for row in self.call(tool, path="first/src", **args)[key]},
                                     {"first/src/code.py"})
        self.put("first/src/cr.txt", "prefix\rneedle\r")
        matches = self.call("search_text", query="needle", path="first")["matches"]
        self.assertEqual({row["path"] for row in matches}, {"first/src/code.py", "first/src/cr.txt"})

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_exclusions_and_ignore_win_over_positive_globs(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        self.put("src/tracked.py")
        subprocess.run(["git", "add", "src/tracked.py"], cwd=self.root, check=True)
        self.put(".gitignore", "generated/\nignored.py\ntracked.py\n")
        for path in ("src/build", "src/tmp/target", "src/code.pyc"):
            self.put(path)
        for path in ("src/ok.py", "src/deep/also.py", "generated/bad.py", "ignored.py", "other.py"):
            self.put(path)
        cases = [("*.py", {"src/ok.py", "src/deep/also.py", "other.py"}),
                 ("./src/*.py", {"src/ok.py"}), ("src/*.{py,pyc}", {"src/ok.py", "src/code.pyc"}),
                 ("src/**", {"src/ok.py", "src/deep/also.py", "src/code.pyc"}),
                 ("src/*.py", {"src/ok.py"}), ("src/**/*.py", {"src/ok.py", "src/deep/also.py"})]
        for binary, tool, key in (("fd", "list_files", "files"), ("rg", "search_text", "matches")):
            for engine, context in self.engines(binary):
                with self.subTest(engine=engine, tool=tool), context:
                    if binary == "rg":
                        target = self.call("search_text", path="src/tracked.py", query="needle")
                        self.assertEqual(target["matches"], [])
                    else:
                        ignored = self.call("list_files", include_ignored=True, glob="src/tracked.py")
                        self.assertEqual([row["path"] for row in ignored["files"]], ["src/tracked.py"])
                    for pattern, expected in cases:
                        extra = {"query": "needle"} if tool == "search_text" else {}
                        data = self.call(tool, glob=pattern, **extra)
                        self.assertEqual(data.get("engine", "python"), engine)
                        self.assertEqual({row["path"] for row in data[key]}, expected)
