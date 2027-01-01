from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from coding_tools_mcp import server as server_module
from coding_tools_mcp.server import Runtime, _matches_globstar_segments, matches_any_glob


class GlobstarMatchingTests(unittest.TestCase):
    """`**/` matches zero or more directories, as in fd, rg and gitignore."""

    def test_many_globstar_segments_do_not_expand_exponentially(self) -> None:
        for count in (3, 6, 10, 24):
            with self.subTest(count=count):
                pattern = "/".join(f"**/dir{i}" for i in range(count)) + "/file.py"
                path = "/".join(f"dir{i}" for i in range(count)) + "/file.py"
                self.assertTrue(_matches_globstar_segments(path, pattern))
                self.assertFalse(_matches_globstar_segments(path + ".txt", pattern))

    def test_globstar_matches_zero_or_more_directories(self) -> None:
        cases = [
            ("src/m.py", "src/**/*.py", True),
            ("src/deep/er/d.py", "src/**/*.py", True),
            ("root.py", "**/*.py", True),
            ("src/m.py", "**/*.py", True),
            ("a/x.py", "**/a/**/*.py", True),
            ("src/file.py", "**/src/**", True),
            ("src/deep/file.py", "**/src/**", True),
            ("prefix/src/deep/file.py", "**/src/**", True),
            ("other/deep/file.py", "**/src/**", False),
            ("src", "**/src/**", False),
            ("nested/README.md", "**/README.md/**", False),
            ("src/m.txt", "src/**/*.py", False),
            ("other/m.py", "src/**/*.py", False),
            ("x.py", "**/a/**/*.py", False),
        ]
        for rel, pattern, expected in cases:
            with self.subTest(rel=rel, pattern=pattern):
                self.assertIs(matches_any_glob(rel, [pattern]), expected)

    def test_python_fallback_list_and_search_include_direct_children(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src" / "deep").mkdir(parents=True)
            for rel in ("root.py", "src/m.py", "src/deep/d.py"):
                (root / rel).write_text("def f():\n    pass\n", encoding="utf-8")
            runtime = Runtime(root)
            runtime.workspace.git_path = None
            try:
                # No fd/rg: exercise the Python walker these patterns go through.
                with patch.object(server_module, "cached_which", return_value=None):
                    listed = runtime.list_files({"glob": "src/**/*.py"})
                    everything = runtime.list_files({"glob": "**/*.py"})
                    found = runtime.search_text({"query": "def f", "include_globs": ["src/**/*.py"]})
            finally:
                runtime.close()
        self.assertEqual([f["path"] for f in listed["files"]], ["src/deep/d.py", "src/m.py"])
        self.assertEqual(
            [f["path"] for f in everything["files"]], ["root.py", "src/deep/d.py", "src/m.py"]
        )
        self.assertEqual(found["total_matches"], 2)

    def test_python_fallback_excludes_descendants_but_keeps_named_regular_files(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in ("src", "nested/README.md", "nested/src/a.py", "nested/src/deep/b.py"):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("def f():\n    pass\n", encoding="utf-8")
            runtime = Runtime(root)
            runtime.workspace.git_path = None
            exclusions = ["**/src/**", "**/README.md/**"]
            try:
                with patch.object(server_module, "cached_which", return_value=None):
                    listed = runtime.list_files({"exclude_patterns": exclusions})
                    found = runtime.search_text({"query": "def f", "exclude_globs": exclusions})
            finally:
                runtime.close()
        expected = ["nested/README.md", "src"]
        self.assertEqual([item["path"] for item in listed["files"]], expected)
        self.assertEqual(sorted(item["path"] for item in found["matches"]), expected)
        self.assertEqual(found["total_matches"], len(expected))

    def test_slash_patterns_are_anchored_to_the_workspace_root(self) -> None:
        files = [
            "root.py",
            "src/m.py",
            "src/deep/d.py",
            "pkg/src/m.py",
            "pkg/src/deep/d.py",
            "other/m.py",
        ]
        cases = [
            ("src/*.py", ["src/m.py"]),
            ("/src/*.py", ["src/m.py"]),
            ("src/**/*.py", ["src/deep/d.py", "src/m.py"]),
            ("src/**", ["src/deep/d.py", "src/m.py"]),
            ("**/src/*.py", ["pkg/src/m.py", "src/m.py"]),
            ("*.py", sorted(files)),
            ("m.py", ["other/m.py", "pkg/src/m.py", "src/m.py"]),
            ("**/*.py", sorted(files)),
            ("src/?.py", ["src/m.py"]),
            ("SRC/*.py", []),
            # A leading "/" anchors even a single segment, as with rg.
            ("/*.py", ["root.py"]),
            ("/m.py", []),
            ("/root.py", ["root.py"]),
            # Character classes negate with [^...] as well as [!...]
            # (globset, i.e. rg and fd), not as the set {^, ...}.
            ("[^m]*.py", ["pkg/src/deep/d.py", "root.py", "src/deep/d.py"]),
            ("[!m]*.py", ["pkg/src/deep/d.py", "root.py", "src/deep/d.py"]),
            ("[a-z]oot.py", ["root.py"]),
            ("**.py", sorted(files)),
            ("src/**.py", ["src/m.py"]),
            ("", []),
            ("src/", []),
        ]
        for pattern, expected in cases:
            with self.subTest(pattern=pattern):
                actual = sorted(rel for rel in files if matches_any_glob(rel, [pattern]))
                self.assertEqual(actual, expected)

    def test_fallback_and_fd_list_the_same_files(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in (
                "root.py",
                "src/m.py",
                "src/deep/d.py",
                "pkg/src/m.py",
                "pkg/src/deep/d.py",
            ):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("def f():\n    pass\n", encoding="utf-8")
            runtime = Runtime(root)
            runtime.workspace.git_path = None
            try:
                for pattern in ("src/*.py", "src/**/*.py", "**/src/*.py", "*.py", "/*.py", "/src/*.py", "src/**", "**", "**/*.py", "[^m]*.py"):
                    with self.subTest(pattern=pattern):
                        with patch.object(server_module, "cached_which", return_value=None):
                            fallback = runtime.list_files({"glob": pattern})
                        fast = runtime.list_files({"glob": pattern})
                        self.assertEqual(
                            [f["path"] for f in fast["files"]],
                            [f["path"] for f in fallback["files"]],
                        )
                # An anchored exclude drops only the root copy, on both engines.
                with patch.object(server_module, "cached_which", return_value=None):
                    fallback = runtime.list_files(
                        {"glob": "**/*.py", "exclude_patterns": ["src/*.py"]}
                    )
                fast = runtime.list_files(
                    {"glob": "**/*.py", "exclude_patterns": ["src/*.py"]}
                )
                self.assertEqual(
                    [f["path"] for f in fast["files"]],
                    [f["path"] for f in fallback["files"]],
                )
                self.assertIn("pkg/src/m.py", [f["path"] for f in fast["files"]])
                # An exclude pattern matching a directory drops its subtree.
                for exclusions in (["src"], ["deep/"], ["src/*"]):
                    with self.subTest(exclusions=exclusions):
                        with patch.object(server_module, "cached_which", return_value=None):
                            fallback = runtime.list_files(
                                {"glob": "**/*.py", "exclude_patterns": exclusions}
                            )
                        fast = runtime.list_files(
                            {"glob": "**/*.py", "exclude_patterns": exclusions}
                        )
                        self.assertEqual(
                            [f["path"] for f in fast["files"]],
                            [f["path"] for f in fallback["files"]],
                        )
            finally:
                runtime.close()

    @unittest.skipUnless(shutil.which("rg"), "ripgrep not installed")
    def test_anchored_patterns_agree_with_ripgrep(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = [
                "root.py",
                "src/m.py",
                "src/deep/d.py",
                "pkg/src/m.py",
                "pkg/src/deep/d.py",
                "other/m.py",
            ]
            for rel in files:
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("def f():\n    pass\n", encoding="utf-8")
            for pattern in (
                "src/*.py",
                "/src/*.py",
                "src/**/*.py",
                "**/src/*.py",
                "*.py",
                "m.py",
                "src/**",
                "/*.py",
                "/m.py",
                "[^m]*.py",
                "[!m]*.py",
                "**.py",
                "**",
            ):
                with self.subTest(pattern=pattern):
                    result = subprocess.run(
                        ["rg", "--no-config", "--files", "--hidden", "--no-ignore", "--glob", pattern],
                        cwd=root,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        check=False,
                    )
                    self.assertIn(result.returncode, (0, 1), result.stderr)
                    expected = sorted(Path(path).as_posix() for path in result.stdout.splitlines())
                    actual = sorted(rel for rel in files if matches_any_glob(rel, [pattern]))
                    self.assertEqual(actual, expected)

    def test_search_text_rg_and_fallback_agree(self) -> None:
        """Same call, same files, whether rg is on PATH or not.

        Covers the anchor (``path`` scopes the search, the pattern stays
        anchored to the workspace root), an explicitly named file (rg
        ignores ``--glob`` for one), empty and ``!``/``#``-leading
        patterns (rg negation/comment syntax), directory excludes, and
        default-excluded names below the root.
        """
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in (
                "root.py",
                "src/m.py",
                "src/deep/d.py",
                "pkg/src/m.py",
                "pkg/src/deep/d.py",
                "other/m.py",
                "!bang.py",
                "#hash.py",
                "node_modules/x.js",
                "pkg/node_modules/y.js",
            ):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("needle\n", encoding="utf-8")
            runtime = Runtime(root)
            runtime.workspace.git_path = None
            cases = [
                ({"path": "pkg", "include_globs": ["src/**/*.py"]}, []),
                (
                    {"path": "pkg", "include_globs": ["pkg/src/**/*.py"]},
                    ["pkg/src/deep/d.py", "pkg/src/m.py"],
                ),
                ({"path": "src", "include_globs": ["src/*.py"]}, ["src/m.py"]),
                ({"include_globs": ["/*.py"]}, ["!bang.py", "#hash.py", "root.py"]),
                ({"path": "src/m.py", "include_globs": ["*.txt"]}, []),
                ({"path": "src/m.py", "exclude_globs": ["src/*.py"]}, []),
                ({"path": "src/m.py", "include_globs": ["src/*.py"]}, ["src/m.py"]),
                ({"include_globs": [""]}, []),
                ({"include_globs": ["!bang.py"]}, ["!bang.py"]),
                ({"include_globs": ["#hash.py"]}, ["#hash.py"]),
                (
                    {"exclude_globs": ["src"]},
                    ["!bang.py", "#hash.py", "other/m.py", "root.py"],
                ),
                (
                    {"exclude_globs": ["deep/"]},
                    ["!bang.py", "#hash.py", "other/m.py", "pkg/src/m.py", "root.py", "src/m.py"],
                ),
                (
                    {"exclude_globs": ["src/*.py/"]},
                    [
                        "!bang.py",
                        "#hash.py",
                        "other/m.py",
                        "pkg/src/deep/d.py",
                        "pkg/src/m.py",
                        "root.py",
                        "src/deep/d.py",
                        "src/m.py",
                    ],
                ),
                (
                    {},
                    [
                        "!bang.py",
                        "#hash.py",
                        "other/m.py",
                        "pkg/src/deep/d.py",
                        "pkg/src/m.py",
                        "root.py",
                        "src/deep/d.py",
                        "src/m.py",
                    ],
                ),
            ]
            try:
                for kwargs, expected in cases:
                    with self.subTest(kwargs=kwargs):
                        fast = runtime.search_text({"query": "needle", **kwargs})
                        with patch.object(server_module, "cached_which", return_value=None):
                            fallback = runtime.search_text({"query": "needle", **kwargs})
                        self.assertEqual(
                            sorted({item["path"] for item in fast["matches"]}), expected
                        )
                        self.assertEqual(
                            sorted({item["path"] for item in fallback["matches"]}), expected
                        )
            finally:
                runtime.close()

    @unittest.skipUnless(shutil.which("rg"), "ripgrep not installed")
    def test_trailing_globstar_agrees_with_ripgrep(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = ["src", "nested/README.md", "nested/src/a.py", "nested/src/deep/b.py"]
            for rel in files:
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("def f():\n    pass\n", encoding="utf-8")
            for pattern in ("**/src/**", "**/README.md/**"):
                with self.subTest(pattern=pattern):
                    result = subprocess.run(
                        ["rg", "--no-config", "--files", "--hidden", "--no-ignore", "--glob", pattern],
                        cwd=root,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        check=False,
                    )
                    self.assertIn(result.returncode, (0, 1), result.stderr)
                    expected = sorted(Path(path).as_posix() for path in result.stdout.splitlines())
                    actual = sorted(rel for rel in files if matches_any_glob(rel, [pattern]))
                    self.assertEqual(actual, expected)


if __name__ == "__main__":
    unittest.main()
