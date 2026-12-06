#!/usr/bin/env python3
# Copyright 2026 Ix Infrastructure Inc.

"""What the extension adds to every Gemini session, and a ceiling on it.

Gemini loads the extension's context file (GEMINI.md) and the name and
description of every skill and agent into every session, before the user asks
anything, and resends them with every request. These tests measure that text,
fail when it grows past the ceilings below (README "Always-on context" states
the same numbers), and keep contributor notes out of the context file: they
belong in CONTRIBUTING.md, which Gemini does not load.

The MCP tool catalog is also sent every session. It is the Ix CLI's, not a
file in this repo, so it is measured from the `ix` on PATH: the server
gemini-extension.json registers is started with no backend (IX_ENDPOINT is a
closed port, HOME and IX_HOME are temporary) and asked for `tools/list`; the
test only lists tools, it never calls one. Without `ix` on PATH that test
skips, unless IX_CONTEXT_REQUIRE_IX=1 (CI's `real-ix` job) makes it fail.

    python3 hooks/tests/test_context_size.py --report   # print the sizes
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CONTEXT_FILE = REPO / "GEMINI.md"
CONTRIBUTOR_DOC = REPO / "CONTRIBUTING.md"

# Ceilings in UTF-8 bytes. Raise one only on purpose, and update README with it.
CONTEXT_FILE_MAX_BYTES = 2500
ALWAYS_ON_MAX_BYTES = 5000
# The MCP tool catalog: what Gemini declares to the model for each tool.
CATALOG_MAX_BYTES = 16000
# The parts of each `tools/list` entry the model is given.
CATALOG_FIELDS = ("name", "description", "inputSchema")

# Text that is about editing this repository rather than using Ix.
CONTRIBUTOR_MARKERS = (
    "this repo", "repo structure", "contributor", "hooks.json", "common.py",
    "install.sh", "install.ps1", "gemini-extension.json", "hookspecificoutput",
    ".gemini/settings.json",
)

_BLOCK_SCALAR_HEADER = re.compile(r"[|>](?:[+-]?[1-9]?|[1-9][+-])")


def _frontmatter(path: Path) -> dict[str, str]:
    """Top-level `key: value` pairs of a Markdown file's YAML frontmatter.

    A value that goes on over indented lines (a `|` or `>` block scalar, or a
    plain scalar wrapped onto the next line) is joined with single spaces, so
    a multi-line description is measured in full rather than as its first line.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    fields: dict[str, str] = {}
    key: str | None = None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        match = re.match(r"^([A-Za-z_-]+):\s*(.*)$", line)
        if match:
            key = match.group(1)
            value = match.group(2).strip()
            # A block scalar header (`|`, `>-`, `|2+` ...) holds no text itself.
            fields[key] = "" if _BLOCK_SCALAR_HEADER.fullmatch(value) else value
        elif key is not None and line[:1].isspace() and line.strip():
            fields[key] = f"{fields[key]} {line.strip()}".lstrip()
    return fields


def _listing_bytes(paths: list[Path]) -> int:
    """Bytes of the name and description Gemini lists for each skill or agent."""
    total = 0
    for path in paths:
        fields = _frontmatter(path)
        total += len(fields.get("name", "").encode("utf-8"))
        total += len(fields.get("description", "").encode("utf-8"))
    return total


def measure() -> dict[str, int]:
    sizes = {
        "context file (GEMINI.md)": len(CONTEXT_FILE.read_bytes()),
        "skill names and descriptions": _listing_bytes(sorted(REPO.glob("skills/*/SKILL.md"))),
        "agent names and descriptions": _listing_bytes(sorted(REPO.glob("agents/*.md"))),
    }
    sizes["total"] = sum(sizes.values())
    return sizes


def _mcp_server() -> list[str]:
    manifest = json.loads((REPO / "gemini-extension.json").read_text(encoding="utf-8"))
    server = manifest["mcpServers"]["ix-memory"]
    return [server["command"], *server.get("args", [])]


def mcp_catalog() -> list[dict]:
    """`tools/list` from the extension's MCP server, started as Gemini starts it.

    Raises unittest.SkipTest when the server's command is not on PATH.
    """
    argv = _mcp_server()
    command = shutil.which(argv[0])
    if command is None:
        if os.environ.get("IX_CONTEXT_REQUIRE_IX") == "1":
            raise AssertionError(f"`{argv[0]}` is not on PATH (IX_CONTEXT_REQUIRE_IX=1)")
        raise unittest.SkipTest(f"`{argv[0]}` is not on PATH; the MCP tool catalog is not measured")
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "context-size", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    with tempfile.TemporaryDirectory(prefix="ix-catalog-") as tmp:
        env = dict(os.environ)
        env.update({
            # No backend: listing tools needs none, and nothing can be mapped.
            "IX_ENDPOINT": "http://127.0.0.1:1",
            "IX_NO_UPDATE_CHECK": "1",
            "HOME": tmp,
            "IX_HOME": tmp,
        })
        result = subprocess.run(
            [command, *argv[1:]], input="".join(json.dumps(r) + "\n" for r in requests),
            capture_output=True, text=True, timeout=60, cwd=tmp, env=env, check=False,
        )
    for line in result.stdout.splitlines():
        if line.strip().startswith("{"):
            message = json.loads(line)
            if message.get("id") == 2:
                return message["result"]["tools"]
    raise AssertionError(f"no tools/list answer from {argv}; stderr:\n{result.stderr}")


