"""
Differential tests: ``file_re`` in every mode and at several read-block
sizes must agree with the reference implementation in ``oracle.py``.

Small block sizes force the scanner to refill in the middle of lines,
matches and multi-byte characters, which is where a chunked reader can go
wrong.
"""

import random
import re

import pytest

import oracle
from file_re import file_re
from file_re._file_re import _set_block_adapt, _set_block_size

MODES = [None, 1, 2, 3, 5]
# (block size, adapt). Without ``adapt`` chunks are cut exactly where the
# block size says, which with the small sizes puts a boundary on nearly
# every line. With it, as in production, chunks grow with the window, so
# the small size there tests the growing.
BLOCK_SIZES = [(1, False), (3, False), (7, False), (64, False), (5, True), (256 * 1024, True)]
# (threads, max_memory) combinations every case is repeated with.
PARALLEL = [(2, None), (3, 16)]

TEXTS = {
    "empty": b"",
    "one_line_no_newline": b"alpha beta gamma",
    "only_newlines": b"\n\n\n",
    "log": (
        b"INFO start\nERROR: disk failed code=12\nINFO ok\n"
        b"BEGIN TXN id=1\n  step one\n  step two\nEND TXN\n"
        b"ERROR: net failed code=7\nBEGIN TXN id=2\nEND TXN\nINFO done\n"
    ),
    "no_trailing_newline": b"foo 1\nbar\nfoo 2\nfoo 3",
    "blank_lines": b"a\n\nb\n\n\nc\n",
    "utf8": "café naïve\n日本語 text\n\U0001f600 end café\n".encode(),
    "crlf": b"first foo\r\nsecond bar\r\nthird foo\r\n\r\nlast",
    "lone_cr": b"a\rb\nc\r\n",
    "long_line": b"x" * 500 + b" needle " + b"y" * 500 + b"\nshort needle\n",
    "repeated": b"ab\n" * 200,
}

PATTERNS = [
    (r"ERROR: (\w+) failed code=(\d+)", 0),
    (r"BEGIN TXN id=(\d+)\n(?:.*\n){0,3}END TXN", 0),
    (r"BEGIN(?:\n.*){0,3}", 0),
    (r"BEGIN.*END TXN", re.DOTALL),
    (r"(?P<key>\w+)=(?P<value>\d+)", 0),
    (r"foo|bar", 0),
    (r"^foo \d", 0),
    (r"^foo \d", re.MULTILINE),
    (r"\Afoo", 0),
    (r"\d$", re.MULTILINE),
    (r"^$", re.MULTILINE),
    (r"^", re.MULTILINE),
    (r"$", re.MULTILINE),
    (r"z*", 0),
    (r"a*", 0),
    (r"\b", 0),
    (r"\s+", 0),
    (r"[^x]+", 0),
    (r"\n", 0),
    (r"\n\n", 0),
    (r".+", 0),
    (r".+", re.DOTALL),
    (r"(a)|(b)", 0),
    (r"(?:ab\n)+", 0),
    (r"(?:ab\n){3}", 0),
    (r"café", 0),
    (r"\w+", 0),
    (r"[éï]", 0),
    (r"needle", 0),
    (r"x+ needle y+", 0),
    (r"FOO|Error", re.IGNORECASE),
    (r"(\w+)\s*\n\s*(\w+)", 0),
    (r"foo$", re.MULTILINE),
    (r"\r", 0),
    # End anchors without re.MULTILINE: the end of the file, never the end
    # of a window or the position before a final newline.
    (r"$", 0),
    (r"\d$", 0),
    (r"^.*$", 0),
    (r"\w+\n?$", 0),
    (r"foo \d$|bar$|TXN$", 0),
    (r"(?m:^foo)|\w$", 0),
    (r"(?s).$", 0),
]


_snapshot = oracle.snapshot


