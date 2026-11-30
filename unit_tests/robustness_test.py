"""
What happens when something goes wrong, and what a scan costs.

Errors have to arrive in file order, after the matches that precede them,
and end the scan; a worker thread that dies must not hang the scan or lose
text silently; trailing bytes after compressed data are not data; and
neither time nor memory may grow with things they have no reason to grow
with (the width of the window, the amount of text between matches).
"""

import bz2
import errno
import gzip
import os
import random
import re
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import oracle
from file_re import file_re
from file_re._file_re import _set_block_adapt, _set_block_size
from utils import run_script

UTF8_ERROR = r"invalid UTF-8 at byte \d+ \(line \d+\)"


@pytest.fixture
def small_blocks():
    previous = _set_block_size(64), _set_block_adapt(False)
    yield
    _set_block_size(previous[0])
    _set_block_adapt(previous[1])


# -- errors arrive in order and end the scan ---------------------------------


def _file_with_bad_lines(path, lines=4000, every=38):
    out = []
    for i in range(lines):
        out.append(b"bad \xff o\n" if i % every == every - 1 else b"foo line %d\n" % i)
    path.write_bytes(b"".join(out))
    good = b"".join(out[: every - 1]).decode()
    return good


def _drain(iterator):
    """Everything the iterator yields, then how it ended."""
    spans = []
    try:
        for m in iterator:
            spans.append(m.span())
    except OSError as exc:
        return spans, str(exc)
    return spans, None


@pytest.mark.parametrize("packed", [False, True])
@pytest.mark.parametrize("threads", [1, 2, 16])
def test_error_comes_after_the_matches_before_it(tmp_path, small_blocks, threads, packed):
    path = tmp_path / "bad.txt"
    good = _file_with_bad_lines(path)
    message = oracle.decode_error(path.read_bytes())
    if packed:
        packed_path = tmp_path / "bad.txt.gz"
        packed_path.write_bytes(gzip.compress(path.read_bytes()))
        path = packed_path
    # Every match before the bad line, however the chunks are cut.
    before = [m.span() for m in re.finditer("o", good)]
    first, error = _drain(file_re.finditer("o", path, max_span_lines=1, threads=threads))
    assert error == message
    assert first == before
    # A thread that fails further into the file must not make the threads
    # still working on earlier parts drop them. That needs unlucky timing,
    # so try many times.
    for _ in range(300 if threads > 1 else 3):
        spans, error = _drain(file_re.finditer("o", path, max_span_lines=1, threads=threads))
        assert error == message
        assert spans == first


@pytest.mark.parametrize("name", ["bad.txt", "bad.txt.gz"])
@pytest.mark.parametrize("threads", [1, 3])
@pytest.mark.parametrize("n", [1, 3, None])
def test_iterator_is_finished_after_an_error(tmp_path, small_blocks, threads, name, n):
    plain = tmp_path / "bad.txt"
    good = _file_with_bad_lines(plain)
    path = tmp_path / name
    if name.endswith(".gz"):
        path.write_bytes(gzip.compress(plain.read_bytes()))
    # `\n?` lets a match touch two lines, so that `n` is not narrowed to 1.
    pattern = r"line \d+\n?"
    compiled = re.compile(pattern)
    window = 1 if n == 1 else 2
    expected = [m.span() for m in oracle.finditer_until_error(compiled, plain.read_bytes(), window)]
    assert expected == [m.span() for m in oracle.finditer(compiled, good, window)][: len(expected)]
    for make in (
        lambda: file_re.finditer(pattern, path, max_span_lines=n, threads=threads),
        lambda: (m for _, m in file_re.scan(path, {"a": pattern}, max_span_lines=n, threads=threads)),
    ):
        it = make()
        spans = []
        with pytest.raises(OSError, match=UTF8_ERROR):
            for m in it:
                spans.append(m.span())
        assert spans == expected
        # The error ended the scan: nothing after it is reported, with
        # offsets that would be wrong.
        assert list(it) == []


# -- text that does not decode ------------------------------------------------
#
# The scan yields exactly the matches that cannot depend on the bad line,
# then raises with its position, wherever the chunks happen to be cut.

# Pattern and the most lines a match of it can touch (None: unbounded).
_DECODE_PATTERNS = [("hit", 1), (r"hit\n?\w*", 2), (r"hit\s+\w+", None)]


