"""
Larger inputs at the real block size.

The differential tests shrink the block size to put chunk boundaries
everywhere in tiny files. These tests keep the default block size and use
files of a few megabytes instead, so the code runs the way it does in
production: many chunks per thread, several rounds of threads, and buffers
that are reused.
"""

import gzip
import random
import re
import threading

import pytest

import oracle
from file_re import file_re

WORDS = "alpha beta gamma delta request handler socket timeout retry cache café naïve 日本語".split()


def make_log(seed, lines, crlf=False):
    rng = random.Random(seed)
    out = []
    for i in range(lines):
        roll = rng.random()
        if roll < 0.004:
            out.append(f"{i} BEGIN TXN id={i}\n  step {rng.choice(WORDS)}\n  step two\nEND TXN\n")
        elif roll < 0.03:
            out.append(f"{i} ERROR: {rng.choice(WORDS)} failed code={rng.randint(1, 999)}\n")
        elif roll < 0.035:
            out.append("\n")
        elif roll < 0.037:
            out.append("x" * rng.randint(1000, 400000) + " ERROR: long failed code=1\n")
        else:
            out.append(f"{i} INFO {' '.join(rng.choices(WORDS, k=6))} id={i}\n")
    text = "".join(out)
    return text.replace("\n", "\r\n") if crlf else text


PATTERNS = [
    (r"ERROR: (\w+) failed code=(\d+)", 0),
    (r"BEGIN TXN id=(\d+)\n(?:.*\n){0,3}END TXN", 0),
    (r"id=(\d*7)$", re.MULTILINE),
    (r"café \w+", 0),
    (r"^$", re.MULTILINE),
    (r"END TXN\s+\d+ ERROR", 0),
    (r"(?P<n>\d+) INFO (?P<first>\w+)", 0),
    (r"code=\d+\n\d+ ERROR", 0),
    (r"x{50,}", 0),
    (r"\A\d+", 0),
    (r"two\nEND TXN\n(\d+)", 0),
    # A literal in the middle: found by substring search, then matched on
    # the surrounding lines.
    (r"^[^\r\n]*(?:failed code=7\d)[^\r\n]*(?:\r?\n|(?-m:$))", re.MULTILINE),
    (r"^.*(?:BEGIN TXN|socket failed|日本語 failed).*$", re.MULTILINE),
    (r"\d+ (?:BEGIN TXN id)=\d+", 0),
    (r"\s+step (?:two\nEND TXN)", 0),
    (r"(?i)^\d+ \w+: caf[eé] failed", re.MULTILINE),
    # Short and long literals in one set, few enough to look for together
    # and, in the second pattern, enough to look for as two sets.
    (r"^.*(?:TXN|ERROR: socket|日本語 failed|=77|step two\nEND).*$", re.MULTILINE),
    (
        r"^.*(?:TXN|=77|é n|ERROR: socket|日本語 failed|step two\nEND|"
        + "|".join(f"code={k}7 " for k in range(10, 30))
        + r").*$",
        re.MULTILINE,
    ),
]


snapshot = oracle.snapshot


@pytest.mark.parametrize("seed, crlf", [(1, False), (2, True)])
def test_large_file_matches_oracle(tmp_path, seed, crlf):
    raw = make_log(seed, 30000, crlf).encode("utf-8")
    assert len(raw) > 4 * 1024 * 1024
    plain = tmp_path / "big.log"
    plain.write_bytes(raw)
    packed = tmp_path / "big.log.gz"
    packed.write_bytes(gzip.compress(raw, 1))
    text = oracle.normalize(raw)
    for pattern, flags in PATTERNS:
        compiled = re.compile(pattern, flags)
        for n in (None, 1, 4):
            expected = [snapshot(m) for m in oracle.finditer(compiled, text, n)]
            for path, threads, max_memory in [
                (plain, 1, None),
                (plain, 4, None),
                (plain, 0, None),
                (plain, 3, 300000),
                (packed, 1, None),
                (packed, 4, None),
            ]:
                got = [
                    snapshot(m)
                    for m in file_re.finditer(
                        pattern,
                        path,
                        flags,
                        max_span_lines=n,
                        threads=threads,
                        max_memory=max_memory,
                    )
                ]
                assert got == expected, (pattern, n, path.name, threads, max_memory)
            assert file_re.findall(pattern, plain, flags, max_span_lines=n, threads=4) == (
                oracle.findall(compiled, text, n)
            )

    named = {f"p{i}": file_re.compile(p, f) for i, (p, f) in enumerate(PATTERNS)}
    reference = {f"p{i}": re.compile(p, f) for i, (p, f) in enumerate(PATTERNS)}
    for n in (None, 1, 4):
        expected = [(name, snapshot(m)) for name, m in oracle.scan(reference, text, n)]
        for path, threads in [(plain, 1), (plain, 5), (packed, 3)]:
            got = [
                (name, snapshot(m))
                for name, m in file_re.scan(path, named, max_span_lines=n, threads=threads)
            ]
            assert got == expected, (n, path.name, threads)


