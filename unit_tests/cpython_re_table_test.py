"""
Run CPython's own regex test table through ``file_re``.

Each ``(pattern, string)`` pair from ``Lib/test/re_tests.py`` is written to a
file and scanned; the result must equal what :mod:`re` produces for the same
string. The first test does this in the default mode. The others repeat the
table for every entry point, several windows, block sizes and thread counts,
on the string alone and on the string spread over several lines, and through
``scan``; there the expected result comes from ``oracle.py``, which applies
the window rules on top of :mod:`re`. Patterns the Rust engine does not support
(backreferences, lookarounds, ...) are skipped, and the test asserts that
the supported share does not silently shrink.
"""

import ast
import re
import warnings
from pathlib import Path

import pytest

import oracle
from file_re import file_re
from file_re._file_re import _set_block_adapt, _set_block_size

TABLE = Path(__file__).parent / "resources" / "cpython_re_tests.py"


def load_table():
    """Yield ``(pattern, string)`` for every entry CPython expects to compile."""
    tree = ast.parse(TABLE.read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if getattr(node.targets[0], "id", None) != "tests":
            continue
        for item in node.value.elts:
            if not isinstance(item, ast.Tuple) or len(item.elts) < 3:
                continue
            outcome = item.elts[2]
            if not isinstance(outcome, ast.Name) or outcome.id == "SYNTAX_ERROR":
                continue
            try:
                yield ast.literal_eval(item.elts[0]), ast.literal_eval(item.elts[1])
            except ValueError:
                # A handful of entries build their string with an expression.
                continue


_snapshot = oracle.snapshot


def test_cpython_re_table(tmp_path):
    path = tmp_path / "input.txt"
    compared = 0
    unsupported = 0
    failures = []

    for pattern, text in load_table():
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                expected_re = re.compile(pattern)
            except re.error:
                continue
            try:
                compiled = file_re.compile(pattern)
            except ValueError:
                unsupported += 1
                continue

        path.write_bytes(text.encode("utf-8"))
        expected = [_snapshot(m) for m in oracle.finditer(expected_re, text)]
        got = [_snapshot(m) for m in compiled.finditer(path)]
        compared += 1
        if got != expected:
            failures.append((pattern, text, expected, got))

    assert not failures, failures[:5]
    # Guard against the table or the engine changing under us: when this was
    # written, 314 entries were supported and 45 were not.
    assert compared >= 300
    assert unsupported <= 60


def supported_entries():
    """``(pattern, re pattern, file_re pattern, string)`` for usable entries."""
    entries = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for pattern, text in load_table():
            try:
                entries.append((pattern, re.compile(pattern), file_re.compile(pattern), text))
            except (re.error, ValueError):
                continue
    return entries


@pytest.fixture(params=[1, 5, 256 * 1024], ids=lambda b: f"block{b}")
def block_size(request):
    # Small blocks are there to put chunk boundaries everywhere, so chunks
    # must not grow with the window.
    previous = _set_block_size(request.param), _set_block_adapt(request.param > 64)
    yield request.param
    _set_block_size(previous[0])
    _set_block_adapt(previous[1])


def _padded(text):
    """The table's strings are one short line; spread them over several."""
    return f"{text}\nxx {text} yy\n\n{text}\r\n{text}{text}\n-- {text}"


@pytest.mark.parametrize("padded", [False, True], ids=["plain", "padded"])
def test_cpython_re_table_in_every_mode(tmp_path, block_size, padded):
    """Every entry point, window and thread count must agree with the oracle."""
    path = tmp_path / "input.txt"
    failures = []
    for pattern, expected_re, compiled, text in supported_entries():
        raw = (_padded(text) if padded else text).encode("utf-8")
        path.write_bytes(raw)
        text = oracle.normalize(raw)
        for n in (None, 1, 2, 4):
            expected = [_snapshot(m) for m in oracle.finditer(expected_re, text, n)]
            results = {
                "finditer": [_snapshot(m) for m in compiled.finditer(path, n)],
                "threads2": [_snapshot(m) for m in compiled.finditer(path, n, threads=2)],
                "threads3+memory": [
                    _snapshot(m) for m in compiled.finditer(path, n, threads=3, max_memory=32)
                ],
            }
            for how, got in results.items():
                if got != expected:
                    failures.append((how, pattern, n, text, expected, got))
            first = compiled.search(path, n)
            if (first and _snapshot(first)) != (expected[0] if expected else None):
                failures.append(("search", pattern, n, text))
            anchored, anchored_re = compiled.match(path, n), oracle.match(expected_re, text, n)
            if (anchored and _snapshot(anchored)) != (anchored_re and _snapshot(anchored_re)):
                failures.append(("match", pattern, n, text))
            if compiled.findall(path, n, threads=2) != oracle.findall(expected_re, text, n):
                failures.append(("findall", pattern, n, text))
    assert not failures, (len(failures), failures[:5])


@pytest.mark.parametrize("threads", [1, 3])
def test_cpython_re_table_through_scan(tmp_path, block_size, threads):
    """Feed the table to ``scan`` eight patterns at a time over one text."""
    entries = supported_entries()
    path = tmp_path / "input.txt"
    failures = []
    for start in range(0, len(entries), 8):
        group = entries[start : start + 8]
        raw = "\n".join(text for *_, text in group).encode("utf-8")
        path.write_bytes(raw)
        text = oracle.normalize(raw)
        names = [f"{start + i}" for i in range(len(group))]
        ours = {name: compiled for name, (_, _, compiled, _) in zip(names, group)}
        theirs = {name: expected_re for name, (_, expected_re, _, _) in zip(names, group)}
        for n in (None, 1, 3):
            expected = [(name, _snapshot(m)) for name, m in oracle.scan(theirs, text, n)]
            got = [
                (name, _snapshot(m))
                for name, m in file_re.scan(path, ours, max_span_lines=n, threads=threads)
            ]
            if got != expected:
                failures.append(([g[0] for g in group], n, text))
    assert not failures, (len(failures), failures[:3])
