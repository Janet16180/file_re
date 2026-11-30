import codecs
import os
from typing import Iterator, List, Optional, Tuple, Union

from ._file_re import Pattern as _RustPattern
from .match import Match

_PathLike = Union[str, "os.PathLike[str]"]

_ERRORS = ("strict", "replace")

# Names as `codecs.lookup` reports them.
_ENCODINGS = ("utf-8", "ascii", "iso8859-1", "cp1252")


def _validate_span_lines(max_span_lines: Optional[int]) -> None:
    if max_span_lines is not None and max_span_lines <= 0:
        raise ValueError("max_span_lines must be >= 1")


def _validate_scan_args(
    max_span_lines: Optional[int],
    threads: int = 1,
    max_memory: Optional[int] = None,
    errors: str = "strict",
    encoding: str = "utf-8",
) -> str:
    """Check the arguments; return the canonical name of ``encoding``."""
    _validate_span_lines(max_span_lines)
    if threads < 0:
        raise ValueError("threads must be >= 0")
    if max_memory is not None and max_memory <= 0:
        raise ValueError("max_memory must be >= 1")
    if errors not in _ERRORS:
        raise ValueError(f"errors must be 'strict' or 'replace', not {errors!r}")
    try:
        name = codecs.lookup(encoding).name
    except (LookupError, TypeError):
        name = None
    if name not in _ENCODINGS:
        raise ValueError(
            "encoding must be 'utf-8', 'ascii', 'latin-1' or 'cp1252' "
            f"(or another name for one of them), not {encoding!r}"
        )
    return name