def check(path, text, pattern, flags, n):
    """Compare every entry point against the oracle for one configuration."""
    compiled = re.compile(pattern, flags)
    expected = [_snapshot(m) for m in oracle.finditer(compiled, text, n)]

    got = [_snapshot(m) for m in file_re.finditer(pattern, path, flags, max_span_lines=n)]
    assert got == expected

    assert _snapshot(
        file_re.search(pattern, path, flags, max_span_lines=n)
    ) == (expected[0] if expected else None)

    assert _snapshot(
        file_re.match(pattern, path, flags, max_span_lines=n)
    ) == _snapshot(oracle.match(compiled, text, n))

    expected_all = oracle.findall(compiled, text, n)
    assert file_re.findall(pattern, path, flags, max_span_lines=n) == expected_all

    # Threads and the memory limit change how the file is cut up and who
    # searches each piece, never the result.
    for threads, max_memory in PARALLEL:
        got = [
            _snapshot(m)
            for m in file_re.finditer(
                pattern,
                path,
                flags,
                max_span_lines=n,
                threads=threads,
                max_memory=max_memory,
            )
        ]
        assert got == expected, f"threads={threads} max_memory={max_memory}"
    assert (
        file_re.findall(pattern, path, flags, max_span_lines=n, threads=2)
        == expected_all
    )


def check_scan(path, text, patterns, n, threads=1, max_memory=None):
    """Compare ``scan`` against the oracle; ``patterns`` is [(pattern, flags)]."""
    named = {
        f"p{i}": file_re.compile(pattern, flags)
        for i, (pattern, flags) in enumerate(patterns)
    }
    reference = {
        f"p{i}": re.compile(pattern, flags)
        for i, (pattern, flags) in enumerate(patterns)
    }
    expected = [(name, _snapshot(m)) for name, m in oracle.scan(reference, text, n)]
    got = [
        (name, _snapshot(m))
        for name, m in file_re.scan(
            path, named, max_span_lines=n, threads=threads, max_memory=max_memory
        )
    ]
    assert got == expected, f"threads={threads} max_memory={max_memory}"


@pytest.fixture(params=BLOCK_SIZES, ids=lambda b: f"block{b[0]}{'-adapt' if b[1] else ''}")
def block_size(request):
    size, adapt = request.param
    previous = _set_block_size(size), _set_block_adapt(adapt)
    yield request.param
    _set_block_size(previous[0])
    _set_block_adapt(previous[1])


@pytest.mark.parametrize("text_name", sorted(TEXTS))
def test_corpus_matches_oracle(tmp_path, block_size, text_name):
    raw = TEXTS[text_name]
    path = tmp_path / "input.txt"
    path.write_bytes(raw)
    text = oracle.normalize(raw)
    for pattern, flags in PATTERNS:
        for n in MODES:
            try:
                check(path, text, pattern, flags, n)
            except AssertionError as exc:
                raise AssertionError(
                    f"pattern={pattern!r} flags={flags} max_span_lines={n} "
                    f"block={block_size} text={text_name}\n{exc}"
                ) from None


# ---------------------------------------------------------------------------
# Seeded random patterns and texts.
# ---------------------------------------------------------------------------

# The non-ASCII characters are a letter, a digit and a space, so that
# ``\w``, ``\d``, ``\s`` and ``\b`` mean something else with ``re.ASCII``.
_ATOMS = [
    "a", "b", "c", "é", " ", ".", r"\n", r"\s", r"\w", r"\d", "[ab]", "[^a]", "1",
    "ß", "٣", r"\W", r"\D", r"\S", r"[\w ]", r"[^\d\n]",
]
_ASSERTIONS = [r"\b", "^", r"\A", "$", "$"]
_QUANTIFIERS = ["", "", "", "*", "+", "?", "*?", "+?", "{1,2}", "{2}"]


def _random_piece(rng, depth):
    roll = rng.random()
    if depth < 2 and roll < 0.15:
        inner = _random_sequence(rng, depth + 1)
        return f"({inner}){rng.choice(['', '', '+', '?'])}"
    if depth < 2 and roll < 0.30:
        left = _random_sequence(rng, depth + 1)
        right = _random_sequence(rng, depth + 1)
        return f"(?:{left}|{right}){rng.choice(['', '', '+', '?', '*'])}"
    if roll < 0.38:
        return rng.choice(_ASSERTIONS)
    return rng.choice(_ATOMS) + rng.choice(_QUANTIFIERS)


def _random_sequence(rng, depth=0):
    # At least one consuming atom, so groups are never empty-only: Python
    # and Rust disagree on what a repeated empty group captures.
    pieces = [rng.choice(["a", "b", "c", r"\w", r"\d"])]
    pieces += [_random_piece(rng, depth) for _ in range(rng.randint(0, 3))]
    rng.shuffle(pieces)
    return "".join(pieces)