def _bad_file(seed, lines=600):
    rng = random.Random(seed)
    out = [b"hit %d\n" % i if rng.random() < 0.5 else b"word %d\r\n" % i for i in range(lines)]
    bad = rng.randrange(lines)
    out[bad] = rng.choice([b"x \xff hit\n", b"hit \xc3(\n", b"\xe2\x82\n", b"caf\xc3\xa9 \x80\n"])
    if rng.random() < 0.3:
        # Valid text with non-ASCII characters before the bad line.
        out[rng.randrange(bad + 1)] = "hit é ü 😀\n".encode()
    return b"".join(out)


def _window(bound, n):
    if n is None:
        return bound
    return n if bound is None else min(n, bound)


def _decided(m, text, raw, window):
    """Whether a scan with this window yields `m` before its error."""
    bad_line = raw.count(b"\n", 0, oracle.undecodable_at(raw))
    return window is not None and oracle.lineno(text, m) - 1 + window - 1 < bad_line


@pytest.mark.parametrize("block", [1, 7, 64, 256 * 1024])
@pytest.mark.parametrize("threads", [1, 3])
@pytest.mark.parametrize("n", [1, 2, 3, None])
@pytest.mark.parametrize("packed", [False, True])
def test_matches_before_undecodable_text(tmp_path, block, threads, n, packed):
    previous = _set_block_size(block), _set_block_adapt(False)
    try:
        for seed in range(6):
            raw = _bad_file(seed)
            path = tmp_path / ("bad.txt.gz" if packed else "bad.txt")
            path.write_bytes(gzip.compress(raw) if packed else raw)
            message = oracle.decode_error(raw)
            text = oracle.normalize(raw, "replace")
            for pattern, bound in _DECODE_PATTERNS:
                compiled = re.compile(pattern)
                window = _window(bound, n)
                expected = [m.span() for m in oracle.finditer_until_error(compiled, raw, window)]
                case = (seed, pattern)

                spans, error = _drain(
                    file_re.finditer(pattern, path, max_span_lines=n, threads=threads)
                )
                assert (spans, error) == (expected, message), case

                with pytest.raises(OSError) as info:
                    file_re.findall(pattern, path, max_span_lines=n, threads=threads)
                assert str(info.value) == message, case

                if expected:
                    found = file_re.search(pattern, path, max_span_lines=n)
                    assert found is not None and found.span() == expected[0], case
                else:
                    with pytest.raises(OSError, match=re.escape(message)):
                        file_re.search(pattern, path, max_span_lines=n)

                start_decided = window is not None and window - 1 < raw.count(
                    b"\n", 0, oracle.undecodable_at(raw)
                )
                if start_decided:
                    want = oracle.match(compiled, text, window)
                    got = file_re.match(pattern, path, max_span_lines=n)
                    assert (got and got.span()) == (want and want.span()), case
                else:
                    with pytest.raises(OSError, match=re.escape(message)):
                        file_re.match(pattern, path, max_span_lines=n)

            # scan: one window for all patterns, the widest they need.
            names = [p for p, _ in _DECODE_PATTERNS[:2]]
            window = _window(2, n)
            want = [
                (name, m.span())
                for name, m in oracle.scan({p: re.compile(p) for p in names}, text, window)
                if _decided(m, text, raw, window)
            ]
            got = []
            with pytest.raises(OSError) as info:
                for name, m in file_re.scan(
                    path, {p: p for p in names}, max_span_lines=n, threads=threads
                ):
                    got.append((name, m.span()))
            assert (got, str(info.value)) == (want, message), seed
    finally:
        _set_block_size(previous[0])
        _set_block_adapt(previous[1])


