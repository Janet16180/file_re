"""
Tests for what 3.0 adds on top of the scanner: ``scan``, ``threads`` and
``max_memory``, the Rust ``Match`` type, ``errors="replace"``, the extra
compression formats, path-like arguments and the compile cache.

Result equivalence across modes, threads and block sizes is covered by
``differential_test.py``; this file checks the API surface.
"""

import bz2
import os
import re
import threading
from pathlib import Path

import pytest

import file_re as file_re_module
from file_re import Match, file_re

RESOURCES = Path(__file__).parent / "resources"
LOG = (
    "INFO start\nERROR: disk failed code=12\nBEGIN TXN id=1\n  step one\n"
    "END TXN\nERROR: net failed code=7\nINFO done\n"
)


@pytest.fixture
def log(tmp_path):
    path = tmp_path / "app.log"
    path.write_text(LOG)
    return path


# -- scan --------------------------------------------------------------------


def test_scan_yields_names_and_matches_in_file_order(log):
    patterns = {
        "err": r"ERROR: (\w+)",
        "txn": r"BEGIN TXN id=(\d+)\n(?:.*\n){0,3}END TXN",
        "code": r"code=(\d+)",
    }
    got = [(name, m.group(1)) for name, m in file_re.scan(log, patterns, max_span_lines=5)]
    assert got == [
        ("err", "disk"),
        ("code", "12"),
        ("txn", "1"),
        ("err", "net"),
        ("code", "7"),
    ]


def test_scan_is_exported_at_module_level(log):
    assert [n for n, _ in file_re_module.scan(log, {"a": "INFO"})] == ["a", "a"]


def test_scan_ties_follow_pattern_order(log):
    got = [name for name, _ in file_re.scan(log, {"b": r"ERROR", "a": r"ERROR: \w+"})]
    assert got == ["b", "a", "b", "a"]


def test_scan_patterns_overlap_independently(log):
    # "whole" swallows the line; "word" still reports every word in it.
    got = [(n, m.group()) for n, m in file_re.scan(log, {"whole": r"INFO .*", "word": r"start|done"})]
    assert got == [("whole", "INFO start"), ("word", "start"), ("whole", "INFO done"), ("word", "done")]


def test_scan_accepts_compiled_patterns_with_their_own_flags(log):
    patterns = {"upper": "error", "any": file_re.compile("error", re.IGNORECASE)}
    assert [n for n, _ in file_re.scan(log, patterns)] == ["any", "any"]
    assert [n for n, _ in file_re.scan(log, patterns, re.IGNORECASE)] == ["upper", "any"] * 2


def test_scan_names_can_be_any_object(log):
    key = ("level", 3)
    assert [n for n, _ in file_re.scan(log, {key: "INFO"})] == [key, key]


def test_scan_rejects_bad_arguments(log):
    with pytest.raises(ValueError):
        file_re.scan(log, {})
    with pytest.raises(ValueError):
        file_re.scan(log, {"a": "("})
    with pytest.raises(ValueError):
        file_re.scan(log, {"a": "x"}, threads=-1)
    with pytest.raises(ValueError):
        file_re.scan(log, {"a": "x"}, max_memory=0)
    with pytest.raises(ValueError):
        file_re.scan(log, {"a": "x"}, max_span_lines=0)
    with pytest.raises(OSError):
        file_re.scan(log.with_name("missing.log"), {"a": "x"})


@pytest.mark.parametrize("threads", [0, 1, 2, 7])
@pytest.mark.parametrize("n", [None, 1, 3])
def test_threads_do_not_change_results(tmp_path, threads, n):
    path = tmp_path / "big.log"
    lines = [f"line {i} " + ("ERROR x" if i % 7 == 0 else "ok") + f" id={i}\n" for i in range(40000)]
    path.write_text("".join(lines))
    expected = [m.span() for m in file_re.finditer(r"ERROR \w id=(\d+)", path, max_span_lines=n)]
    assert len(expected) == 5715
    got = [
        m.span()
        for m in file_re.finditer(r"ERROR \w id=(\d+)", path, max_span_lines=n, threads=threads)
    ]
    assert got == expected
    for max_memory in (4096, 1 << 20):
        found = file_re.findall(
            r"ERROR \w id=(\d+)", path, max_span_lines=n, threads=threads, max_memory=max_memory
        )
        assert len(found) == len(expected)
    names = [
        name
        for name, _ in file_re.scan(
            path, {"e": r"ERROR", "seven": r"id=\d*7\b"}, max_span_lines=n, threads=threads
        )
    ]
    assert names.count("e") == 5715 and names.count("seven") == 4000


