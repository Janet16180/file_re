"""
Where a match is: ``lineno``, ``line`` and the byte offsets.

The fuzzers in ``differential_test.py`` compare all three with the rules
in ``oracle.py`` for every match they produce. This file spells the rules
out on small examples and checks the byte offsets against the file itself:
seeking to ``byte_start()`` and reading up to ``byte_end()`` has to give
the bytes the match was decoded from.
"""

import bz2
import gzip
import random
import re
import sys

import pytest

import oracle
from file_re import file_re
from file_re._file_re import _set_block_adapt, _set_block_size
from utils import run_script


@pytest.fixture(params=[(1, False), (7, False), (64, False), (256 * 1024, True)], ids=lambda b: f"block{b[0]}")
def block_size(request):
    size, adapt = request.param
    previous = _set_block_size(size), _set_block_adapt(adapt)
    yield size
    _set_block_size(previous[0])
    _set_block_adapt(previous[1])


def located(pattern, path, flags=0, **kwargs):
    return [(m.group(), m.lineno, m.line) for m in file_re.finditer(pattern, path, flags, **kwargs)]


# -- lineno and line ----------------------------------------------------------


def test_lineno_counts_from_one(tmp_path, block_size):
    path = tmp_path / "f.txt"
    path.write_text("alpha\nbeta gamma\n\ndelta")
    assert located(r"[a-z]+", path) == [
        ("alpha", 1, "alpha"),
        ("beta", 2, "beta gamma"),
        ("gamma", 2, "beta gamma"),
        ("delta", 4, "delta"),
    ]
    assert file_re.search("gamma", path).lineno == 2
    assert file_re.match("alpha", path).line == "alpha"


def test_line_of_a_match_over_several_lines(tmp_path, block_size):
    path = tmp_path / "f.txt"
    path.write_text("head\nBEGIN one\n  body\nEND one tail\nfoot\n")
    (found,) = located(r"BEGIN(?:.*\n)*?END \w+", path)
    assert found == ("BEGIN one\n  body\nEND one", 2, "BEGIN one\n  body\nEND one tail")


def test_match_that_ends_with_its_line_terminator(tmp_path, block_size):
    """It ends on the line the terminator belongs to, not on the next."""
    path = tmp_path / "f.txt"
    path.write_text("one\ntwo\nthree\n")
    assert located(r"\w+\n", path) == [("one\n", 1, "one"), ("two\n", 2, "two"), ("three\n", 3, "three")]
    assert located(r"\n", path) == [("\n", 1, "one"), ("\n", 2, "two"), ("\n", 3, "three")]
    assert located(r"one\ntwo\n", path) == [("one\ntwo\n", 1, "one\ntwo")]
    # Without the terminator in the match, the same lines.
    assert located(r"one\ntwo", path) == [("one\ntwo", 1, "one\ntwo")]
    # A match that goes one character into the next line touches it.
    assert located(r"one\nt", path) == [("one\nt", 1, "one\ntwo")]


def test_empty_matches_are_on_the_line_at_their_position(tmp_path, block_size):
    path = tmp_path / "f.txt"
    path.write_text("ab\n\ncd\n")
    assert located(r"^", path, re.MULTILINE) == [("", 1, "ab"), ("", 2, ""), ("", 3, "cd"), ("", 4, "")]
    assert located(r"$", path, re.MULTILINE) == [("", 1, "ab"), ("", 2, ""), ("", 3, "cd"), ("", 4, "")]
    # The end of a file that ends with a line terminator is an empty line.
    assert located(r"$", path) == [("", 4, "")]
    path.write_text("ab\ncd")
    assert located(r"$", path) == [("", 2, "cd")]
    path.write_text("")
    assert located(r"$", path) == [("", 1, "")]


def test_matches_at_the_end_of_a_last_line_without_terminator(tmp_path, block_size):
    path = tmp_path / "f.txt"
    path.write_text("filler line\n" * 60 + "tail b")
    assert located(r"b|$", path)[-2:] == [("b", 61, "tail b"), ("", 61, "tail b")]
    assert located(r"\b", path)[-2:] == [("", 61, "tail b"), ("", 61, "tail b")]
    assert located(r"tail|b|$", path, max_span_lines=3, threads=2)[-3:] == [
        ("tail", 61, "tail b"),
        ("b", 61, "tail b"),
        ("", 61, "tail b"),
    ]