@pytest.mark.parametrize(
    "data, encoding, message",
    [
        (b"hit\ninvalid: \xff\n", "utf-8", "invalid UTF-8 at byte 13 (line 2)"),
        (b"\xffhit\n", "utf-8", "invalid UTF-8 at byte 0 (line 1)"),
        (b"hit\r\n" * 3 + b"x\xff\r\n", "utf-8", "invalid UTF-8 at byte 16 (line 4)"),
        (b"hit\nhit \xe2\x82", "utf-8", "invalid UTF-8 at byte 8 (line 2)"),
        (b"hit\ncaf\xe9\n", "ascii", "invalid ASCII at byte 7 (line 2)"),
        (b"hit\n\x80 ok\n\x81\n", "cp1252", "invalid Windows-1252 at byte 9 (line 3)"),
    ],
)
def test_undecodable_message_has_position(tmp_path, data, encoding, message):
    path = tmp_path / "bad.txt"
    path.write_bytes(data)
    assert oracle.decode_error(data, encoding) == message
    spans, error = _drain(file_re.finditer("hit", path, max_span_lines=1, encoding=encoding))
    assert error == message
    expected = oracle.finditer_until_error(re.compile("hit"), data, 1, encoding)
    assert spans == [m.span() for m in expected]
    # Text that does not decode is never an error with errors="replace".
    assert file_re.findall("hit", path, encoding=encoding, errors="replace")


def test_window_drops_matches_that_could_reach_the_bad_line(tmp_path):
    # `a(?:\nb)?` on line 0 would be "a\nb" if line 1 were "b", so with a
    # two-line window it is not decided before the bad line.
    path = tmp_path / "bad.txt"
    path.write_bytes(b"a\n\xff\n")
    spans, error = _drain(file_re.finditer(r"a(?:\nb)?", path))
    assert (spans, error) == ([], "invalid UTF-8 at byte 2 (line 2)")
    # One line further away it is decided.
    path.write_bytes(b"a\nc\n\xff\n")
    spans, error = _drain(file_re.finditer(r"a(?:\nb)?", path))
    assert (spans, error) == ([(0, 1)], "invalid UTF-8 at byte 4 (line 3)")


# -- worker threads that die -------------------------------------------------

_FAULT_SCRIPT = """
    import sys
    from file_re import file_re
    from file_re._file_re import _set_block_size, _set_block_adapt, _set_worker_fault
    path, fault, threads = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
    _set_block_size(64)
    _set_block_adapt(False)
    expected = [m.span() for m in file_re.finditer("o", path, max_span_lines=1)]
    _set_worker_fault(fault)
    it = file_re.finditer("o", path, max_span_lines=1, threads=threads)
    spans = []
    try:
        for m in it:
            spans.append(m.span())
        print("no error")
    except OSError as exc:
        print(exc)
    except BaseException as exc:
        print(type(exc).__name__, exc)
    print(spans == expected[:len(spans)], len(spans) < len(expected), len(spans) > 0)
    print(list(it))
    _set_worker_fault(None)
    print([m.span() for m in file_re.finditer("o", path, max_span_lines=1, threads=threads)] == expected)
"""


@pytest.mark.parametrize("name", ["good.txt", "good.txt.gz"])
@pytest.mark.parametrize("threads", [2, 8])
@pytest.mark.parametrize("fault", [0, 5, 61])
def test_dead_worker_is_an_error_not_a_hang(tmp_path, name, threads, fault):
    raw = b"".join(b"foo line %d\n" % i for i in range(20000))
    path = tmp_path / name
    path.write_bytes(gzip.compress(raw) if name.endswith(".gz") else raw)
    # In a process of its own: the fault is process-wide, and a hang must
    # fail the test instead of stopping the run.
    out = run_script(_FAULT_SCRIPT, path, fault, threads, timeout=120).splitlines()
    assert out[0] == "a file_re worker thread stopped unexpectedly"
    in_order, incomplete, some = out[1].split()
    # Matches from the chunks before the lost one, and nothing after it.
    assert (in_order, incomplete) == ("True", "True")
    assert some == str(fault > 0)
    assert out[2] == "[]"
    assert out[3] == "True"


# -- trailing bytes after compressed data ------------------------------------

_TAILS = {
    "nothing": b"",
    "zero_padding": b"\0" * 512,
    "one_zero": b"\0",
    "long_zero_padding": b"\0" * 200_000,
    "junk": b"junk that is not a stream",
    "zeros_then_junk": b"\0" * 7 + b"junk",
}


@pytest.mark.parametrize("pack, suffix", [(gzip.compress, ".gz"), (bz2.compress, ".bz2")])
@pytest.mark.parametrize("tail", sorted(_TAILS))
@pytest.mark.parametrize("threads", [1, 2])
def test_trailing_bytes_after_compressed_data_are_ignored(tmp_path, pack, suffix, tail, threads):
    path = tmp_path / f"f.log{suffix}"
    path.write_bytes(pack(b"hello one\n") + pack(b"") + pack(b"hello two\n") + _TAILS[tail])
    got = file_re.findall(r"hello \w+", path, max_span_lines=1, threads=threads)
    assert got == ["hello one", "hello two"]
    assert file_re.search(r"two\n\z", path).span() == (16, 20)


