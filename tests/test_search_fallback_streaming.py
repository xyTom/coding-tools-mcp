from __future__ import annotations

import io
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from coding_tools_mcp import server as server_module
from coding_tools_mcp.server import Runtime


class SearchFallbackStreamingTests(unittest.TestCase):
    """The Python search fallback (the engine the Docker image ships, since
    it has no rg) must not load whole files into memory: one huge log in
    the workspace OOMs the server, and serial dispatch stalls every later
    request. It streams line by line while keeping the old whole-file
    semantics: binary files and files that are not valid UTF-8 anywhere
    are skipped entirely, matches and all, and lines split on every
    boundary str.splitlines() used, not just \\n, \\r and \\r\\n."""

    def _search(self, root: Path, args: dict) -> dict:
        runtime = Runtime(root)
        runtime.workspace.git_path = None
        try:
            with patch.object(server_module, "cached_which", return_value=None):
                return runtime.search_text(args)
        finally:
            runtime.close()

    def test_fallback_does_not_read_whole_files(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "big.log").write_text(
                "filler\n" * 1000 + "needle here\n" + "filler\n" * 1000,
                encoding="utf-8",
            )
            real_read_bytes = Path.read_bytes

            def refuse_whole_read(self: Path) -> bytes:
                if self.name == "big.log":
                    raise AssertionError("search fallback read the whole file")
                return real_read_bytes(self)

            with patch.object(Path, "read_bytes", refuse_whole_read):
                found = self._search(root, {"query": "needle"})
        self.assertEqual(found["total_matches"], 1)
        self.assertEqual(found["matches"][0]["line"], 1001)

    def test_fallback_context_and_total(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.txt").write_text(
                "one\nneedle\nthree\nneedle\nfive\n", encoding="utf-8"
            )
            found = self._search(
                root, {"query": "needle", "context_lines": 1, "max_results": 1}
            )
        self.assertEqual(found["total_matches"], 2)
        self.assertEqual(len(found["matches"]), 1)
        self.assertEqual(found["matches"][0]["before"], ["one"])
        self.assertEqual(found["matches"][0]["after"], ["three"])
        self.assertTrue(found["truncated"])

    def test_fallback_keeps_every_splitlines_boundary(self) -> None:
        # Text-mode iteration only splits on \n, \r and \r\n; the old
        # splitlines() also split on the rest, so "one\u2028needle" was
        # a match on line 2 column 1, not line 1 column 5.
        boundaries = [
            "\n",
            "\r",
            "\r\n",
            "\v",
            "\f",
            "\x1c",
            "\x1d",
            "\x1e",
            "\x85",
            "\u2028",
            "\u2029",
        ]
        for boundary in boundaries:
            with self.subTest(boundary=repr(boundary)), TemporaryDirectory() as tmp:
                root = Path(tmp)
                # Bytes, not write_text: on Windows text mode would turn
                # the \r\n boundary into \r\r\n and break the fixture.
                (root / "a.txt").write_bytes(
                    f"one{boundary}needle{boundary}three\n".encode("utf-8")
                )
                found = self._search(
                    root, {"query": "needle", "context_lines": 1}
                )
                self.assertEqual(found["total_matches"], 1)
                match = found["matches"][0]
                self.assertEqual(match["line"], 2)
                self.assertEqual(match["column"], 1)
                self.assertEqual(match["preview"], "needle")
                self.assertEqual(match["before"], ["one"])
                self.assertEqual(match["after"], ["three"])

    def test_fallback_no_phantom_line_after_trailing_boundary(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.txt").write_text(
                "one\u2028needle\u2028", encoding="utf-8"
            )
            found = self._search(root, {"query": "needle", "context_lines": 1})
        self.assertEqual(found["matches"][0]["line"], 2)
        self.assertEqual(found["matches"][0]["before"], ["one"])
        self.assertEqual(found["matches"][0]["after"], [])

    def test_iter_splitlines_matches_splitlines_across_chunks(self) -> None:
        samples = [
            "",
            "\n",
            "a",
            "a\n",
            "a\n\n",
            "a\r",
            "a\r\n",
            "\r\n",
            "\r\r\n",
            "a\r\nb\rc\n",
            "one\u2028needle\u2029x",
            "a\vb\fc\x1cd\x1de\x1ef\x85g\u2028h\u2029i",
            "a\u2028\u2028b",
            "x" * 100 + "\r\n" + "y" * 100,
            "\r\n" * 10,
            "a\rb\nc\r\nd\ve\f",
        ]
        for sample in samples:
            for chunk_size in (1, 2, 3, 5, 64):
                with self.subTest(sample=repr(sample), chunk_size=chunk_size):
                    handle = io.StringIO(sample, newline="")
                    self.assertEqual(
                        list(server_module._iter_splitlines(handle, chunk_size)),
                        sample.splitlines(),
                    )

    def test_fallback_skips_binary_and_non_utf8_files_entirely(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "binary.bin").write_bytes(b"needle\x00more\nneedle\n")
            (root / "latin.txt").write_bytes(b"needle\ncaf\xe9 needle\n")
            (root / "good.txt").write_text("needle\n", encoding="utf-8")
            found = self._search(root, {"query": "needle"})
        self.assertEqual(found["total_matches"], 1)
        self.assertEqual([m["path"] for m in found["matches"]], ["good.txt"])


if __name__ == "__main__":
    unittest.main()