def _random_text(rng):
    alphabet = "aabbc 1é\n\nß٣\u00a0"
    body = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 80)))
    if rng.random() < 0.2:
        body = body.replace("\n", "\r\n")
    return body.encode("utf-8")


def _random_cases(seed, count):
    rng = random.Random(seed)
    cases = []
    while len(cases) < count:
        pattern = _random_sequence(rng)
        flags = rng.choice(
            [0, 0, re.MULTILINE, re.DOTALL, re.IGNORECASE]
            + [re.ASCII, re.ASCII, re.ASCII | re.IGNORECASE, re.ASCII | re.MULTILINE]
        )
        try:
            re.compile(pattern, flags)
            file_re.compile(pattern, flags)
        except (re.error, ValueError):
            continue
        cases.append((pattern, flags, _random_text(rng)))
    return cases


@pytest.mark.parametrize("seed", range(20))
def test_random_patterns_match_oracle(tmp_path, block_size, seed):
    path = tmp_path / "input.txt"
    for pattern, flags, raw in _random_cases(seed, 150):
        path.write_bytes(raw)
        text = oracle.normalize(raw)
        n = random.Random(hash((seed, pattern, len(raw)))).choice(MODES)
        try:
            check(path, text, pattern, flags, n)
        except AssertionError as exc:
            raise AssertionError(
                f"pattern={pattern!r} flags={flags} max_span_lines={n} "
                f"block={block_size} raw={raw!r}\n{exc}"
            ) from None


# ---------------------------------------------------------------------------
# Patterns that begin with a literal: these take the engine's shortcut
# (substring search for candidates, then one anchored pass), which the
# generic generator above only reaches by chance.
# ---------------------------------------------------------------------------

_PREFIXES = ["ab", "a", "aa", "aba", "é", "b ", "1a", "a\\n", "ab\\b", "\\ba", "^a", "(a)b", "a(?:b)"]


def _prefixed_cases(seed, count):
    rng = random.Random(seed)
    cases = []
    while len(cases) < count:
        pattern = rng.choice(_PREFIXES) + "".join(
            _random_piece(rng, 1) for _ in range(rng.randint(0, 3))
        )
        flags = rng.choice([0, 0, 0, re.MULTILINE, re.DOTALL, re.ASCII, re.ASCII | re.MULTILINE])
        try:
            re.compile(pattern, flags)
            file_re.compile(pattern, flags)
        except (re.error, ValueError):
            continue
        # Texts dense in the prefixes, so candidates overlap and often fail.
        alphabet = "aaabb 1é\nß"
        body = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 120)))
        cases.append((pattern, flags, body.encode("utf-8")))
    return cases


@pytest.mark.parametrize("seed", range(12))
def test_literal_prefix_patterns_match_oracle(tmp_path, block_size, seed):
    path = tmp_path / "input.txt"
    for pattern, flags, raw in _prefixed_cases(seed, 150):
        path.write_bytes(raw)
        text = oracle.normalize(raw)
        n = random.Random(hash((seed, pattern, len(raw)))).choice(MODES)
        try:
            check(path, text, pattern, flags, n)
        except AssertionError as exc:
            raise AssertionError(
                f"pattern={pattern!r} flags={flags} max_span_lines={n} "
                f"block={block_size} raw={raw!r}\n{exc}"
            ) from None


# ---------------------------------------------------------------------------
# Patterns that must contain a literal without starting with it, such as
# ``^.*ERROR.*$``. The scanner looks for the literal first and only runs the
# pattern on the lines around each occurrence, so the window arithmetic of
# that jump is what these cases are after.
# ---------------------------------------------------------------------------

_HEADS = [r"\w*", r"[^\n]*", r"^[^\n]*", r".*", r"\s*", r"[ab]+", r"(?:\w+ )?", r"(\w)?", r"\b\w?", r"[^b]*?"]
_CORES = ["ab", "ba", "aab", "é1", "b a", "a\\nb", "\\nab", "ab\\n", "(?:ab|ba)", "(?:aa|b1|é )", "(ab)+", "ab|b\\na"]
_TAILS = ["", r"\w*", r"[^\n]*$", r".*", r"\s*\w", r"(?:\n.*){0,2}", r"[^\n]*(?:\n|$)", r"\b", r"(\d)?"]


