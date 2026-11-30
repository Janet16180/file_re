import re
from pathlib import Path

import pytest

import oracle
from file_re import file_re

ROOT = Path(__file__).parent

file_types = [
    "simple_file.txt",
    "simple_file.txt.gz",
    "simple_file.txt.xz",
]


@pytest.mark.parametrize("file_name", file_types)
def test_ignorecase_flag(file_name):
    simple_file = Path(ROOT, "resources", file_name)

    match = file_re.search(r"somemixedcaseline", simple_file)
    assert match is None

    match = file_re.search(r"somemixedcaseline", simple_file, flags=re.IGNORECASE)
    assert match is not None
    assert match.group(0) == "someMixedCaseLINE"


@pytest.mark.parametrize("file_name", file_types)
def test_dotall_flag_allows_dot_to_match_newline(file_name):
    simple_file = Path(ROOT, "resources", file_name)

    match_no_dotall = file_re.search(r'"name": "John Doe",.+"age": 30', simple_file)
    assert match_no_dotall is None

    match = file_re.search(
        r'"name": "John Doe",.+"age": 30', simple_file, flags=re.DOTALL
    )
    assert match is not None
    assert "John Doe" in match.group(0)
    assert "30" in match.group(0)


@pytest.mark.parametrize("file_name", file_types)
def test_multiline_flag_anchors_line_boundaries(file_name):
    simple_file = Path(ROOT, "resources", file_name)

    match = file_re.search(r"^lowercaseonly$", simple_file, flags=re.MULTILINE)
    assert match is not None
    assert match.group(0) == "lowercaseonly"

    matches = file_re.findall(r"^user\d@example\.com", simple_file, flags=re.MULTILINE)
    assert len(matches) == 4


@pytest.mark.parametrize("file_name", file_types)
def test_verbose_flag_ignores_whitespace_and_comments(file_name):
    simple_file = Path(ROOT, "resources", file_name)

    pattern = r"""
        (\d{3})   # area code
        -
        (\d{3})   # prefix
        -
        (\d{4})   # line number
    """
    match = file_re.search(pattern, simple_file, flags=re.VERBOSE)
    assert match is not None
    assert match.group(0) == "123-456-7890"
    assert match.group(1, 2, 3) == ("123", "456", "7890")


