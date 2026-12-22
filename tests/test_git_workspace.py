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

    def test_filtered_status_and_deleted_file_history(self):
        (self.root / "clean").write_bytes(b"clean\n")
        gone = self.root / "gone"
        gone.write_bytes(b"source\n")
        self.commit()
        gone.unlink()
        self.assertTrue(self.call("git_status", path="clean")["clean"])
        self.assertNotIn("Working tree clean.", self.text)
        self.assertIn("clean", self.text)
        self.assertFalse(self.call("git_status", path="gone")["clean"])
        self.assertEqual(self.call("git_log", path="gone")["commits"][0]["subject"], "fixture")
        self.commit()
        self.assertEqual(self.call("git_blame", rev="HEAD~", path="gone")["lines"][0]["content"], "source")

    def test_show_preserves_tags_blobs_and_trees(self):
        (self.root / "one.md").write_bytes(b"content\n")
        self.commit()
        self.git("tag", "-a", "-m", "Build notes 0.1", "release")
        self.git("config", "i18n.logOutputEncoding", "ISO-8859-1")
        self.git("commit", "--allow-empty", "-qm", "café")
        self.assertIn("café", self.call("git_show")["content"])
        self.assertEqual(self.call("git_show", rev="HEAD:one.md")["content"], "content\n")
        tree = self.call("git_show", rev="HEAD^{tree}")
        self.assertIn("one.md", tree["content"])
        self.assertEqual(tree["files"], [])
        tag = self.call("git_show", rev="release")
        self.assertIn("Build notes 0.1", tag["content"])
        self.assertEqual(tag["files"][0]["path"], "one.md")

    def test_unmerged_files_keep_their_patch_and_workspace_paths(self):
        sub = self.root / "nest"
        sub.mkdir()
        target = sub / "file.txt"
        target.write_bytes(b"base\n")
        self.commit()
        self.git("checkout", "-qb", "topic")
        target.write_bytes(b"topic\n")
        self.commit()
        self.git("checkout", "-q", "-")
        target.write_bytes(b"primary\n")
        self.commit()
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("merge", "topic")
        self.set_workspace(sub)
        data = self.call("git_diff")
        self.assertEqual([row["path"] for row in data["files"]], ["file.txt"])
        self.assertIn("<<<<<<<", data["diff"])
        (sub / "ordinary").write_bytes(b"unchanged\n")
        self.git("add", "nest/ordinary")
        (sub / "ordinary").write_bytes(b"changed\n")
        data = self.call("git_diff")
        self.assertCountEqual([row["path"] for row in data["files"]], ["file.txt", "ordinary"])
        self.assertIn("<<<<<<<", data["diff"])
        self.assertIn("+changed", data["diff"])
        self.assertIn("file.txt", [row["path"] for row in self.call("git_diff", staged=True, unstaged=False)["files"]])
        target.write_bytes(b"resolved\n")
        self.commit()
        self.assertEqual(self.call("git_show")["files"][0]["path"], "file.txt")

    def test_blame_source_lines_are_not_porcelain_headers(self):
        content = "a" * 40 + " 32 99 test\rnumber"
        (self.root / "notes").write_bytes((content + "\nsecond\n").encode())
        self.commit()
        row = self.call("git_blame", path="notes", max_lines=1)
        self.assertEqual(row["lines"][0]["content"], content)
        self.assertEqual(row["lines"][0]["line"], 1)
        self.assertTrue(row["truncated"])

    @unittest.skipIf(os.name == "nt", "creating file symlinks may require privileges")
    def test_git_path_filters_keep_a_tracked_link_name(self):
        for name in ("a", "b"):
            (self.root / name).write_bytes(name.encode())
        link = self.root / "link"
        link.symlink_to("a")
        self.commit()
        link.unlink()
        link.symlink_to("b")
        self.assertEqual(self.call("git_status", path="link")["entries"][0]["path"], "link")
        self.assertEqual(self.call("git_diff", path="link")["files"][0]["path"], "link")
        (self.root / "b").unlink()
        for name in ("git_status", "git_log", "git_diff"):
            with self.subTest(tool=name):
                result = self.runtime.call_tool(name, {"path": "link"})
                self.assertEqual(result["structuredContent"]["error"]["code"], "NOT_FOUND")
                self.assertNotIn(str(self.root), result["content"][0]["text"])

    def test_untracked_file_disappears_between_listing_and_diff(self):
        temporary = self.root / "vanishing"
        temporary.write_bytes(b"temporary\n")
        invoke = self.runtime._run_git_bytes

        def after_listing(cmd, **kwargs):
            if "--no-index" in cmd:
                temporary.unlink()
            return invoke(cmd, **kwargs)

        self.runtime._run_git_bytes = after_listing
        diff = self.call("git_diff")
        self.assertTrue(diff["warnings"])
        self.assertIn("could not be diffed", self.text)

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