def _inner_literal_cases(seed, count):
    rng = random.Random(seed)
    cases = []
    while len(cases) < count:
        pattern = rng.choice(_HEADS) + rng.choice(_CORES) + rng.choice(_TAILS)
        flags = rng.choice(
            [0, re.MULTILINE, re.MULTILINE, re.DOTALL, re.IGNORECASE]
            + [re.ASCII, re.ASCII | re.MULTILINE, re.ASCII | re.IGNORECASE]
        )
        try:
            re.compile(pattern, flags)
            file_re.compile(pattern, flags)
        except (re.error, ValueError):
            continue
        # Mostly filler, so that occurrences are far enough apart to jump
        # between, with the occasional dense stretch.
        lines = []
        for _ in range(rng.randint(0, 25)):
            if rng.random() < 0.6:
                lines.append("".join(rng.choice("cx 1éß٣") for _ in range(rng.randint(0, 12))))
            else:
                lines.append("".join(rng.choice("aabb 1é") for _ in range(rng.randint(0, 12))))
        body = "\n".join(lines) + rng.choice(["", "\n"])
        if rng.random() < 0.2:
            body = body.replace("\n", "\r\n")
        cases.append((pattern, flags, body.encode("utf-8")))
    return cases


@pytest.mark.parametrize("seed", range(12))
def test_inner_literal_patterns_match_oracle(tmp_path, block_size, seed):
    path = tmp_path / "input.txt"
    for pattern, flags, raw in _inner_literal_cases(seed, 120):
        path.write_bytes(raw)
        text = oracle.normalize(raw)
        for n in (1, 2, random.Random(hash((seed, pattern, len(raw)))).choice(MODES)):
            try:
                check(path, text, pattern, flags, n)
            except AssertionError as exc:
                raise AssertionError(
                    f"pattern={pattern!r} flags={flags} max_span_lines={n} "
                    f"block={block_size} raw={raw!r}\n{exc}"
                ) from None


# ---------------------------------------------------------------------------
# scan(): several patterns in one pass.
# ---------------------------------------------------------------------------

SCAN_SETS = [
    [PATTERNS[0], PATTERNS[1], PATTERNS[4]],
    [(r"foo|bar", 0), (r"\w+", 0), (r"^", re.MULTILINE), (r"a*", 0)],
    [(r".+", re.DOTALL), (r"\n", 0), (r"\b", 0)],
    [(r"(?:ab\n)+", 0), (r"(a)|(b)", 0), (r"[^x]+", 0), (r"café", 0), (r"$", re.MULTILINE)],
    [(r"needle", 0)],
]


@pytest.mark.parametrize("text_name", sorted(TEXTS))
def test_scan_matches_oracle(tmp_path, block_size, text_name):
    raw = TEXTS[text_name]
    path = tmp_path / "input.txt"
    path.write_bytes(raw)
    text = oracle.normalize(raw)
    for patterns in SCAN_SETS:
        for n in MODES:
            for threads, max_memory in [(1, None), (2, None), (4, 24)]:
                try:
                    check_scan(path, text, patterns, n, threads, max_memory)
                except AssertionError as exc:
                    raise AssertionError(
                        f"patterns={patterns!r} max_span_lines={n} "
                        f"block={block_size} text={text_name}\n{exc}"
                    ) from None


@pytest.mark.parametrize("seed", range(10))
def test_random_scan_matches_oracle(tmp_path, block_size, seed):
    path = tmp_path / "input.txt"
    cases = _random_cases(1000 + seed, 120)
    rng = random.Random(seed)
    for start in range(0, len(cases), 3):
        group = cases[start : start + 3]
        raw = group[0][2]
        path.write_bytes(raw)
        text = oracle.normalize(raw)
        patterns = [(pattern, flags) for pattern, flags, _ in group]
        n = rng.choice(MODES)
        threads = rng.choice([1, 2, 3])
        try:
            check_scan(path, text, patterns, n, threads)
        except AssertionError as exc:
            raise AssertionError(
                f"patterns={patterns!r} max_span_lines={n} "
                f"block={block_size} raw={raw!r}\n{exc}"
            ) from None


# ---------------------------------------------------------------------------
# errors="replace": invalid UTF-8 decodes like bytes.decode(..., "replace").
# ---------------------------------------------------------------------------