@pytest.mark.parametrize("pack, suffix", [(gzip.compress, ".gz"), (bz2.compress, ".bz2")])
def test_zero_padding_between_compressed_members(tmp_path, pack, suffix):
    path = tmp_path / f"f.log{suffix}"
    path.write_bytes(pack(b"hello one\n") + b"\0" * 1000 + pack(b"hello two\n") + b"\0" * 3)
    assert file_re.findall(r"hello \w+", path) == ["hello one", "hello two"]


@pytest.mark.parametrize("pack, suffix", [(gzip.compress, ".gz"), (bz2.compress, ".bz2")])
@pytest.mark.parametrize("threads", [1, 3])
def test_many_small_compressed_members(tmp_path, pack, suffix, threads):
    """Thousands of members, so that their boundaries fall everywhere in
    the buffer the compressed bytes are read through, including across its
    end, with some zero padding in between."""
    rng = random.Random(3)
    path = tmp_path / f"f.log{suffix}"
    lines = [f"member {i} {'x' * rng.randint(0, 40)}\n" for i in range(12000)]
    with open(path, "wb") as f:
        for i, line in enumerate(lines):
            f.write(pack(line.encode()))
            if i % 97 == 0:
                f.write(b"\0" * rng.randint(1, 5))
    assert path.stat().st_size > 300_000
    text = "".join(lines)
    got = [m.span() for m in file_re.finditer(r"member (\d+)", path, max_span_lines=1, threads=threads)]
    assert got == [m.span() for m in re.finditer(r"member (\d+)", text)]


@pytest.mark.parametrize("pack, suffix", [(gzip.compress, ".gz"), (bz2.compress, ".bz2")])
def test_damaged_compressed_data_is_still_an_error(tmp_path, pack, suffix):
    path = tmp_path / f"f.log{suffix}"
    member = pack(b"hello one\n" * 500)
    cases = {
        "not a stream at all": b"hello one\n",
        "empty file": b"",
        "cut short": member[:-6],
        "second member cut short": member + member[: len(member) // 2],
        "second member damaged": member + member[:4] + b"\xff" * 40,
    }
    for what, data in cases.items():
        path.write_bytes(data)
        with pytest.raises(OSError):
            file_re.findall("hello", path)
        with pytest.raises(OSError):
            list(file_re.finditer("hello", path, max_span_lines=1, threads=2))


# -- exception types ----------------------------------------------------------


def _entry_points(path):
    compiled = file_re.compile("x")
    return [
        lambda: file_re.search("x", path),
        lambda: file_re.match("x", path),
        lambda: file_re.findall("x", path),
        lambda: file_re.finditer("x", path),
        lambda: file_re.scan(path, {"a": "x"}),
        lambda: compiled.search(path),
        lambda: compiled.match(path),
        lambda: compiled.findall(path, threads=2),
        lambda: compiled.finditer(path, 1),
    ]


@pytest.mark.parametrize("name", ["missing.txt", "missing.gz", "missing.zst"])
def test_missing_file_raises_file_not_found(tmp_path, name):
    path = tmp_path / name
    for call in _entry_points(path):
        with pytest.raises(FileNotFoundError) as info:
            call()
        assert info.value.errno == errno.ENOENT
        assert info.value.filename == str(path)
        assert info.value.strerror == os.strerror(errno.ENOENT)
        # The message is the one `open()` gives.
        with pytest.raises(FileNotFoundError) as builtin:
            open(path)
        assert str(info.value) == str(builtin.value)


@pytest.mark.skipif(sys.platform == "win32", reason="directories cannot be opened as files")
def test_directory_raises_is_a_directory(tmp_path):
    for call in _entry_points(tmp_path):
        with pytest.raises(IsADirectoryError) as info:
            # Iterators only read when they are asked for a match.
            result = call()
            if result is not None and not isinstance(result, list):
                next(iter(result), None)
        assert info.value.errno == errno.EISDIR
        assert info.value.filename == str(tmp_path)


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs a file the user may not read",
)
def test_unreadable_file_raises_permission_error(tmp_path):
    path = tmp_path / "secret.txt"
    path.write_text("x\n")
    path.chmod(0)
    try:
        for call in _entry_points(path):
            with pytest.raises(PermissionError) as info:
                call()
            assert info.value.errno == errno.EACCES
            assert info.value.filename == str(path)
    finally:
        path.chmod(0o600)


