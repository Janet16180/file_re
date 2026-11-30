"""
Reference implementation of file_re's matching rules, built on :mod:`re`.

``re`` is used as the single-match engine; this module only adds the
iteration and ``max_span_lines`` rules, written the slow obvious way, so
tests can compare ``file_re`` against it on arbitrary inputs.

Rules (see ``file_re/src/scanner.rs``):

* Matches are reported left to right and do not overlap. After an empty
  match the scan resumes one character later.
* With ``max_span_lines=n``, a match starting on line ``L`` must end
  before the line terminator of line ``L + n - 1``.
* Anchors see the real file whatever the window is. Without
  ``re.MULTILINE``, ``$`` matches only at the very end of the file: not at
  the end of a window, and (unlike :mod:`re`) not before a final newline.
* ``\\r\\n`` is read as ``\\n``, like Python's text mode.
* With ``errors="replace"`` invalid UTF-8 is decoded the way
  ``bytes.decode("utf-8", "replace")`` decodes it.
* With ``encoding`` the bytes are decoded the way
  ``bytes.decode(encoding, errors)`` decodes them.
* Without ``errors="replace"``, bytes that do not decode on line ``B``
  end the scan with an error (see :func:`decode_error`), after the matches
  that start on a line ``L`` with ``L + n - 1 < B``: those whose window
  ends before line ``B``, so that its content cannot change them. In
  whole-file mode nothing comes before the error.
* ``scan`` matches every pattern independently and merges the results by
  start position; patterns that match at the same position are reported
  in the order they were given.
* ``findall`` gives the whole match for a pattern without groups, the
  group's text for a pattern with one group and a tuple of the groups'
  texts otherwise; a group that did not participate is ``None``.
* None of this depends on ``threads`` or ``max_memory``.

Where a match is (see :func:`lineno`, :func:`line` and :func:`byte_span`):

* Lines are separated by ``\\n`` only. ``lineno`` is one more than the
  number of ``\\n`` before the start of the match.
* ``line`` is the text from the start of the line the match starts on to
  the end of the line it ends on, without that line's terminator. A
  non-empty match that ends with a ``\\n`` it consumed ends on the line
  that ``\\n`` terminates, not on the next one. An empty match is on the
  line at its position.
* ``byte_span`` is where the match is in the bytes of the file: the
  offsets of the first byte its text was decoded from and of the first
  byte after it. A ``\\n`` that was read from ``\\r\\n`` starts at the
  ``\\r``.
"""

import bisect
import codecs
import functools
import re
from typing import Iterator, List, Optional

try:  # Python 3.11+
    from re import _compiler, _constants, _parser
except ImportError:  # pragma: no cover - older interpreters
    import sre_compile as _compiler
    import sre_constants as _constants
    import sre_parse as _parser


_invalid = []


def _note_invalid(exc):
    _invalid.append((exc.start, exc.end))
    return ("\ufffd", exc.end)


codecs.register_error("file_re_oracle", _note_invalid)


def _char_starts(raw: bytes, encoding: str, errors: str):
    """The decoded text of ``raw`` and, for every character of it, the
    offset in ``raw`` of the first byte it was decoded from."""
    del _invalid[:]
    decoded = raw.decode(encoding, "file_re_oracle" if errors == "replace" else errors)
    invalid = list(_invalid)
    assert decoded == raw.decode(encoding, errors)
    if len(decoded) == len(raw):
        # One byte per character throughout.
        return decoded, range(len(raw))
    utf8 = codecs.lookup(encoding).name == "utf-8"
    starts = []
    pos = 0
    for start, end in invalid + [(len(raw), len(raw))]:
        for ch in raw[pos:start].decode(encoding):
            starts.append(pos)
            code = ord(ch)
            pos += 1 if not utf8 or code < 0x80 else 2 if code < 0x800 else 3 if code < 0x10000 else 4
        assert pos == start
        if start < len(raw):
            # The replacement character stands for raw[start:end].
            starts.append(start)
        pos = end
    assert len(starts) == len(decoded)
    return decoded, starts