def test_sparse_literals_across_many_patterns(tmp_path):
    """Thirty whole-line patterns over a file where almost no chunk has a hit."""
    rng = random.Random(7)
    lines = [f"{i} quiet {' '.join(rng.choices(WORDS, k=8))}\n" for i in range(60000)]
    words = [f"MARK{k:02d}" for k in range(30)]
    for k, word in enumerate(words):
        for at in rng.sample(range(len(lines)), 3):
            lines[at] = f"{at} noise {word} tail {word if k % 5 == 0 else ''}\r\n"
    lines[-1] = f"last {words[3]} no newline"
    raw = "".join(lines).encode("utf-8")
    path = tmp_path / "sparse.log"
    path.write_bytes(raw)
    text = oracle.normalize(raw)

    def whole_line(word):
        return rf"(?m)^[^\r\n]*(?:{word})[^\r\n]*(?:\r?\n|(?-m:$))"

    named = {word: whole_line(word) for word in words}
    reference = {word: re.compile(whole_line(word)) for word in words}
    combined = whole_line("|".join(words))
    for n in (None, 1, 2, 5):
        expected = [(name, snapshot(m)) for name, m in oracle.scan(reference, text, n)]
        # A line-mode match cannot include the terminator the pattern asks
        # for, so there only the unterminated last line matches.
        assert len(expected) == 1 if n == 1 else len(expected) >= 60
        for threads in (1, 4):
            got = [
                (name, snapshot(m))
                for name, m in file_re.scan(path, named, max_span_lines=n, threads=threads)
            ]
            assert got == expected, (n, threads)
            one = [snapshot(m) for m in file_re.finditer(combined, path, max_span_lines=n, threads=threads)]
            assert one == [snapshot(m) for m in oracle.finditer(re.compile(combined), text, n)]


def test_scans_from_several_python_threads_do_not_interfere(tmp_path):
    files = []
    for seed in range(4):
        path = tmp_path / f"f{seed}.log"
        text = make_log(10 + seed, 8000)
        path.write_text(text, encoding="utf-8")
        files.append((path, text))
    pattern = r"ERROR: (\w+) failed code=(\d+)"
    errors = []

    def work(path, text):
        try:
            expected = [m.span() for m in re.finditer(pattern, text)]
            for threads in (1, 3, 1, 3):
                got = [m.span() for m in file_re.finditer(pattern, path, max_span_lines=1, threads=threads)]
                assert got == expected
        except BaseException as exc:  # reported in the main thread
            errors.append(exc)

    workers = [threading.Thread(target=work, args=f) for f in files for _ in range(2)]
    for w in workers:
        w.start()
    for w in workers:
        w.join(120)
    assert not any(w.is_alive() for w in workers)
    assert not errors, errors[:1]


@pytest.mark.parametrize("threads", [1, 4])
def test_abandoned_iterators_leave_nothing_running(tmp_path, threads):
    path = tmp_path / "big.log"
    path.write_text(make_log(3, 20000), encoding="utf-8")
    before = threading.active_count()
    for _ in range(50):
        it = file_re.finditer("INFO", path, max_span_lines=1, threads=threads)
        for _ in range(5):
            next(it)
        del it
        scan = file_re.scan(path, {"a": "INFO", "b": "ERROR"}, threads=threads)
        next(scan)
    assert threading.active_count() == before
    # The file is not held open by anything left behind.
    path.unlink()
    assert not path.exists()


def test_very_wide_window(tmp_path):
    path = tmp_path / "f.txt"
    text = "".join(f"row {i}\n" for i in range(5000))
    path.write_text(text)
    pattern = r"row 10\n(?:row \d+\n)*row 4000\n"
    compiled = re.compile(pattern)
    # 3991 rows plus the terminator of the last one, which a window only
    # includes if it reaches one line further.
    for n in (3990, 3991, 3992, 4500):
        expected = [m.span() for m in oracle.finditer(compiled, text, n)]
        assert (expected != []) == (n >= 3992)
        for threads in (1, 3):
            got = [m.span() for m in file_re.finditer(pattern, path, max_span_lines=n, threads=threads)]
            assert got == expected, (n, threads)