class Pattern:
    """
    A compiled regex pattern, mirroring :class:`re.Pattern`.

    Instances are produced by :func:`file_re.compile` and hold a compiled
    Rust regex. The compiled pattern is reused across calls, avoiding
    recompilation overhead for patterns applied to multiple files.

    Parameters
    ----------
    pattern : str
        The regex source string.
    flags : int, optional
        Bitwise OR of :mod:`re` flags. Defaults to ``0``.

    Raises
    ------
    ValueError
        If ``pattern`` is not a valid regex, or if ``flags`` contains
        :data:`re.LOCALE`.
    """

    def __init__(self, pattern: str, flags: int = 0) -> None:
        self._rust_pattern = _RustPattern(pattern, flags)
        self._pattern = pattern
        self._flags = flags

    @property
    def pattern(self) -> str:
        """
        The regex source string used to compile this pattern.

        Returns
        -------
        str
            The original pattern string.
        """
        return self._pattern

    @property
    def flags(self) -> int:
        """
        The flags used to compile this pattern.

        Returns
        -------
        int
            Bitwise OR of the :mod:`re` flags supplied at compile time.
        """
        return self._flags

    def search(
        self,
        file_path: _PathLike,
        max_span_lines: Optional[int] = None,
        *,
        errors: str = "strict",
        encoding: str = "utf-8",
    ) -> Optional[Match]:
        """
        Scan the file and return the first match anywhere.

        Parameters
        ----------
        file_path : str or os.PathLike
            Path to the target file. ``.gz``, ``.xz``, ``.zst`` and
            ``.bz2`` archives are decoded transparently.
        max_span_lines : int or None, optional
            How many lines a match may span. ``None`` (default) means
            any number, which loads the whole file unless the pattern
            itself cannot span more than a few lines; ``1`` scans line
            by line; ``N > 1`` lets a match span at most ``N`` lines.
        errors : {"strict", "replace"}, optional
            What to do with bytes that cannot be decoded: raise
            :class:`OSError` (default) or read each invalid sequence as
            U+FFFD.
        encoding : str, optional
            How the file's bytes are decoded: ``"utf-8"`` (default),
            ``"ascii"``, ``"latin-1"`` or ``"cp1252"``, under any name
            :mod:`codecs` knows them by.

        Returns
        -------
        Match or None
            The first match, or ``None`` if no match is found.

        Raises
        ------
        ValueError
            If ``max_span_lines`` is provided and not ``>= 1``, or
            ``errors`` or ``encoding`` is not one of the supported ones.
        OSError
            If the file cannot be opened or read.
        """
        encoding = _validate_scan_args(max_span_lines, errors=errors, encoding=encoding)
        return self._rust_pattern.search(
            file_path, max_span_lines, errors=errors, encoding=encoding
        )

    def match(
        self,
        file_path: _PathLike,
        max_span_lines: Optional[int] = None,
        *,
        errors: str = "strict",
        encoding: str = "utf-8",
    ) -> Optional[Match]:
        """
        Match the pattern anchored at the start of the file.

        Parameters
        ----------
        file_path : str or os.PathLike
            Path to the target file.
        max_span_lines : int or None, optional
            See :meth:`search`.
        errors : {"strict", "replace"}, optional
            See :meth:`search`.
        encoding : str, optional
            See :meth:`search`.

        Returns
        -------
        Match or None
            The match, or ``None`` if the pattern does not match at
            position 0.

        Raises
        ------
        ValueError
            If ``max_span_lines`` is provided and not ``>= 1``, or
            ``errors`` or ``encoding`` is not one of the supported ones.
        OSError
            If the file cannot be opened or read.
        """
        encoding = _validate_scan_args(max_span_lines, errors=errors, encoding=encoding)
        return self._rust_pattern.match(
            file_path, max_span_lines, errors=errors, encoding=encoding
        )

    def findall(
        self,
        file_path: _PathLike,
        max_span_lines: Optional[int] = None,
        *,
        threads: int = 1,
        max_memory: Optional[int] = None,
        errors: str = "strict",
        encoding: str = "utf-8",
    ) -> Union[List[Optional[str]], List[Tuple[Optional[str], ...]]]:
        """
        Return all non-overlapping matches in the file.

        Parameters
        ----------
        file_path : str or os.PathLike
            Path to the target file.
        max_span_lines : int or None, optional
            See :meth:`search`.
        threads : int, optional
            Threads used to search the file; ``0`` means one per CPU.
            Takes effect when the file is read in blocks: with
            ``max_span_lines``, or a pattern that cannot span many
            lines. Defaults to ``1``.
        max_memory : int or None, optional
            Soft limit, in bytes, on the file text held in memory at once
            when it is read in blocks, shared between the threads.
        errors : {"strict", "replace"}, optional
            See :meth:`search`.
        encoding : str, optional
            See :meth:`search`.

        Returns
        -------
        list
            If the pattern has no capturing groups, a list of match
            strings. With one group, a list of that group's text. With
            more, a list of tuples of the groups. A group that did not
            participate is ``None``.

        Raises
        ------
        ValueError
            If an argument is out of range.
        OSError
            If the file cannot be opened or read.
        """
        encoding = _validate_scan_args(max_span_lines, threads, max_memory, errors, encoding)
        return self._rust_pattern.findall(
            file_path,
            max_span_lines,
            threads=threads,
            max_memory=max_memory,
            errors=errors,
            encoding=encoding,
        )

    def finditer(
        self,
        file_path: _PathLike,
        max_span_lines: Optional[int] = None,
        *,
        threads: int = 1,
        max_memory: Optional[int] = None,
        errors: str = "strict",
        encoding: str = "utf-8",
    ) -> Iterator[Match]:
        """
        Iterate lazily over all non-overlapping matches in the file.

        Parameters
        ----------
        file_path : str or os.PathLike
            Path to the target file.
        max_span_lines : int or None, optional
            See :meth:`search`.
        threads : int, optional
            See :meth:`findall`.
        max_memory : int or None, optional
            See :meth:`findall`.
        errors : {"strict", "replace"}, optional
            See :meth:`search`.
        encoding : str, optional
            See :meth:`search`.

        Returns
        -------
        Iterator of Match
            A lazy iterator that yields :class:`Match` objects. The
            underlying file is closed when the iterator is exhausted or
            garbage collected.

        Raises
        ------
        ValueError
            If an argument is out of range.
        OSError
            If the file cannot be opened.
        """
        encoding = _validate_scan_args(max_span_lines, threads, max_memory, errors, encoding)
        return self._rust_pattern.finditer(
            file_path,
            max_span_lines,
            threads=threads,
            max_memory=max_memory,
            errors=errors,
            encoding=encoding,
        )

    def __repr__(self) -> str:
        return f"Pattern(pattern={self._pattern!r}, flags={self._flags})"