class Text(str):
    """The text of a file as file_re reads it, which remembers the bytes
    it was read from."""

    raw: bytes
    encoding: str
    errors: str

    @functools.cached_property
    def offsets(self):
        """``offsets[i]`` is where character ``i`` starts in ``raw``;
        ``offsets[len(self)]`` is ``len(raw)``."""
        decoded, starts = _char_starts(self.raw, self.encoding, self.errors)
        if "\r\n" not in decoded:
            return list(starts) + [len(self.raw)] if not isinstance(starts, range) else range(len(self.raw) + 1)
        offsets = []
        skip = False
        for i, ch in enumerate(decoded):
            if skip:
                # The "\n" of a pair starts where its "\r" did.
                skip = False
                continue
            offsets.append(starts[i])
            skip = ch == "\r" and decoded.startswith("\n", i + 1)
        offsets.append(len(self.raw))
        assert len(offsets) == len(self) + 1
        return offsets

    @functools.cached_property
    def newlines(self):
        return [i for i, ch in enumerate(self) if ch == "\n"]


def normalize(raw: bytes, errors: str = "strict", encoding: str = "utf-8") -> Text:
    text = Text(raw.decode(encoding, errors).replace("\r\n", "\n"))
    text.raw = raw
    text.encoding = encoding
    text.errors = errors
    return text


def _as_text(text: str) -> Text:
    """``text`` as the content of a UTF-8 file with ``\\n`` line ends."""
    return text if isinstance(text, Text) else _from_str(text)


@functools.lru_cache(maxsize=4)
def _from_str(text: str) -> Text:
    return normalize(text.encode("utf-8"))


def lineno(text: str, m: "re.Match[str]") -> int:
    return bisect.bisect_left(_as_text(text).newlines, m.start()) + 1


def line(text: str, m: "re.Match[str]") -> str:
    start = text.rfind("\n", 0, m.start()) + 1
    if m.end() > m.start() and text[m.end() - 1] == "\n":
        end = m.end() - 1
    else:
        end = text.find("\n", m.end())
        if end < 0:
            end = len(text)
    return text[start:end]


def byte_span(text: str, m: "re.Match[str]"):
    offsets = _as_text(text).offsets
    return (offsets[m.start()], offsets[m.end()])


def snapshot(m):
    """Everything a match reports, for a match of ``re`` on a text of
    :func:`normalize` (or ``None``) and for a match of file_re alike."""
    if m is None:
        return None
    described = (m.span(), m.group(0), m.groups(), m.groupdict())
    if isinstance(m, re.Match):
        text = m.string
        return described + (lineno(text, m), line(text, m), byte_span(text, m))
    return described + (m.lineno, m.line, m.byte_span())


def _rewrite_ends(items, flags, fail_at_end):
    """Rewrite the end anchors of a parsed pattern in place.

    ``re`` limits a search with ``endpos``, which it then treats as the end
    of the string, and its ``$`` also matches before a final newline. Both
    disagree with the rules above, so the anchors are replaced: ``$``
    outside ``re.MULTILINE`` becomes ``\\Z``, and with ``fail_at_end`` (for
    a search whose ``endpos`` is not the end of the file) ``$`` and ``\\Z``
    cannot match at all.
    """
    c = _constants
    for i, (op, av) in enumerate(items):
        if op is c.AT:
            multiline = flags & re.MULTILINE
            if av is c.AT_END_STRING or (av is c.AT_END and not multiline):
                if fail_at_end:
                    never = _parser.SubPattern(items.state, [])
                    items[i] = (c.ASSERT_NOT, (1, never))
                else:
                    items[i] = (c.AT, c.AT_END_STRING)
        elif op is c.SUBPATTERN:
            _, add, remove, sub = av
            _rewrite_ends(sub, (flags | add) & ~remove, fail_at_end)
        elif op is c.BRANCH:
            for sub in av[1]:
                _rewrite_ends(sub, flags, fail_at_end)
        elif op in (c.MAX_REPEAT, c.MIN_REPEAT) or op is getattr(c, "POSSESSIVE_REPEAT", None):
            _rewrite_ends(av[2], flags, fail_at_end)
        elif op in (c.ASSERT, c.ASSERT_NOT):
            _rewrite_ends(av[1], flags, fail_at_end)
        elif op is getattr(c, "ATOMIC_GROUP", None):
            _rewrite_ends(av, flags, fail_at_end)
        elif op is c.GROUPREF_EXISTS:
            for sub in av[1:]:
                if sub is not None:
                    _rewrite_ends(sub, flags, fail_at_end)