def test_errors_in_the_data_are_plain_oserror(tmp_path):
    bad_text = tmp_path / "bad.txt"
    bad_text.write_bytes(b"ok\n\xff\n")
    bad_gz = tmp_path / "bad.gz"
    bad_gz.write_bytes(b"this is not gzip")
    for path, message in [
        (bad_text, "invalid UTF-8 at byte 3 (line 2)"),
        (bad_gz, "invalid gzip header"),
    ]:
        with pytest.raises(OSError) as info:
            file_re.findall("x", path)
        assert type(info.value) is OSError
        assert info.value.errno is None
        assert str(info.value) == message


# -- cost ---------------------------------------------------------------------


def _blocks_log(seed, size, long_lines_after=None):
    """Back-to-back ``BEGIN``/``END`` blocks with filler lines inside."""
    rng = random.Random(seed)
    out = []
    total = 0
    k = 0
    while total < size:
        wide = long_lines_after is not None and total > long_lines_after
        filler = [
            f"  step {rng.randint(0, 999)} {'x' * rng.randint(100, 300) if wide else ''}\n"
            for _ in range(rng.choice([0, 1, 2, 5, 40, 400]))
        ]
        block = f"{k} BEGIN {k}\n" + "".join(filler) + f"END {k} café\n"
        out.append(block)
        total += len(block)
        k += 1
    return "".join(out)


# With the windows to try each with: the reference implementation takes
# time in proportion to the window for every line that has no match.
_BLOCK_PATTERNS = [
    (r"BEGIN (\d+)\n(?:.*\n)*?END \d+", 0, (40, 403, 3000, 60000)),
    (r"^.*BEGIN.*\n(?:.*\n)*?.*END.*$", re.MULTILINE, (40, 403, 3000)),
    (r"BEGIN.*END", re.DOTALL, (40, 403, 3000, 60000)),
    (r"BEGIN (\d+)\n.*?END \d*7 café$", re.DOTALL | re.MULTILINE, (40, 403)),
]


def test_wide_windows_over_many_chunks_match_oracle(tmp_path):
    """Windows wider than a block, at the real block size.

    Lines get longer halfway through, so chunks sized by the start of the
    file are too short for the window further on.
    """
    raw = _blocks_log(11, 2_500_000, long_lines_after=600_000).encode("utf-8")
    text = oracle.normalize(raw)
    plain = tmp_path / "blocks.log"
    plain.write_bytes(raw)
    packed = tmp_path / "blocks.log.gz"
    packed.write_bytes(gzip.compress(raw, 1))

    def snapshot(m):
        # Not the text: some of these matches are most of the file.
        if isinstance(m, re.Match):
            where = (oracle.lineno(text, m), oracle.byte_span(text, m), len(oracle.line(text, m)))
        else:
            where = (m.lineno, m.byte_span(), len(m.line))
        return (m.span(), m.groups(), where)

    for pattern, flags, windows in _BLOCK_PATTERNS:
        compiled = re.compile(pattern, flags)
        for n in windows:
            expected = [snapshot(m) for m in oracle.finditer(compiled, text, n)]
            assert expected
            for path, threads, max_memory in [
                (plain, 1, None),
                (plain, 3, None),
                (plain, 2, 130_000),
                (packed, 1, None),
                (packed, 3, None),
                (packed, 2, 130_000),
            ]:
                got = [
                    snapshot(m)
                    for m in file_re.finditer(
                        pattern, path, flags, max_span_lines=n, threads=threads, max_memory=max_memory
                    )
                ]
                assert got == expected, (pattern, n, path.name, threads, max_memory)