def test_only_newline_ends_a_line(tmp_path, block_size):
    path = tmp_path / "f.txt"
    path.write_bytes(b"one\rstill one\r\ntwo\r\n\rthree")
    assert located(r"one|two|three", path) == [
        ("one", 1, "one\rstill one"),
        ("one", 1, "one\rstill one"),
        ("two", 2, "two"),
        ("three", 3, "\rthree"),
    ]


def test_line_is_available_in_every_mode_and_from_scan(tmp_path, block_size):
    path = tmp_path / "f.log"
    lines = [f"{i} {'ERROR' if i % 7 == 0 else 'info'} entry é {i}" for i in range(300)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    expected = [("ERROR", i + 1, lines[i]) for i in range(0, 300, 7)]
    for n in (None, 1, 3):
        for threads in (1, 3):
            assert located("ERROR", path, max_span_lines=n, threads=threads) == expected
            scanned = [
                (m.group(), m.lineno, m.line)
                for name, m in file_re.scan(path, {"e": "ERROR", "i": "info"}, max_span_lines=n, threads=threads)
                if name == "e"
            ]
            assert scanned == expected
    packed = tmp_path / "f.log.gz"
    packed.write_bytes(gzip.compress(path.read_bytes()))
    assert located("ERROR", packed, max_span_lines=1, threads=2) == expected


def test_many_matches_on_one_line_share_it(tmp_path, block_size):
    path = tmp_path / "f.txt"
    long_line = " ".join(f"w{i}" for i in range(400))
    path.write_text(f"first\n{long_line}\nlast w\n")
    found = [(m.lineno, m.line) for m in file_re.finditer(r"w\d*", path)]
    assert found == [(2, long_line)] * 400 + [(3, "last w")]


_DENSE_SCRIPT = """
    import resource, sys
    from file_re import file_re
    path = sys.argv[1]
    def peak():
        scale = 1 if sys.platform == "darwin" else 1024
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale
    list(file_re.finditer("warm up", path, max_span_lines=1))
    before = peak()
    kept = list(file_re.finditer(r"k\\d", path, max_span_lines=1, threads=int(sys.argv[2])))
    assert all(len(m.line) > 9000 for m in kept[::997])
    print(len(kept), peak() - before)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="needs the resource module")
@pytest.mark.parametrize("threads", [1, 3])
def test_a_line_with_many_matches_is_kept_once(tmp_path, threads):
    path = tmp_path / "dense.txt"
    line = ("k1 " * 200 + "x" * 9400 + "\n").encode()
    lines = 800
    path.write_bytes(line * lines)
    out = run_script(_DENSE_SCRIPT, path, threads).split()
    assert int(out[0]) == 200 * lines
    # One copy of the text and the match objects; a copy of the line per
    # match would be 200 times the file.
    assert int(out[1]) < 12 * len(line) * lines, f"{int(out[1]) >> 20} MB"


# -- byte offsets -------------------------------------------------------------


def test_byte_offsets_count_bytes_not_characters(tmp_path, block_size):
    path = tmp_path / "f.txt"
    raw = "né 日本\r\nok é\r\n".encode("utf-8")
    path.write_bytes(raw)
    got = [(m.group(), m.span(), m.byte_span()) for m in file_re.finditer(r"é|日本|ok|\n", path)]
    assert got == [
        ("é", (1, 2), (1, 3)),
        ("日本", (3, 5), (4, 10)),
        # The line terminator is two bytes in the file.
        ("\n", (5, 6), (10, 12)),
        ("ok", (6, 8), (12, 14)),
        ("é", (9, 10), (15, 17)),
        ("\n", (10, 11), (17, 19)),
    ]
    m = file_re.search("ok", path)
    assert (m.byte_start(), m.byte_end()) == m.byte_span() == (12, 14)
    with pytest.raises(TypeError):
        m.byte_start(0)


def _samples(rng, encoding, errors):
    """Bytes that decode with ``encoding`` and ``errors``, with everything
    in them that makes byte and character offsets differ."""
    ascii_pieces = [b"a", b"b", b" ", b"word", b"\n", b"\r\n", b"\r", b"7"]
    if encoding == "utf-8":
        pieces = ascii_pieces + ["é".encode(), "日".encode(), "\U0001f600".encode(), "ß".encode()]
        bad = [b"\xff", b"\xc3", b"\xe6\x97", b"\xf0\x9f\x98", b"\x80", b"\xed\xa0\x80"]
    else:
        high = {
            "ascii": [],
            "latin-1": [b"\xe9", b"\x80", b"\x9d", b"\xff", b"\xa0"],
            "cp1252": [b"\xe9", b"\x80", b"\x9c", b"\xff", b"\xa0"],
        }[encoding]
        pieces = ascii_pieces + high
        bad = {"ascii": [b"\xe9", b"\x80", b"\xff"], "latin-1": [], "cp1252": [b"\x81", b"\x8d", b"\x8f", b"\x90", b"\x9d"]}[encoding]
    out = bytearray()
    for _ in range(rng.randint(0, 70)):
        if errors == "replace" and bad and rng.random() < 0.2:
            out += rng.choice(bad)
        else:
            out += rng.choice(pieces)
    return bytes(out)


_SEEK_PATTERNS = [
    (r"\w+", 0),
    (r"[^a\n]+", 0),
    (r"\n", 0),
    (r"a\n?", 0),
    (r"�+.?", 0),
    (r"\b", 0),
    (r"$", re.MULTILINE),
    (r"(?:.*\n){1,2}", 0),
    (r".+", re.DOTALL),
]


@pytest.mark.parametrize("encoding", ["utf-8", "ascii", "latin-1", "cp1252"])
@pytest.mark.parametrize("errors", ["strict", "replace"])
@pytest.mark.parametrize("suffix", ["", ".gz", ".bz2"])
def test_seeking_to_the_byte_offsets_finds_the_match(tmp_path, block_size, encoding, errors, suffix):
    rng = random.Random(f"{encoding}{errors}{suffix}")
    pack = {"": bytes, ".gz": gzip.compress, ".bz2": bz2.compress}[suffix]
    path = tmp_path / f"input.txt{suffix}"
    stored = tmp_path / "stored.bin"
    for _ in range(12 if suffix else 30):
        raw = _samples(rng, encoding, errors)
        path.write_bytes(pack(raw))
        # What the offsets refer to: the bytes after decompression.
        stored.write_bytes(raw)
        for pattern, flags in _SEEK_PATTERNS:
            for n in (None, 1, 3):
                for threads in (1, 2):
                    matches = list(
                        file_re.finditer(
                            pattern, path, flags, max_span_lines=n, threads=threads, errors=errors, encoding=encoding
                        )
                    )
                    with open(stored, "rb") as f:
                        for m in matches:
                            f.seek(m.byte_start())
                            data = f.read(m.byte_end() - m.byte_start())
                            assert data.decode(encoding, errors).replace("\r\n", "\n") == m.group(), (
                                pattern, n, threads, raw, m.span(), m.byte_span(),
                            )
                    # Consecutive matches are in order in the file too.
                    spans = [m.byte_span() for m in matches]
                    assert spans == sorted(spans)
                    assert all(0 <= start <= end <= len(raw) for start, end in spans)


def test_byte_offsets_in_a_large_file(tmp_path):
    """Many chunks at the real block size, several rounds of threads."""
    rng = random.Random(21)
    words = ["alpha", "bêta", "γάμμα", "delta", "日本語", "x"]
    lines = [f"{i} {' '.join(rng.choices(words, k=rng.randint(1, 30)))} id={i}" for i in range(60000)]
    raw = "\r\n".join(lines).encode("utf-8")
    assert len(raw) > 3_000_000
    path = tmp_path / "big.log"
    path.write_bytes(raw)
    text = oracle.normalize(raw)
    compiled = re.compile(r"id=(\d+7)\b|日本語 x")
    expected = [oracle.snapshot(m) for m in oracle.finditer(compiled, text, 1)]
    assert len(expected) > 5000
    for threads, max_memory in [(1, None), (4, None), (3, 200_000)]:
        got = [
            oracle.snapshot(m)
            for m in file_re.finditer(compiled.pattern, path, max_span_lines=1, threads=threads, max_memory=max_memory)
        ]
        assert got == expected
    m = file_re.search(r"id=59999", path)
    assert raw[m.byte_start() : m.byte_end()] == b"id=59999"
    assert m.lineno == 60000 and m.line == lines[-1]