@pytest.mark.parametrize("file_name", file_types)
def test_combined_flags(file_name):
    simple_file = Path(ROOT, "resources", file_name)

    match = file_re.search(
        r'"NAME": "JOHN DOE",.+"AGE": 30',
        simple_file,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert match is not None
    assert "John Doe" in match.group(0)


def test_locale_flag_raises_value_error():
    simple_file = Path(ROOT, "resources", "simple_file.txt")
    with pytest.raises(ValueError):
        file_re.search(r"foo", simple_file, flags=re.LOCALE)


def test_ascii_flag_does_not_warn(recwarn):
    simple_file = Path(ROOT, "resources", "simple_file.txt")
    file_re.search(r"foo", simple_file, flags=re.ASCII)
    file_re.compile(r"\w+", re.ASCII)
    assert not recwarn.list


_ASCII_TEXT = "h\u00e9llo w\u00f6rld \u0663\u0664 4 \u00df_x\u00a0y\tz\nna\u00efve caf\u00e9\n"


@pytest.mark.parametrize(
    "pattern",
    [
        # What the flag changes: these go by ASCII.
        r"\w+", r"\W+", r"\d+", r"\D+", r"\s+", r"\S+", r"\b", r"\b\w", r"\w\b",
        r"[\w-]+", r"[^\w\s]+", r"[\W\d]+", r"[^\W\d]+", r"[\s\S]", r"(\w+)\s(\w+)",
        # What it leaves alone: these match any character.
        r".", r".+", r"[^a]+", r"\u00e9", r"[\u00e0-\u00ff]+", r"h.llo", r"[^\n]*\u00e9[^\n]*", r"\p{L}+",
    ],
)
@pytest.mark.parametrize("extra", [0, re.MULTILINE, re.DOTALL, re.IGNORECASE, re.VERBOSE])
def test_ascii_flag_matches_python(tmp_path, pattern, extra):
    path = tmp_path / "f.txt"
    path.write_text(_ASCII_TEXT, encoding="utf-8")
    flags = re.ASCII | extra
    try:
        expected_re = re.compile(pattern, flags)
    except re.error:
        # A class Python does not have; the two modes must then differ
        # only in what Python has.
        assert pattern == r"\p{L}+"
        assert file_re.findall(pattern, path, flags) == file_re.findall(pattern, path, extra)
        return
    for n in (None, 1, 2):
        expected = [(m.span(), m.group(), m.groups()) for m in oracle.finditer(expected_re, _ASCII_TEXT, n)]
        got = [(m.span(), m.group(), m.groups()) for m in file_re.finditer(pattern, path, flags, max_span_lines=n)]
        assert got == expected, n
    # Without the flag the same pattern is Unicode-aware, as in Python.
    unicode_re = re.compile(pattern, extra)
    assert [m.span() for m in file_re.finditer(pattern, path, extra)] == [
        m.span() for m in oracle.finditer(unicode_re, _ASCII_TEXT)
    ]


@pytest.mark.parametrize("pattern", [r"\B", r"a\Bb", r"(?x) \w \B", r"(\B|x)+"])
def test_not_word_boundary_is_refused_with_the_ascii_flag(tmp_path, pattern):
    with pytest.raises(ValueError, match=r"\\B is not supported together with re\.ASCII"):
        file_re.compile(pattern, re.ASCII)
    with pytest.raises(ValueError, match="drop the flag"):
        file_re.search(pattern, tmp_path / "missing.txt", re.ASCII)
    # Without the flag it works as in ``re``, and so does a ``\B`` in a
    # part of an ASCII pattern that is switched back to Unicode.
    path = tmp_path / "f.txt"
    text = "h\u00e9llo a_b wxyz\n"
    path.write_text(text, encoding="utf-8")
    for unflagged in (r"\B\w", r"\w\B", r"\B"):
        assert [m.span() for m in file_re.finditer(unflagged, path)] == [
            m.span() for m in re.finditer(unflagged, text)
        ]
    assert file_re.findall(r"\w(?u:\B\w)", path, re.ASCII) == re.findall(r"\w(?u:\B\w)", text, re.ASCII)


def test_ascii_flag_keeps_the_pattern_and_reports_errors_against_it():
    compiled = file_re.compile(r"\w+\b", re.ASCII)
    assert compiled.pattern == r"\w+\b"
    assert compiled.flags == re.ASCII
    with pytest.raises(ValueError) as info:
        file_re.compile(r"\w+(\d", re.ASCII)
    # The diagram shows what was written, not what it was turned into.
    assert r"\w+(\d" in str(info.value)
    assert "a-zA-Z" not in str(info.value)


def test_ascii_flag_with_inline_unicode_group(tmp_path):
    """``(?u:...)`` switches a part of an ASCII pattern back, as in Python."""
    path = tmp_path / "f.txt"
    path.write_text("\u00e9a a\u00e9\n", encoding="utf-8")
    assert file_re.findall(r"\w(?u:\w)", path, re.ASCII) == re.findall(r"\w(?u:\w)", "\u00e9a a\u00e9\n", re.ASCII)
    assert file_re.findall(r"(?u:\w)\w", path, re.ASCII) == ["\u00e9a"]


def test_debug_flag_warns():
    simple_file = Path(ROOT, "resources", "simple_file.txt")
    with pytest.warns(UserWarning):
        file_re.search(r"foo", simple_file, flags=re.DEBUG)


def test_crlf_streaming_end_anchor():
    crlf_file = Path(ROOT, "resources", "crlf_sample.txt")

    match = file_re.search(
        r"foo$", crlf_file, flags=re.MULTILINE, max_span_lines=1
    )
    assert match is not None
    assert match.group(0) == "foo"

    matches = file_re.findall(
        r"foo$", crlf_file, flags=re.MULTILINE, max_span_lines=1
    )
    assert matches == ["foo", "foo"]

    matches = file_re.findall(
        r"foo$", crlf_file, flags=re.MULTILINE, max_span_lines=2
    )
    assert matches == ["foo", "foo"]