def catalog_bytes(tools: list[dict]) -> int:
    """Bytes of each tool's name, description and input schema, as compact JSON."""
    declared = [{key: tool[key] for key in CATALOG_FIELDS if key in tool} for tool in tools]
    return len(json.dumps(declared, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


class AlwaysOnContextTest(unittest.TestCase):
    def test_context_file_within_ceiling(self) -> None:
        size = measure()["context file (GEMINI.md)"]
        self.assertLessEqual(size, CONTEXT_FILE_MAX_BYTES, "GEMINI.md grew; trim it or raise the ceiling")

    def test_always_on_total_within_ceiling(self) -> None:
        sizes = measure()
        self.assertLessEqual(sizes["total"], ALWAYS_ON_MAX_BYTES, sizes)

    def test_readme_states_the_ceilings(self) -> None:
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        for ceiling in (CONTEXT_FILE_MAX_BYTES, ALWAYS_ON_MAX_BYTES, CATALOG_MAX_BYTES):
            self.assertRegex(readme, rf"\b{ceiling:,}\b|\b{ceiling}\b")

    def test_mcp_tool_catalog_within_ceiling(self) -> None:
        tools = mcp_catalog()
        self.assertTrue(tools and all(tool.get("name") and tool.get("description") for tool in tools))
        size = catalog_bytes(tools)
        self.assertLessEqual(
            size, CATALOG_MAX_BYTES,
            f"the `ix mcp` tool catalog grew to {size} bytes ({len(tools)} tools); "
            "load fewer tools or raise the ceiling, and update README",
        )

    def test_catalog_bytes_counts_only_what_the_model_is_given(self) -> None:
        tool = {"name": "ix_x", "description": "d", "inputSchema": {"type": "object"},
                "outputSchema": {"type": "object", "properties": {"a": {"type": "string"}}},
                "annotations": {"readOnlyHint": True}}
        expected = '[{"name":"ix_x","description":"d","inputSchema":{"type":"object"}}]'
        self.assertEqual(len(expected), catalog_bytes([tool]))

    def test_skills_and_agents_have_descriptions(self) -> None:
        # A missing description would make the listing look small for the wrong reason.
        for path in sorted(REPO.glob("skills/*/SKILL.md")) + sorted(REPO.glob("agents/*.md")):
            with self.subTest(path=path.relative_to(REPO)):
                self.assertTrue(_frontmatter(path).get("description"))

    def test_multi_line_descriptions_are_measured_in_full(self) -> None:
        # A description wrapped over several lines must not be measured as its
        # first line (or as the `|` / `>` header) only.
        cases = {
            "block": "description: >-\n  one two\n  three\n",
            "literal": "description: |\n  one two\n  three\n",
            "plain": "description: one two\n  three\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            for label, body in cases.items():
                with self.subTest(style=label):
                    path = Path(tmp) / f"{label}.md"
                    path.write_text(f"---\nname: x\n{body}tools:\n  - Bash\n---\n# x\n", encoding="utf-8")
                    self.assertEqual("one two three", _frontmatter(path)["description"])
                    self.assertEqual(len("x") + len("one two three"), _listing_bytes([path]))

    def test_context_file_has_no_contributor_notes(self) -> None:
        text = CONTEXT_FILE.read_text(encoding="utf-8").lower()
        found = [marker for marker in CONTRIBUTOR_MARKERS if marker in text]
        self.assertEqual([], found, "move these to CONTRIBUTING.md")

    def test_contributor_doc_exists_and_is_not_installed(self) -> None:
        self.assertTrue(CONTRIBUTOR_DOC.exists())
        for installer in ("install.sh", "install.ps1"):
            with self.subTest(installer=installer):
                self.assertNotIn("CONTRIBUTING", (REPO / installer).read_text(encoding="utf-8"))

    def test_extension_loads_the_default_context_file(self) -> None:
        # With no contextFileName, Gemini loads GEMINI.md from the extension
        # directory and nothing else; naming another file would bypass the checks above.
        manifest = json.loads((REPO / "gemini-extension.json").read_text(encoding="utf-8"))
        self.assertIn(manifest.get("contextFileName", "GEMINI.md"), ("GEMINI.md", ["GEMINI.md"]))

    def test_no_session_start_message(self) -> None:
        # The context file is already in every session; a SessionStart message
        # repeated it and cost an `ix status` call per session.
        hooks = json.loads((REPO / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
        self.assertNotIn("SessionStart", hooks)
        self.assertFalse((REPO / "hooks" / "session_start.py").exists())


if __name__ == "__main__":
    if "--report" in sys.argv[1:]:
        for label, size in measure().items():
            print(f"{label}: {size} bytes")
        try:
            catalog = mcp_catalog()
        except unittest.SkipTest as skipped:
            print(f"MCP tool catalog: not measured ({skipped})")
        else:
            print(f"MCP tool catalog: {catalog_bytes(catalog)} bytes ({len(catalog)} tools)")
        sys.exit(0)
    unittest.main()
