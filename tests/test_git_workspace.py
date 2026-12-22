"""Round-trip real Git records through the workspace-facing MCP tools."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from coding_tools_mcp.server import Runtime


@unittest.skipUnless(shutil.which("git"), "git not installed")
class GitWorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.git("init", "-q")
        self.set_workspace(self.root)

    def set_workspace(self, root):
        self.runtime = Runtime(root)
        self.addCleanup(self.runtime.close)

    def git(self, *args, directory=None):
        subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "-c", "commit.gpgSign=false", "-c", "core.autocrlf=false", *args],
            cwd=directory or self.root, check=True, capture_output=True,
        )

    def commit(self, directory=None):
        self.git("add", "-A", directory=directory)
        self.git("commit", "-qm", "fixture", directory=directory)

    def call(self, name, **args):
        result = self.runtime.call_tool(name, args)
        self.assertFalse(result["isError"], result)
        self.text = result["content"][0]["text"]
        return result["structuredContent"]

    def assert_roundtrip(self, name, expected, **args):
        data = self.call(name, **args)
        paths = [row["path"] for row in data["entries" if name == "git_status" else "files"]]
        self.assertCountEqual(paths, expected)
        for path in paths:
            self.assertEqual(self.call("read_file", path=path)["content"], expected[path])

    def test_paths_are_never_inferred_from_display_headers(self):
        names = ["notes file.txt", "中文.txt", "normal.txt"]
        if os.name != "nt":
            names += ["a -> b.txt", " leading and trailing ", "x\ry\nz", "a\tb"]
        expected = {name: f"target {index}\n" for index, name in enumerate(names)}
        for name in [*names, "file.txt"]:
            (self.root / name).write_bytes(b"other\n")
        self.commit()
        self.git("config", "diff.mnemonicPrefix", "true")
        for name, content in expected.items():
            (self.root / name).write_bytes(content.encode())
        for tool in ("git_status", "git_diff"):
            self.assert_roundtrip(tool, expected)
        self.commit()
        self.assert_roundtrip("git_show", expected)
        self.assertEqual(self.call("git_show", include_diff=False)["files"], [])

    def test_literal_file_directory_and_history_filter(self):
        page = self.root / "page"
        page.mkdir()
        target = "page/[id].tsx"
        sibling = "page/i.tsx"
        for name in (target, sibling, "other"):
            (self.root / name).write_bytes(b"initial\n")
        self.commit()
        (self.root / sibling).write_bytes(b"newer\n")
        self.commit()
        for name in (target, sibling, "other"):
            (self.root / name).write_bytes(b"target\n")
        for tool in ("git_status", "git_diff"):
            self.assert_roundtrip(tool, {target: "target\n"}, path=target)
            self.assert_roundtrip(tool, {target: "target\n", sibling: "target\n"}, path="page")
        self.assertEqual(len(self.call("git_log", path=target)["commits"]), 1)
        self.commit()
        self.assert_roundtrip("git_show", {target: "target\n"}, paths=[target])

    def test_workspace_inside_repo_keeps_one_coordinate_system(self):
        area = self.root / "area"
        (area / "area").mkdir(parents=True)
        (area / "area" / "main.py").write_bytes(b"wrong\n")
        (area / "main.py").write_bytes(b"old\n")
        (self.root / "outside").write_bytes(b"old\n")
        self.commit()
        (self.root / "outside").write_bytes(b"outside marker\n")
        (area / "main.py").write_bytes(b"right\n")
        (area / "new.py").write_bytes(b"new\n")
        self.set_workspace(area)
        expected = {"main.py": "right\n", "new.py": "new\n"}
        for tool in ("git_status", "git_diff"):
            self.assert_roundtrip(tool, expected)
        self.assertNotIn("outside marker", self.call("git_diff")["diff"])
        self.commit()
        self.assert_roundtrip("git_show", expected)
        self.assertNotIn("outside marker", self.call("git_show")["content"])

    def test_repository_inside_workspace(self):
        (self.root / "src.txt").write_bytes(b"other\n")
        repo = self.root / "child"
        repo.mkdir()
        self.git("init", "-q", directory=repo)
        path = "child/src.txt"
        (self.root / path).write_bytes(b"old\n")
        self.commit(directory=repo)
        (self.root / path).write_bytes(b"right\n")
        for tool in ("git_status", "git_diff"):
            self.assert_roundtrip(tool, {path: "right\n"}, path="child")
        self.assertIn(path, self.call_text("git_diff", path="child"))
        self.commit(directory=repo)
        self.assert_roundtrip("git_show", {path: "right\n"}, path=path)
        self.assertEqual(len(self.call("git_log", path="child")["commits"]), 2)
        for paths in ([path, "src.txt"], ["src.txt", path]):
            failed = self.runtime.call_tool("git_diff", {"paths": paths})
            self.assertEqual(failed["structuredContent"]["error"]["code"], "INVALID_ARGUMENT")
        self.assertEqual(self.call("git_blame", path=path)["lines"][0]["content"], "right")

    def call_text(self, name, **args):
        self.call(name, **args)
        return self.text

    def test_truncated_patch_does_not_truncate_the_path(self):
        (self.root / "space name").write_bytes(b"new\n")
        diff = self.call("git_diff", max_bytes=3)
        self.assertTrue(diff["truncated"])
        self.assertEqual(diff["files"][0]["path"], "space name")
        self.assertIn("space name", self.text)
        self.commit()
        self.assertEqual(self.call("git_show", max_bytes=4)["files"][0]["path"], "space name")

    def test_rename_binary_and_deletion(self):
        (self.root / "old file").write_bytes(b"old\n")
        (self.root / "delete").write_bytes(b"remove\n")
        self.commit()
        (self.root / "old file").rename(self.root / "new file")
        (self.root / "delete").unlink()
        (self.root / "binary").write_bytes(b"\0binary\0")
        self.git("add", "-A")
        status = self.call("git_status")
        self.assertEqual(next(row for row in status["entries"] if row["path"] == "new file")["original_path"], "old file")
        self.assertTrue(self.call("git_status", max_entries=2)["truncated"])
        self.assertFalse(self.call("git_status", max_entries=3)["truncated"])
        for tool in ("git_diff", "git_show"):
            if tool == "git_show":
                self.commit()
                args = {}
            else:
                args = {"staged": True, "unstaged": False}
            files = {item["path"]: item for item in self.call(tool, **args)["files"]}
            self.assertEqual(files["new file"]["original_path"], "old file")
            self.assertTrue(files["binary"]["binary"])
            self.assertEqual(files["delete"]["status"], "deleted")

    def test_blame_reports_only_real_lines_and_pages(self):
        (self.root / "many").write_bytes(b"x\n" * 205)
        (self.root / "one").write_bytes(b"x\n")
        self.commit()
        first = self.call("git_blame", path="many")
        self.assertTrue(first["truncated"])
        self.assertIn("start_line=201", self.text)
        second = self.call("git_blame", **first["next_action"]["arguments"])
        self.assertEqual(second["end_line"], 205)
        self.assertEqual(len(second["lines"]), 5)
        self.assertFalse(second["truncated"])
        self.assertFalse(self.call("git_blame", path="many", end_line=200)["truncated"])
        self.assertEqual(self.call("git_blame", path="one")["end_line"], 1)