@functools.lru_cache(maxsize=None)
def _variant(pattern: "re.Pattern[str]", fail_at_end: bool) -> "re.Pattern[str]":
    """``pattern`` with its end anchors following file_re's rules."""
    parsed = _parser.parse(pattern.pattern, pattern.flags)
    _rewrite_ends(parsed, parsed.state.flags, fail_at_end)
    return _compiler.compile(parsed, pattern.flags)


def _search(pattern, text, pos, limit=None):
    """Leftmost match within ``text[pos:limit]`` that sees the whole text."""
    if limit is None or limit >= len(text):
        return _variant(pattern, False).search(text, pos)
    return _variant(pattern, True).search(text, pos, limit)


def _line_end(text: str, pos: int) -> int:
    end = text.find("\n", pos)
    return len(text) if end < 0 else end


def _window_limit(text: str, pos: int, n: int) -> int:
    limit = pos
    for _ in range(n):
        limit = text.find("\n", limit)
        if limit < 0:
            return len(text)
        limit += 1
    return limit - 1


def _next_match(
    pattern: "re.Pattern[str]", text: str, pos: int, n: Optional[int]
) -> Optional["re.Match[str]"]:
    if n is None:
        return _search(pattern, text, pos)
    while pos <= len(text):
        line_end = _line_end(text, pos)
        m = _search(pattern, text, pos, _window_limit(text, pos, n))
        if m and m.start() <= line_end:
            return m
        pos = line_end + 1
    return None


def finditer(
    pattern: "re.Pattern[str]", text: str, n: Optional[int] = None
) -> Iterator["re.Match[str]"]:
    pos = 0
    while pos <= len(text):
        m = _next_match(pattern, text, pos, n)
        if m is None:
            return
        yield m
        pos = m.end() if m.end() > m.start() else m.end() + 1


def search(pattern, text, n=None):
    return next(finditer(pattern, text, n), None)


def match(pattern, text, n=None):
    limit = len(text) if n is None else _window_limit(text, 0, n)
    if limit >= len(text):
        return _variant(pattern, False).match(text)
    return _variant(pattern, True).match(text, 0, limit)


def findall(pattern, text, n=None) -> List:
    out = []
    for m in finditer(pattern, text, n):
        if pattern.groups == 0:
            out.append(m.group(0))
        elif pattern.groups == 1:
            out.append(m.group(1))
        else:
            out.append(m.groups())
    return out


_ENCODING_NAMES = {
    "utf-8": "UTF-8",
    "ascii": "ASCII",
    "latin-1": "Latin-1",
    "cp1252": "Windows-1252",
}


def undecodable_at(raw: bytes, encoding: str = "utf-8") -> Optional[int]:
    """Offset of the first byte of ``raw`` that does not decode, if any."""
    try:
        raw.decode(encoding)
    except UnicodeDecodeError as exc:
        return exc.start
    return None


def decode_error(raw: bytes, encoding: str = "utf-8") -> Optional[str]:
    """The message of the error a strict scan of ``raw`` ends with."""
    at = undecodable_at(raw, encoding)
    if at is None:
        return None
    line_number = raw.count(b"\n", 0, at) + 1
    return f"invalid {_ENCODING_NAMES[encoding]} at byte {at} (line {line_number})"


def finditer_until_error(pattern, raw: bytes, n=None, encoding: str = "utf-8"):
    """The matches a strict scan of ``raw`` yields before its error.

    ``n`` is the window the scan really uses, after narrowing (``None`` for
    whole-file mode)."""
    text = normalize(raw, "replace", encoding)
    at = undecodable_at(raw, encoding)
    if at is None:
        return list(finditer(pattern, text, n))
    if n is None:
        return []
    bad_line = raw.count(b"\n", 0, at)
    return [m for m in finditer(pattern, text, n) if lineno(text, m) - 1 + n - 1 < bad_line]


def scan(patterns, text, n=None):
    """``patterns`` maps names to compiled patterns; yields ``(name, match)``."""
    found = []
    for order, (name, pattern) in enumerate(patterns.items()):
        for m in finditer(pattern, text, n):
            found.append((m.start(), order, name, m))
    found.sort(key=lambda item: item[:2])
    return [(name, m) for _, _, name, m in found]
