import os  # noqa: F401  (resolves the path annotation for the docs)
import re
import warnings
from typing import Iterator, List, Mapping, Optional, Tuple, Union

from ._file_re import Pattern as _RustPattern
from ._file_re import _findall, _finditer, _match, _scan, _search
from .match import Match
from .pattern import Pattern, _PathLike, _validate_scan_args

def _check_flags(flags: int) -> None:
    if flags & re.DEBUG:
        warnings.warn(
            "re.DEBUG is not supported by file_re and is ignored.",
            UserWarning,
            stacklevel=3,
        )


class file_re_cls:
    """
    Static facade that exposes the public ``file_re`` API.

    The class mirrors the module-level surface of :mod:`re`. Each method
    is a thin adapter over the Rust extension: it validates the arguments
    and warns about flags that have no effect. Patterns
    passed as strings are compiled once and cached, as in :mod:`re`.
    """

    @staticmethod
    def search(
        pattern: str,
        file_path: _PathLike,
        flags: int = 0,
        *,
        max_span_lines: Optional[int] = None,
        errors: str = "strict",
        encoding: str = "utf-8",
    ) -> Optional[Match]:
        """
        Scan the file and return the first match anywhere.

        Parameters
        ----------
        pattern : str
            The regex pattern to search for.
        file_path : str or os.PathLike
            Path to the file. ``.gz``, ``.xz``, ``.zst`` and ``.bz2``
            archives are decoded transparently.
        flags : int, optional
            Bitwise OR of :mod:`re` flags. Defaults to ``0``.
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
            If ``max_span_lines`` is provided and not ``>= 1``, if
            ``pattern`` is invalid, or if ``flags`` contains
            :data:`re.LOCALE`.
        OSError
            If the file cannot be opened or read.

        Examples
        --------
        >>> from file_re import file_re
        >>> m = file_re.search(r"ERROR: (\\w+)", "server.log")
        >>> m.group(1) if m else None
        """
        encoding = _validate_scan_args(max_span_lines, errors=errors, encoding=encoding)
        _check_flags(flags)
        return _search(
            pattern,
            file_path,
            flags,
            max_span_lines=max_span_lines,
            errors=errors,
            encoding=encoding,
        )

    @staticmethod
    def match(
        pattern: str,
        file_path: _PathLike,
        flags: int = 0,
        *,
        max_span_lines: Optional[int] = None,
        errors: str = "strict",
        encoding: str = "utf-8",
    ) -> Optional[Match]:
        """
        Match the pattern anchored at the start of the file.

        Parameters
        ----------
        pattern : str
            The regex pattern to match.
        file_path : str or os.PathLike
            Path to the file.
        flags : int, optional
            Bitwise OR of :mod:`re` flags. Defaults to ``0``.
        max_span_lines : int or None, optional
            See :meth:`search`.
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
            The match, or ``None`` if the pattern does not match at
            position 0.

        Raises
        ------
        ValueError
            If ``max_span_lines`` is not ``>= 1``, if ``pattern`` is
            invalid, or if ``flags`` contains :data:`re.LOCALE`.
        OSError
            If the file cannot be opened or read.
        """
        encoding = _validate_scan_args(max_span_lines, errors=errors, encoding=encoding)
        _check_flags(flags)
        return _match(
            pattern,
            file_path,
            flags,
            max_span_lines=max_span_lines,
            errors=errors,
            encoding=encoding,
        )

    @staticmethod
    def findall(
        pattern: str,
        file_path: _PathLike,
        flags: int = 0,
        *,
        max_span_lines: Optional[int] = None,
        threads: int = 1,
        max_memory: Optional[int] = None,
        errors: str = "strict",
        encoding: str = "utf-8",
    ) -> Union[List[Optional[str]], List[Tuple[Optional[str], ...]]]:
        """
        Return all non-overlapping matches in the file.

        Parameters
        ----------
        pattern : str
            The regex pattern to search for.
        file_path : str or os.PathLike
            Path to the file.
        flags : int, optional
            Bitwise OR of :mod:`re` flags. Defaults to ``0``.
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
            What to do with bytes that cannot be decoded: raise
            :class:`OSError` (default) or read each invalid sequence as
            U+FFFD.
        encoding : str, optional
            How the file's bytes are decoded: ``"utf-8"`` (default),
            ``"ascii"``, ``"latin-1"`` or ``"cp1252"``, under any name
            :mod:`codecs` knows them by.

        Returns
        -------
        list
            If ``pattern`` has no capturing groups, a list of match
            strings. With one group, a list of that group's text, as
            :func:`re.findall` returns. With more, a list of tuples of
            the groups. A group that did not participate is ``None``.

        Raises
        ------
        ValueError
            If ``max_span_lines`` is not ``>= 1``, if ``pattern`` is
            invalid, or if ``flags`` contains :data:`re.LOCALE`.
        OSError
            If the file cannot be opened or read.
        """
        encoding = _validate_scan_args(max_span_lines, threads, max_memory, errors, encoding)
        _check_flags(flags)
        return _findall(
            pattern,
            file_path,
            flags,
            max_span_lines=max_span_lines,
            threads=threads,
            max_memory=max_memory,
            errors=errors,
            encoding=encoding,
        )

    @staticmethod
    def finditer(
        pattern: str,
        file_path: _PathLike,
        flags: int = 0,
        *,
        max_span_lines: Optional[int] = None,
        threads: int = 1,
        max_memory: Optional[int] = None,
        errors: str = "strict",
        encoding: str = "utf-8",
    ) -> Iterator[Match]:
        """
        Iterate lazily over all non-overlapping matches in the file.

        Parameters
        ----------
        pattern : str
            The regex pattern to search for.
        file_path : str or os.PathLike
            Path to the file.
        flags : int, optional
            Bitwise OR of :mod:`re` flags. Defaults to ``0``.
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
            What to do with bytes that cannot be decoded: raise
            :class:`OSError` (default) or read each invalid sequence as
            U+FFFD.
        encoding : str, optional
            How the file's bytes are decoded: ``"utf-8"`` (default),
            ``"ascii"``, ``"latin-1"`` or ``"cp1252"``, under any name
            :mod:`codecs` knows them by.

        Returns
        -------
        Iterator of Match
            Yields :class:`Match` objects lazily. The underlying file is
            closed when the iterator is exhausted or garbage collected.

        Raises
        ------
        ValueError
            If ``max_span_lines`` is not ``>= 1``, if ``pattern`` is
            invalid, or if ``flags`` contains :data:`re.LOCALE`.
        OSError
            If the file cannot be opened.

        Examples
        --------
        >>> from file_re import file_re
        >>> for m in file_re.finditer(r"\\bERROR\\b", "server.log", max_span_lines=1):
        ...     print(m.span(), m.group())
        """
        encoding = _validate_scan_args(max_span_lines, threads, max_memory, errors, encoding)
        _check_flags(flags)
        return _finditer(
            pattern,
            file_path,
            flags,
            max_span_lines=max_span_lines,
            threads=threads,
            max_memory=max_memory,
            errors=errors,
            encoding=encoding,
        )

    @staticmethod
    def scan(
        file_path: _PathLike,
        patterns: Mapping[str, Union[str, Pattern]],
        flags: int = 0,
        *,
        max_span_lines: Optional[int] = None,
        threads: int = 1,
        max_memory: Optional[int] = None,
        errors: str = "strict",
        encoding: str = "utf-8",
    ) -> Iterator[Tuple[str, Match]]:
        """
        Scan the file once for several named patterns.

        Every pattern is matched independently, exactly as
        :meth:`finditer` would match it, but the file is read and decoded
        only once. Matches of different patterns may overlap.

        Parameters
        ----------
        file_path : str or os.PathLike
            Path to the file.
        patterns : mapping of name to (str or Pattern)
            The patterns to look for. Strings are compiled with ``flags``;
            :class:`Pattern` objects keep the flags they were compiled
            with.
        flags : int, optional
            Bitwise OR of :mod:`re` flags applied to the patterns given as
            strings. Defaults to ``0``.
        max_span_lines : int or None, optional
            See :meth:`search`.
        threads : int, optional
            Threads used to search the file; ``0`` means one per CPU.
            When the file is read in blocks they are split between the
            threads; a file read whole has its patterns split instead.
            Defaults to ``1``.
        max_memory : int or None, optional
            Soft limit, in bytes, on the file text held in memory at once
            when it is read in blocks, shared between the threads.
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
        Iterator of (name, Match)
            Pairs in file order: sorted by the start of the match, and by
            the order of ``patterns`` when two matches start at the same
            position.

        Raises
        ------
        ValueError
            If ``patterns`` is empty, a pattern is invalid, or an argument
            is out of range.
        OSError
            If the file cannot be opened.

        Examples
        --------
        >>> from file_re import file_re
        >>> patterns = {"err": r"ERROR: (\\w+)", "txn": r"BEGIN TXN id=(\\d+)"}
        >>> for name, m in file_re.scan("server.log", patterns, max_span_lines=1):
        ...     print(name, m.span(), m.group(1))
        """
        encoding = _validate_scan_args(max_span_lines, threads, max_memory, errors, encoding)
        _check_flags(flags)
        names = []
        compiled = []
        for name, pattern in patterns.items():
            names.append(name)
            if isinstance(pattern, Pattern):
                compiled.append(pattern._rust_pattern)
            else:
                compiled.append(_RustPattern.cached(pattern, flags))
        if not names:
            raise ValueError("patterns must not be empty")
        return _scan(
            file_path,
            names,
            compiled,
            max_span_lines=max_span_lines,
            threads=threads,
            max_memory=max_memory,
            errors=errors,
            encoding=encoding,
        )

    @staticmethod
    def compile(pattern: str, flags: int = 0) -> Pattern:
        """
        Compile a regex pattern into a reusable :class:`Pattern` object.

        Parameters
        ----------
        pattern : str
            The regex source string.
        flags : int, optional
            Bitwise OR of :mod:`re` flags. Defaults to ``0``.

        Returns
        -------
        Pattern
            A compiled pattern that exposes ``search``, ``match``,
            ``findall``, and ``finditer`` methods.

        Raises
        ------
        ValueError
            If ``pattern`` is invalid, or if ``flags`` contains
            :data:`re.LOCALE`.
        """
        _check_flags(flags)
        return Pattern(pattern, flags)