@pytest.mark.parametrize("threads", [1, 4])
def test_cost_does_not_grow_with_the_window(tmp_path, threads):
    rng = random.Random(5)
    lines = []
    size = 0
    while size < 16_000_000:
        i = len(lines)
        if rng.random() < 0.05:
            line = f"{i} BEGIN TXN id={i}\n  step one\n  step two\nEND TXN\n"
        else:
            line = f"{i} INFO request handler socket timeout retry cache id={i}\n"
        lines.append(line)
        size += len(line)
    path = tmp_path / "txn.log"
    path.write_text("".join(lines))
    pattern = r"(?s)BEGIN.*?END"

    def timed(n):
        best = None
        for _ in range(2):
            start = time.perf_counter()
            found = len(file_re.findall(pattern, path, max_span_lines=n, threads=threads))
            took = time.perf_counter() - start
            best = took if best is None else min(best, took)
        return found, best

    narrow_count, narrow = timed(5)
    for n in (2000, 100_000):
        count, wide = timed(n)
        assert count == narrow_count
        # Every match is four lines long, so the window changes nothing
        # about the work to do. The margin is for noisy machines: when the
        # cost follows the window, these take seconds.
        assert wide < 10 * narrow + 1.0, (n, narrow, wide)


_MEMORY_SCRIPT = """
    import resource, sys
    from file_re import file_re
    path, threads = sys.argv[1], int(sys.argv[2])
    def peak():
        scale = 1 if sys.platform == "darwin" else 1024
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale
    list(file_re.finditer("warm up", path, max_span_lines=1))
    before = peak()
    kept = list(file_re.finditer(r"id=\\d+\\n?", path, max_span_lines=2, threads=threads))
    print(len(kept), peak() - before)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="needs the resource module")
@pytest.mark.parametrize("threads", [1, 2])
def test_kept_matches_do_not_keep_the_text_around_them(tmp_path, threads):
    """Short lines with a match, between long lines without one, in a
    compressed file.

    A match keeps a copy of its line, not the chunk. Where a chunk begins
    with a matching line, a threaded scan may have to search it again and
    holds on to it until it knows; the matches it hands out must not.
    """
    path = tmp_path / "wide.log.gz"
    filler = b"x" * 4000 + b"\n"
    lines = 20000
    with gzip.open(path, "wb", compresslevel=1) as f:
        for i in range(lines):
            f.write(b"id=%d\n" % i + filler)
    decoded = lines * (len(filler) + 8)
    out = run_script(_MEMORY_SCRIPT, path, threads).split()
    assert int(out[0]) == lines
    assert int(out[1]) < decoded // 4, f"{int(out[1]) >> 20} MB kept for {decoded >> 20} MB of text"


# -- Ctrl-C --------------------------------------------------------------------

_INTERRUPT_SCRIPT = """
    import _thread, sys, threading, time
    from file_re import file_re
    path, threads, mode = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    threading.Timer(0.3, _thread.interrupt_main).start()
    started = time.perf_counter()
    try:
        if mode == "findall":
            file_re.findall(r"id=\\d+", path, max_span_lines=1, threads=threads)
        elif mode == "search":
            file_re.search(r"no such thing", path, max_span_lines=1)
        else:
            for _ in file_re.scan(path, {"a": "no such thing", "b": "nor this"}, max_span_lines=1, threads=threads):
                pass
        print("finished", time.perf_counter() - started)
    except KeyboardInterrupt:
        print("interrupted", time.perf_counter() - started)
"""

_ENDLESS_WRITER = """
    import sys, time
    block = b"".join(b"id=%d some text to search through\\n" % i for i in range(20000))
    deadline = time.monotonic() + float(sys.argv[2])
    try:
        with open(sys.argv[1], "wb") as f:
            while time.monotonic() < deadline:
                f.write(block)
    except BrokenPipeError:
        pass