_BAD_BYTES = [b"\xff", b"\xc3", b"\xe6\x97", b"\xf0\x9f\x98", b"\x80", b"\xed\xa0\x80", b"\xc0\xaf"]
_LOSSY_PATTERNS = [(r"\w+", 0), (r"\ufffd+", 0), (r"[^a\n]+", 0), (r"a.b", 0), (r"\b", 0), (r"$", re.MULTILINE)]


def _random_bytes(rng):
    pieces = ["a", "b", "é", " ", "\n", "\r\n", "日"]
    out = bytearray()
    for _ in range(rng.randint(0, 60)):
        if rng.random() < 0.2:
            out += rng.choice(_BAD_BYTES)
        else:
            out += rng.choice(pieces).encode()
    return bytes(out)


@pytest.mark.parametrize("seed", range(8))
def test_replace_errors_match_oracle(tmp_path, block_size, seed):
    rng = random.Random(seed)
    path = tmp_path / "input.txt"
    for _ in range(40):
        raw = _random_bytes(rng)
        path.write_bytes(raw)
        text = oracle.normalize(raw, "replace")
        for pattern, flags in _LOSSY_PATTERNS:
            compiled = re.compile(pattern, flags)
            for n in (None, 1, 3):
                for threads in (1, 2):
                    expected = [_snapshot(m) for m in oracle.finditer(compiled, text, n)]
                    got = [
                        _snapshot(m)
                        for m in file_re.finditer(
                            pattern,
                            path,
                            flags,
                            max_span_lines=n,
                            threads=threads,
                            errors="replace",
                        )
                    ]
                    assert got == expected, (
                        f"pattern={pattern!r} max_span_lines={n} threads={threads} "
                        f"block={block_size} raw={raw!r}"
                    )


# ---------------------------------------------------------------------------
# Compressed input: a stream cannot be read by ranges, so several threads
# go through the reader-thread pipeline instead.
# ---------------------------------------------------------------------------

_STREAM_PATTERNS = [PATTERNS[i] for i in (1, 2, 3, 5, 9, 13, 16, 19, 21, 23, 26, 31)]


