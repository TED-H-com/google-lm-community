"""Untrusted long headings must not monopolize the worker's Python runtime."""

import itertools
import re
import subprocess
import sys

from glm.browser.content import enrich_structure
from glm.ingest.chunk import HEADING, Partition
from glm.ingest.titles import (
    _replace_links,
    _strip_inline_markdown,
    clean_document_title,
    cut_at_boundary,
    first_heading,
)


def test_heading_normalization_matches_existing_evidence_paths():
    previous = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)\s*$")
    for prefix, content, ending in itertools.product(
        ["# ", " ##\t", "   ###### ", "####### ", "    # "],
        ["a", "ab", "a b", "a  b", "臺灣😀", " ", "\t", "\u3000", "a\t\u3000"],
        ["", " ", "\t", "\r\n", "\n"],
    ):
        line = prefix + content + ending
        old, current = previous.match(line), HEADING.match(line)
        assert bool(old) == bool(current)
        if old and current:
            assert (current[1], current[2].rstrip() or current[2][:1]) == old.groups()
            heading_line = line if line.endswith("\n") else line + "\n"
            partition = Partition(heading_line + "Body evidence.\n", None, "", 300, 512)
            assert partition.heading(len(heading_line), len(partition.text)) == old[2]
            structure = enrich_structure(line, 0, None, extractor="markdown-v2")
            assert structure["sections"][0]["heading"] == old[2].strip()


def test_large_internal_heading_whitespace_is_bounded():
    # A subprocess timeout can stop a regex holding the GIL; an asyncio timeout
    # in the same interpreter cannot. No external service or test files needed.
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from glm.ingest.chunk import Partition; "
            "from glm.ingest.titles import first_heading; "
            "from glm.browser.content import enrich_structure; "
            "assert enrich_structure('`'*200000+'\\rX\\n', 0, None, "
            "extractor='markdown-v2')['open_fence'] is None; "
            "text = '# a' + ' ' * 200_000 + 'b\\nBody evidence.\\n'; "
            "assert first_heading(text) == 'a b'; "
            "assert enrich_structure(text, 0, None, extractor='markdown-v2')"
            "['sections'][0]['heading'] "
            "== 'a' + ' '*200000 + 'b'; "
            "p = Partition(text, None, '', 300, 512); "
            "assert p.sections[0].path == ('a' + ' ' * 200_000 + 'b')[:1000]; "
            "assert p.body == [(200005, len(text))]",
        ],
        check=True,
        capture_output=True,
        timeout=5,
    )


def test_title_link_replacement_preserves_existing_matches():
    previous = re.compile(r"\[([^\]]+)\]\([^)]+\)")
    for length in range(7):
        for letters in itertools.product("[]()a", repeat=length):
            text = "".join(letters)
            assert _replace_links(text) == previous.sub(r"\1", text)


def test_unclosed_title_links_are_bounded():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from glm.ingest.titles import first_heading, first_text_line, resolve_title; "
            "texts = ['# '+ '['*200000, 'x'+'['*200000, 'x'+'[a]('*50000]; "
            "[(first_heading(s), first_text_line(s), resolve_title(None, {}, s, {})) "
            "for s in texts]",
        ],
        check=True,
        capture_output=True,
        timeout=5,
    )


def test_long_parent_heading_preserves_truncated_child_paths():
    parent = "研究" * 10000
    text = "# " + parent + "\nParent evidence.\n"
    text += "".join(f"## Child {i}\nChild evidence {i}.\n" for i in range(100))
    partition = Partition(text, None, "", 300, 512)
    assert len(partition.sections) == 101
    assert all(section.path == parent[:1000] for section in partition.sections)


def test_title_heading_preserves_closing_hash_and_whitespace_behavior():
    previous = re.compile(r"^\s*#{1,6}\s+(.+?)\s*#*\s*$")
    for prefix, content, suffix in itertools.product(
        ["# ", "\t##\t", "####### ", "    # "],
        ["a", "臺灣😀", "a  b", " ", "\t", "\u3000", "###", "*Study*", "[Study](x)"],
        ["", " ", "###", " # #", "\t##\u3000"],
    ):
        line = prefix + content + suffix
        old = previous.match(line)
        title = _strip_inline_markdown(old[1]) if old else ""
        expected = cut_at_boundary(title, 120) if clean_document_title(title) else None
        assert first_heading(line) == expected