"""


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a named pipe")
@pytest.mark.parametrize("threads", [1, 3])
@pytest.mark.parametrize("mode", ["findall", "search", "scan"])
def test_ctrl_c_ends_a_scan_that_would_not_end(tmp_path, threads, mode):
    """A pipe that is written to for a minute: only the interrupt can end
    the call within the time allowed."""
    if mode == "search" and threads > 1:
        pytest.skip("search has no threads")
    fifo = tmp_path / "endless.log"
    os.mkfifo(fifo)
    writer = subprocess.Popen([sys.executable, "-c", textwrap.dedent(_ENDLESS_WRITER), str(fifo), "60"])
    try:
        outcome, seconds = run_script(_INTERRUPT_SCRIPT, fifo, threads, mode, timeout=40).split()
    finally:
        writer.kill()
        writer.wait()
    assert outcome == "interrupted"
    assert float(seconds) < 5


_SAME_PROCESS_WRITER_SCRIPT = """
    import sys, threading, time
    from file_re import file_re
    path, mode, threads = sys.argv[1], sys.argv[2], int(sys.argv[3])

    def write():
        # Python code, so it needs the GIL to open its end of the pipe.
        time.sleep(0.2)
        with open(path, "w") as f:
            f.write("one\\nhit two\\n")

    threading.Thread(target=write).start()
    kw = {"max_span_lines": 1}
    if mode == "search":
        found = file_re.search("hit", path, **kw).span()
    elif mode == "match":
        found = file_re.match("one", path, **kw).span()
    elif mode == "findall":
        found = file_re.findall("hit", path, threads=threads, **kw)
    elif mode == "finditer":
        found = [m.span() for m in file_re.finditer("hit", path, threads=threads, **kw)]
    elif mode == "scan":
        found = [(n, m.span()) for n, m in file_re.scan(path, {"a": "hit"}, threads=threads, **kw)]
    elif mode == "compiled":
        found = [m.span() for m in file_re.compile("hit").finditer(path, threads=threads, **kw)]
    elif mode == "whole":
        # A pattern that can span any number of lines: whole-file mode.
        found = file_re.findall(r"hit\\s+\\w+", path)
    print(found)
"""


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a named pipe")
@pytest.mark.parametrize(
    "mode, expected",
    [
        ("search", "(4, 7)"),
        ("match", "(0, 3)"),
        ("findall", "['hit']"),
        ("finditer", "[(4, 7)]"),
        ("scan", "[('a', (4, 7))]"),
        ("compiled", "[(4, 7)]"),
        ("whole", "['hit two']"),
    ],
)
@pytest.mark.parametrize("threads", [1, 3])
def test_opening_a_pipe_lets_other_python_threads_run(tmp_path, mode, expected, threads):
    """Opening a FIFO waits for a writer. When the writer is a Python thread
    of the same process, holding the GIL while waiting would deadlock."""
    if mode in ("search", "match", "whole") and threads > 1:
        pytest.skip("no threads argument")
    fifo = tmp_path / "pipe.log"
    os.mkfifo(fifo)
    # A deadlock makes the subprocess run into the timeout.
    out = run_script(_SAME_PROCESS_WRITER_SCRIPT, fifo, mode, threads, timeout=30)
    assert out.strip() == expected


@pytest.mark.parametrize("threads", [1, 4])
def test_ctrl_c_ends_findall_on_a_large_file(tmp_path, threads):
    path = tmp_path / "big.log"
    block = b"".join(b"id=%d x\n" % i for i in range(100000))
    with open(path, "wb") as f:
        for _ in range(250):
            f.write(block)
    # Twenty-five million matches take several seconds and gigabytes to
    # collect; the interrupt comes after a fraction of a second.
    outcome, seconds = run_script(_INTERRUPT_SCRIPT, path, threads, "findall", timeout=300).split()
    assert outcome == "interrupted"
    assert float(seconds) < 2.5


_RESUME_SCRIPT = """
    import _thread, sys, threading
    from file_re import file_re
    path, threads = sys.argv[1], int(sys.argv[2])
    it = file_re.finditer(r"id=(\\d+)", path, max_span_lines=1, threads=threads)
    threading.Timer(0.2, _thread.interrupt_main).start()
    try:
        taken = len(list(it))
        print("finished")
    except KeyboardInterrupt:
        print("interrupted")
    # The iterator goes on from where it was.
    first = next(it)
    rest = 1
    for last in it:
        rest += 1
    print(first.lineno > 1, last.lineno, last.group(1), rest)
"""


@pytest.mark.parametrize("threads", [1, 4])
def test_iterator_can_go_on_after_ctrl_c(tmp_path, threads):
    path = tmp_path / "big.log"
    block = b"".join(b"id=%d x\n" % i for i in range(100000))
    blocks = 40
    with open(path, "wb") as f:
        for _ in range(blocks):
            f.write(block)
    out = run_script(_RESUME_SCRIPT, path, threads, timeout=300).split()
    assert out[0] == "interrupted"
    assert out[1] == "True"
    # It reached the last line of the file, and not by starting over.
    assert (int(out[2]), out[3]) == (blocks * 100000, "99999")
    assert 0 < int(out[4]) < blocks * 100000