@pytest.mark.parametrize("text_name", sorted(TEXTS))
def test_compressed_stream_matches_oracle(tmp_path, block_size, text_name):
    import gzip

    raw = TEXTS[text_name]
    path = tmp_path / "input.txt.gz"
    path.write_bytes(gzip.compress(raw[: len(raw) // 2]) + gzip.compress(raw[len(raw) // 2 :]))
    text = oracle.normalize(raw)
    for n in MODES:
        for pattern, flags in _STREAM_PATTERNS:
            compiled = re.compile(pattern, flags)
            expected = [_snapshot(m) for m in oracle.finditer(compiled, text, n)]
            for threads in (1, 3):
                got = [
                    _snapshot(m)
                    for m in file_re.finditer(
                        pattern, path, flags, max_span_lines=n, threads=threads
                    )
                ]
                assert got == expected, (
                    f"pattern={pattern!r} flags={flags} max_span_lines={n} "
                    f"threads={threads} block={block_size} text={text_name}"
                )
        check_scan(path, text, SCAN_SETS[1], n, threads=2)
        check_scan(path, text, SCAN_SETS[3], n, threads=3, max_memory=64)


# ---------------------------------------------------------------------------
# scan() where every pattern has a literal it must contain. The engine then
# looks for all those literals at once and skips, for every pattern, the
# chunks that have none of them.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(10))
def test_scan_with_literal_patterns_matches_oracle(tmp_path, block_size, seed):
    path = tmp_path / "input.txt"
    rng = random.Random(seed)
    inner = _inner_literal_cases(500 + seed, 90)
    prefixed = _prefixed_cases(500 + seed, 30)
    for start in range(0, len(inner), 3):
        group = inner[start : start + 3] + [prefixed[start // 3]]
        # A longer text than one case has, so that some chunks have no
        # literal in them at all.
        raw = b"\ncx 1\n\n".join(case[2] for case in group)
        path.write_bytes(raw)
        text = oracle.normalize(raw)
        patterns = [(pattern, flags) for pattern, flags, _ in group]
        n = rng.choice([1, 1, 2, 3, None])
        threads = rng.choice([1, 1, 2, 3])
        try:
            check_scan(path, text, patterns, n, threads)
        except AssertionError as exc:
            raise AssertionError(
                f"patterns={patterns!r} max_span_lines={n} "
                f"block={block_size} raw={raw!r}\n{exc}"
            ) from None



# ---------------------------------------------------------------------------
# Wide windows over texts of many short lines. The scanner keeps track of
# where the window of its position ends instead of counting line ends for
# every search, and the readers grow their chunks with the window; neither
# may change a result.
# ---------------------------------------------------------------------------

_WIDE_MODES = [4, 6, 9, 17, 40, 100]
_WIDE_PATTERNS = [
    (r"ab(?:\n.*){0,6}", 0),
    (r"ab(?:\n.*)*?\nba", 0),
    (r"ab.*?ba", re.DOTALL),
    (r"ab.*ba", re.DOTALL),
    (r"^.*ab(?:\n.*){0,9}?\n.*ba.*$", re.MULTILINE),
    (r"[^\n]*é1[^é]*é", 0),
    (r"(?:.*\n)+?.*ab", 0),
    # The literal the scanner looks for comes lines after the start of the
    # match, and the match runs on past it.
    (r"(?:.*\n)+.*ab", 0),
    (r"c.*ab.*ba", re.DOTALL),
    (r"^\w*$\n(?s:.*)ab", re.MULTILINE),
    (r"1\s[^b]*ba(?:.*\n)*", 0),
    (r"(?:.*\n){3,8}", 0),
    (r"(\w+)\n(?:.*\n){2,5}?b+$", re.MULTILINE),
    (r"\bb+\s+(?:\w*\s+){0,12}?a+\b", 0),
    (r"1[^1]*1", 0),
    (r"x\n*", 0),
    (r"(?:ab|ba)(?s:.*?)(?:é|1)$", re.MULTILINE),
    (r"\n(?:[^a\n]*\n)+", 0),
    (r"^(?s:.*)$", 0),
    (r"aab(?s:.*)", 0),
]


def _wide_text(rng):
    lines = []
    for _ in range(rng.randint(0, 70)):
        roll = rng.random()
        if roll < 0.15:
            lines.append("")
        elif roll < 0.65:
            lines.append("".join(rng.choice("cx 1é") for _ in range(rng.randint(1, 6))))
        else:
            lines.append("".join(rng.choice("aabb 1é") for _ in range(rng.randint(1, 8))))
    body = "\n".join(lines) + rng.choice(["", "\n"])
    if rng.random() < 0.15:
        body = body.replace("\n", "\r\n")
    return body.encode("utf-8")


@pytest.mark.parametrize("seed", range(10))
def test_wide_windows_match_oracle(tmp_path, block_size, seed):
    rng = random.Random(7000 + seed)
    path = tmp_path / "input.txt"
    for _ in range(12):
        raw = _wide_text(rng)
        path.write_bytes(raw)
        text = oracle.normalize(raw)
        for pattern, flags in rng.sample(_WIDE_PATTERNS, 5):
            for n in rng.sample(_WIDE_MODES, 2):
                try:
                    check(path, text, pattern, flags, n)
                except AssertionError as exc:
                    raise AssertionError(
                        f"pattern={pattern!r} flags={flags} max_span_lines={n} "
                        f"block={block_size} raw={raw!r}\n{exc}"
                    ) from None


@pytest.mark.parametrize("seed", range(4))
def test_wide_window_scan_matches_oracle(tmp_path, block_size, seed):
    rng = random.Random(7100 + seed)
    path = tmp_path / "input.txt"
    packed = tmp_path / "input.txt.gz"
    for _ in range(10):
        raw = _wide_text(rng)
        path.write_bytes(raw)
        text = oracle.normalize(raw)
        patterns = rng.sample(_WIDE_PATTERNS, 3)
        n = rng.choice(_WIDE_MODES)
        threads = rng.choice([1, 2, 3])
        try:
            check_scan(path, text, patterns, n, threads)
            import gzip

            packed.write_bytes(gzip.compress(raw))
            check_scan(packed, text, patterns, n, threads)
        except AssertionError as exc:
            raise AssertionError(
                f"patterns={patterns!r} max_span_lines={n} threads={threads} "
                f"block={block_size} raw={raw!r}\n{exc}"
            ) from None


# ---------------------------------------------------------------------------
# Alternations of short and long literals. A set of more than twenty is
# looked for as two sets, the short strings and the long ones; a smaller
# one as a whole.
# ---------------------------------------------------------------------------

_SHORT_LITERALS = ["ab", "ba", "b1", "a ", "1a", "éa", "bb", "cx"]
_LONG_LITERALS = [
    "aab1", "abab", "b a é", "1é1é", "bbaa", "caba", "a\\nab", "é1 b", "xx1cc", "baab",
    "ab a", "b1b1", "1 1a", "éééa", "a b1", "cccx", "bab ", " aab", "1abb", "x1x1", "aaab", "bb 1",
]


def _mixed_literal_cases(seed, count):
    rng = random.Random(seed)
    cases = []
    while len(cases) < count:
        # Half of the sets are large enough to be split.
        many = rng.random() < 0.5
        literals = rng.sample(_SHORT_LITERALS, rng.randint(1, 3)) + rng.sample(
            _LONG_LITERALS, rng.randint(19, 22) if many else rng.randint(1, 5)
        )
        rng.shuffle(literals)
        pattern = rng.choice(_HEADS) + "(?:" + "|".join(literals) + ")" + rng.choice(_TAILS)
        flags = rng.choice([0, re.MULTILINE, re.MULTILINE, re.DOTALL])
        try:
            re.compile(pattern, flags)
            file_re.compile(pattern, flags)
        except (re.error, ValueError):
            continue
        lines = []
        for _ in range(rng.randint(0, 25)):
            if rng.random() < 0.5:
                lines.append("".join(rng.choice("cx 1é") for _ in range(rng.randint(0, 14))))
            else:
                lines.append("".join(rng.choice("aabb 1é") for _ in range(rng.randint(0, 14))))
        body = "\n".join(lines) + rng.choice(["", "\n"])
        cases.append((pattern, flags, body.encode("utf-8")))
    return cases


@pytest.mark.parametrize("seed", range(8))
def test_mixed_length_literal_sets_match_oracle(tmp_path, block_size, seed):
    path = tmp_path / "input.txt"
    rng = random.Random(seed)
    cases = _mixed_literal_cases(9000 + seed, 90)
    for start in range(0, len(cases), 3):
        group = cases[start : start + 3]
        for pattern, flags, raw in group[:1]:
            path.write_bytes(raw)
            text = oracle.normalize(raw)
            n = rng.choice([1, 1, 2, 4, None])
            try:
                check(path, text, pattern, flags, n)
            except AssertionError as exc:
                raise AssertionError(
                    f"pattern={pattern!r} flags={flags} max_span_lines={n} "
                    f"block={block_size} raw={raw!r}\n{exc}"
                ) from None
        # Together in one scan, where the literals of all the patterns are
        # looked for at once to skip chunks.
        raw = b"\ncx 1\n\n".join(case[2] for case in group)
        path.write_bytes(raw)
        text = oracle.normalize(raw)
        patterns = [(pattern, flags) for pattern, flags, _ in group]
        n = rng.choice([1, 2, 3, None])
        threads = rng.choice([1, 2, 3])
        try:
            check_scan(path, text, patterns, n, threads)
        except AssertionError as exc:
            raise AssertionError(
                f"patterns={patterns!r} max_span_lines={n} threads={threads} "
                f"block={block_size} raw={raw!r}\n{exc}"
            ) from None


# ---------------------------------------------------------------------------
# Lines much longer than the block, between short ones: byte ranges with no
# line start in them, chunks that are one line, and matches that carry on
# across several of the next chunks.
# ---------------------------------------------------------------------------


def _long_line_text(rng):
    lines = []
    for _ in range(rng.randint(1, 12)):
        if rng.random() < 0.4:
            length = rng.randint(60, 400)
        else:
            length = rng.randint(0, 6)
        lines.append("".join(rng.choice("aabbc 1é") for _ in range(length)))
    body = "\n".join(lines) + rng.choice(["", "\n"])
    if rng.random() < 0.2:
        body = body.replace("\n", "\r\n")
    return body.encode("utf-8")


@pytest.mark.parametrize("seed", range(6))
def test_long_lines_match_oracle(tmp_path, block_size, seed):
    rng = random.Random(8000 + seed)
    path = tmp_path / "input.txt"
    cases = _random_cases(8000 + seed, 20) + _inner_literal_cases(8000 + seed, 20)
    for pattern, flags, _ in cases:
        raw = _long_line_text(rng)
        path.write_bytes(raw)
        text = oracle.normalize(raw)
        n = rng.choice(MODES + [9])
        try:
            check(path, text, pattern, flags, n)
        except AssertionError as exc:
            raise AssertionError(
                f"pattern={pattern!r} flags={flags} max_span_lines={n} "
                f"block={block_size} raw={raw!r}\n{exc}"
            ) from None


# ---------------------------------------------------------------------------
# encoding=: the bytes are decoded as ``bytes.decode(encoding, errors)``
# decodes them, and byte offsets refer to the bytes as they are stored.
# ---------------------------------------------------------------------------

_ENCODED_PATTERNS = [
    (r"\w+", 0),
    (r"\w+", re.ASCII),
    (r"[^a\n]+", 0),
    (r"\ufffd+", 0),
    (r"a.b", 0),
    (r"\b", 0),
    (r"$", re.MULTILINE),
    (r"\s+", 0),
    (r"é|€|\u00a0|ÿ", 0),
    (r"(a)|(.)\n", 0),
]


def _encoded_bytes(rng, encoding):
    """Random bytes: mostly text, with every kind of byte the encoding has
    an opinion about, defined or not."""
    pieces = [b"a", b"b", b" ", b"\n", b"\r\n", b"1", b"ab"]
    if encoding == "utf-8":
        special = ["é".encode(), "日".encode(), "€".encode()] + _BAD_BYTES
    else:
        special = [bytes([b]) for b in (0x80, 0x81, 0x8D, 0x8F, 0x90, 0x9D, 0x9F, 0xA0, 0xE9, 0xFF)]
    out = bytearray()
    for _ in range(rng.randint(0, 60)):
        out += rng.choice(special) if rng.random() < 0.15 else rng.choice(pieces)
    return bytes(out)


@pytest.mark.parametrize("encoding", ["utf-8", "ascii", "latin-1", "cp1252", "ISO-8859-1", "windows-1252"])
@pytest.mark.parametrize("seed", range(3))
def test_encodings_match_oracle(tmp_path, block_size, encoding, seed):
    import gzip

    rng = random.Random(f"{encoding}{seed}")
    plain = tmp_path / "input.txt"
    packed = tmp_path / "input.txt.gz"
    for _ in range(25):
        raw = _encoded_bytes(rng, encoding)
        plain.write_bytes(raw)
        packed.write_bytes(gzip.compress(raw))
        for errors in ("strict", "replace"):
            try:
                text = oracle.normalize(raw, errors, encoding)
            except UnicodeDecodeError:
                text = None
            for pattern, flags in rng.sample(_ENCODED_PATTERNS, 4):
                compiled = re.compile(pattern, flags)
                n = rng.choice([None, 1, 3])
                for path, threads in [(plain, 1), (plain, 2), (packed, 1), (packed, 3)]:
                    options = dict(max_span_lines=n, threads=threads, errors=errors, encoding=encoding)
                    where = f"pattern={pattern!r} {options} block={block_size} raw={raw!r}"
                    if text is None:
                        # What cannot be decoded is an error, whichever
                        # chunk it is in.
                        with pytest.raises(OSError):
                            list(file_re.finditer(pattern, path, flags, **options))
                        continue
                    expected = [_snapshot(m) for m in oracle.finditer(compiled, text, n)]
                    got = [_snapshot(m) for m in file_re.finditer(pattern, path, flags, **options)]
                    assert got == expected, where
                    assert file_re.findall(pattern, path, flags, **options) == oracle.findall(compiled, text, n), where
                    named = {"p": file_re.compile(pattern, flags)}
                    scanned = [_snapshot(m) for _, m in file_re.scan(path, named, **options)]
                    assert scanned == expected, where
            if text is not None:
                single = dict(max_span_lines=2, errors=errors, encoding=encoding)
                compiled = re.compile(r"\w+\s")
                assert _snapshot(file_re.search(r"\w+\s", plain, **single)) == _snapshot(
                    oracle.search(compiled, text, 2)
                )
                assert _snapshot(file_re.match(r"\w+\s", plain, **single)) == _snapshot(
                    oracle.match(compiled, text, 2)
                )
                assert _snapshot(file_re.compile(r"\w+\s").search(plain, 2, errors=errors, encoding=encoding)) == (
                    _snapshot(oracle.search(compiled, text, 2))
                )