def test_error_in_the_middle_is_raised_after_earlier_matches(tmp_path):
    path = tmp_path / "bad.log"
    good = b"needle here\n" * 50000
    path.write_bytes(good + b"\xff\xfe broken\n" + good)
    for threads in (1, 4):
        seen = 0
        with pytest.raises(OSError):
            for _ in file_re.finditer("needle", path, max_span_lines=1, threads=threads):
                seen += 1
        assert 0 < seen <= 50000


def test_iterator_can_be_shared_between_threads(tmp_path):
    path = tmp_path / "many.log"
    path.write_text("x\n" * 20000)
    it = file_re.finditer("x", path, max_span_lines=1)
    counts = []

    def drain():
        n = 0
        while True:
            try:
                next(it)
            except StopIteration:
                break
            except RuntimeError:
                continue  # the other thread was inside the iterator
            n += 1
        counts.append(n)

    workers = [threading.Thread(target=drain) for _ in range(2)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    assert sum(counts) == 20000


# -- Match -------------------------------------------------------------------


def test_match_mirrors_re_match(tmp_path):
    path = tmp_path / "f.txt"
    text = "héllo key=ß12 (opt)\nnext\n"
    path.write_text(text, encoding="utf-8")
    pattern = r"(?P<key>\w+)=(?P<value>\w+)(?P<missing>!)?"
    ours = file_re.search(pattern, path)
    theirs = re.search(pattern, text)
    assert isinstance(ours, Match)
    assert ours.group() == theirs.group()
    assert ours.group(0, 1, "value") == theirs.group(0, 1, "value")
    assert ours.group("missing") is None
    assert ours[1] == theirs[1] and ours["value"] == theirs["value"]
    assert ours.groups() == theirs.groups()
    assert ours.groups("-") == theirs.groups("-")
    assert ours.groupdict() == theirs.groupdict()
    assert ours.groupdict("-") == theirs.groupdict("-")
    assert (ours.start(), ours.end(), ours.span()) == (theirs.start(), theirs.end(), theirs.span())
    for group in (0, 1, 2, 3, "key", "value", "missing"):
        assert ours.span(group) == theirs.span(group)
        assert ours.start(group) == theirs.start(group)
        assert ours.end(group) == theirs.end(group)
    assert repr(ours) == "<file_re.Match object; span=(6, 13), match='key=ß12'>"
    assert str(ours) == repr(ours)


def test_match_group_errors(log):
    m = file_re.search(r"(?P<level>ERROR): (\w+)", log)
    with pytest.raises(IndexError):
        m.group(3)
    with pytest.raises(IndexError):
        m.group(-1)
    with pytest.raises(KeyError):
        m.group("nope")
    with pytest.raises(IndexError):
        m.span(9)
    with pytest.raises(TypeError):
        Match()


def test_matches_outlive_the_scan(tmp_path):
    path = tmp_path / "f.txt"
    path.write_text("".join(f"row {i}\n" for i in range(30000)))
    kept = list(file_re.finditer(r"row (\d+)", path, max_span_lines=1))
    path.unlink()
    assert [m.group(1) for m in kept[::5000]] == ["0", "5000", "10000", "15000", "20000", "25000"]
    before_last = len("".join(f"row {i}\n" for i in range(29999)))
    assert kept[-1].span() == (before_last, before_last + len("row 29999"))


# -- errors ------------------------------------------------------------------


def test_invalid_utf8_raises_by_default_and_can_be_replaced(tmp_path):
    path = tmp_path / "latin1.txt"
    raw = "caf\xe9 au lait\nna\xefve\n".encode("latin-1")
    path.write_bytes(raw)
    for n in (None, 1):
        with pytest.raises(OSError):
            file_re.findall(r"\w+", path, max_span_lines=n)
        expected = re.findall(r"\w+", raw.decode("utf-8", "replace"))
        assert file_re.findall(r"\w+", path, max_span_lines=n, errors="replace") == expected
    m = file_re.search("�", path, errors="replace")
    assert m.span() == (3, 4)
    assert file_re.match("caf.", path, errors="replace").group() == "caf�"
    assert file_re.compile("na.ve").search(path, errors="replace").span() == (13, 18)
    with pytest.raises(ValueError):
        file_re.search("x", path, errors="ignore")


# -- compression, paths, cache ----------------------------------------------


@pytest.mark.parametrize("suffix", [".gz", ".xz", ".zst", ".bz2"])
@pytest.mark.parametrize("n", [None, 1])
def test_compressed_formats_read_like_the_plain_file(suffix, n):
    plain = RESOURCES / "simple_file.txt"
    packed = RESOURCES / f"simple_file.txt{suffix}"
    pattern = r"(\d{3})-(\d{3})-(\d{4})"
    expected = file_re.findall(pattern, plain, max_span_lines=n)
    assert expected
    assert file_re.findall(pattern, packed, max_span_lines=n) == expected
    assert file_re.findall(pattern, packed, max_span_lines=1, threads=2) == file_re.findall(
        pattern, plain, max_span_lines=1
    )


def test_concatenated_bz2_streams_are_read_to_the_end(tmp_path):
    path = tmp_path / "two.txt.bz2"
    path.write_bytes(bz2.compress(b"first part\n") + bz2.compress(b"second part\n"))
    assert file_re.findall(r"(\w+) part", path) == ["first", "second"]


def test_corrupt_archive_is_an_os_error(tmp_path):
    for suffix in (".zst", ".bz2", ".gz", ".xz"):
        path = tmp_path / f"broken{suffix}"
        path.write_bytes(b"this is not an archive at all")
        with pytest.raises(OSError):
            file_re.findall("x", path)


def test_path_like_arguments(log):
    class Custom:
        def __fspath__(self):
            return str(log)

    for path in (str(log), log, Custom(), os.fspath(log)):
        assert file_re.search("ERROR", path).span() == (11, 16)
        assert len(file_re.findall("ERROR", path)) == 2
        assert len(list(file_re.finditer("ERROR", path))) == 2
        assert file_re.match("INFO", path) is not None
        assert file_re.compile("ERROR").search(path) is not None
        assert len(list(file_re.scan(path, {"e": "ERROR"}))) == 2
    with pytest.raises(TypeError):
        file_re.search("ERROR", 42)


def test_module_functions_cache_compiled_patterns(log):
    # Same pattern with different flags must not share a cache entry.
    assert file_re.findall("error", log) == []
    assert file_re.findall("error", log, re.IGNORECASE) == ["ERROR", "ERROR"]
    assert file_re.findall("error", log) == []
    # More distinct patterns than the cache holds still all work.
    for i in range(700):
        assert file_re.findall(f"code=({i})\\b", log) == ([str(i)] if i in (7, 12) else [])


def test_line_mode_keeps_newline_consuming_patterns_within_a_line(tmp_path):
    path = tmp_path / "f.txt"
    path.write_text("a b\nc  d\n\ne\n")
    assert file_re.findall(r"[^ ]+", path, max_span_lines=1) == ["a", "b", "c", "d", "e"]
    assert file_re.findall(r"\s+", path, max_span_lines=1) == [" ", "  "]
    assert file_re.findall(r"(\w)\n", path, max_span_lines=1) == []
    assert file_re.findall(r"b\n|d", path, max_span_lines=1) == ["d"]
    assert file_re.findall(r"(?P<w>\w)(\s|x)?", path, max_span_lines=1) == [
        ("a", " "), ("b", None), ("c", " "), ("d", None), ("e", None)
    ]


def test_version():
    assert file_re_module.__version__ == "3.0.0"


# -- automatic window --------------------------------------------------------


@pytest.mark.parametrize(
    "pattern, flags, asked, used",
    [
        # Cannot consume a line end: one line is always enough.
        (r"ERROR: (\w+) code=(\d+)", 0, None, 1),
        (r".+", 0, None, 1),
        (r"^$", re.MULTILINE, None, 1),
        (r"ERROR", 0, 20, 1),
        # A bounded number of line ends.
        (r"BEGIN\n(?:.*\n){0,3}END", 0, None, 5),
        (r"a\sb", 0, None, 2),
        (r"a\n|b\n\n|c", 0, None, 3),
        (r"BEGIN\n(?:.*\n){0,3}END", 0, 3, 3),
        (r"BEGIN\n(?:.*\n){0,3}END", 0, 9, 5),
        # No bound, or too wide to be worth it: what was asked for stands.
        (r"\s+", 0, None, None),
        (r".+", re.DOTALL, None, None),
        (r"[^x]*", 0, None, None),
        (r"(?:a\n){0,300}", 0, None, None),
        (r"\s+", 0, 4, 4),
    ],
)
def test_window_is_narrowed_to_what_the_pattern_can_span(pattern, flags, asked, used):
    from file_re._file_re import _effective_span_lines

    assert _effective_span_lines(pattern, flags, asked) == used


def test_default_mode_gives_whole_file_results_for_bounded_patterns(tmp_path):
    path = tmp_path / "f.txt"
    text = "".join(f"BEGIN {i}\nmid\nEND {i}\n" + "filler\n" * (i % 4) for i in range(20000))
    path.write_text(text)
    pattern = r"BEGIN (\d+)\n(?:.*\n){0,2}END \1?"
    expected = [m.span() for m in re.finditer(pattern.replace(r"\1?", ""), text)]
    for threads in (1, 4):
        got = [m.span() for m in file_re.finditer(r"BEGIN (\d+)\n(?:.*\n){0,2}END ", path, threads=threads)]
        assert got == expected
    # scan mixes a one-line pattern with a multi-line one in one window.
    names = [n for n, _ in file_re.scan(path, {"b": r"BEGIN \d+\nmid\nEND", "f": r"^filler$"}, re.M, threads=3)]
    assert names.count("b") == 20000 and names.count("f") == text.count("filler")


# -- literal-prefix shortcut --------------------------------------------------


@pytest.mark.parametrize(
    "pattern, text",
    [
        (r"aab", "aaab aab aaaab"),  # overlapping occurrences of the prefix
        (r"ab(?:c|d)", "abx abd ababc"),
        (r"id=(\d+)(x)?", "id= id=1 id=22x id=x id=3"),
        (r"\bkey=(\w+)", "xkey=1 key=2 key= key=3"),
        (r"é+x", "éé ééx éx"),
        (r"ab(\w*)b", "abab abb ab abcb"),
        (r"aa", "aaaaa"),
    ],
)
def test_patterns_with_a_literal_prefix_match_like_re(tmp_path, pattern, text):
    path = tmp_path / "f.txt"
    body = (text + "\n") * 300
    path.write_text(body, encoding="utf-8")
    expected = [(m.span(), m.groups()) for m in re.finditer(pattern, body)]
    for n in (None, 1, 2):
        got = [(m.span(), m.groups()) for m in file_re.finditer(pattern, path, max_span_lines=n)]
        assert got == expected


def test_prefix_that_rarely_leads_to_a_match_still_gives_right_results(tmp_path):
    # Enough failed candidates to make the shortcut give up half way.
    path = tmp_path / "f.txt"
    body = "".join("id=x " * 50 + (f"id={i} " if i % 100 == 0 else "") + "\n" for i in range(3000))
    path.write_text(body)
    expected = re.findall(r"id=(\d+)", body)
    assert file_re.findall(r"id=(\d+)", path, max_span_lines=1) == expected
    assert file_re.findall(r"id=(\d+)", path) == expected
