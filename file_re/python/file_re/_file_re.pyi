import os
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

_Path = Union[str, "os.PathLike[str]"]
_Group = Union[int, str]

class Match:
    def group(self, *groups: _Group) -> Any: ...
    def __getitem__(self, group: _Group) -> Optional[str]: ...
    def groups(self, default: Any = None) -> Tuple[Any, ...]: ...
    def groupdict(self, default: Any = None) -> Dict[str, Any]: ...
    def start(self, group: _Group = 0) -> int: ...
    def end(self, group: _Group = 0) -> int: ...
    def span(self, group: _Group = 0) -> Tuple[int, int]: ...
    @property
    def lineno(self) -> int: ...
    @property
    def line(self) -> str: ...
    def byte_start(self) -> int: ...
    def byte_end(self) -> int: ...
    def byte_span(self) -> Tuple[int, int]: ...

class MatchIter(Iterator[Match]):
    def __iter__(self) -> "MatchIter": ...
    def __next__(self) -> Match: ...

class ScanIter(Iterator[Tuple[Any, Match]]):
    def __iter__(self) -> "ScanIter": ...
    def __next__(self) -> Tuple[Any, Match]: ...

class Pattern:
    @property
    def pattern(self) -> str: ...
    @property
    def flags(self) -> int: ...
    def __init__(self, pattern: str, flags: int = 0) -> None: ...
    @staticmethod
    def cached(pattern: str, flags: int = 0) -> "Pattern": ...
    def search(
        self,
        file_path: _Path,
        max_span_lines: Optional[int] = None,
        *,
        errors: str = "strict",
        encoding: str = "utf-8",
    ) -> Optional[Match]: ...
    def match(
        self,
        file_path: _Path,
        max_span_lines: Optional[int] = None,
        *,
        errors: str = "strict",
        encoding: str = "utf-8",
    ) -> Optional[Match]: ...
    def findall(
        self,
        file_path: _Path,
        max_span_lines: Optional[int] = None,
        *,
        threads: int = 1,
        max_memory: Optional[int] = None,
        errors: str = "strict",
        encoding: str = "utf-8",
    ) -> List[Any]: ...
    def finditer(
        self,
        file_path: _Path,
        max_span_lines: Optional[int] = None,
        *,
        threads: int = 1,
        max_memory: Optional[int] = None,
        errors: str = "strict",
        encoding: str = "utf-8",
    ) -> MatchIter: ...

def _search(
    regex: str,
    file_path: _Path,
    flags: int = 0,
    *,
    max_span_lines: Optional[int] = None,
    errors: str = "strict",
    encoding: str = "utf-8",
) -> Optional[Match]: ...
def _match(
    regex: str,
    file_path: _Path,
    flags: int = 0,
    *,
    max_span_lines: Optional[int] = None,
    errors: str = "strict",
    encoding: str = "utf-8",
) -> Optional[Match]: ...
def _findall(
    regex: str,
    file_path: _Path,
    flags: int = 0,
    *,
    max_span_lines: Optional[int] = None,
    threads: int = 1,
    max_memory: Optional[int] = None,
    errors: str = "strict",
    encoding: str = "utf-8",
) -> List[Any]: ...
def _finditer(
    regex: str,
    file_path: _Path,
    flags: int = 0,
    *,
    max_span_lines: Optional[int] = None,
    threads: int = 1,
    max_memory: Optional[int] = None,
    errors: str = "strict",
    encoding: str = "utf-8",
) -> MatchIter: ...
def _scan(
    file_path: _Path,
    names: Sequence[Any],
    patterns: Sequence[Pattern],
    *,
    max_span_lines: Optional[int] = None,
    threads: int = 1,
    max_memory: Optional[int] = None,
    errors: str = "strict",
    encoding: str = "utf-8",
) -> ScanIter: ...
def _set_block_size(size: int) -> int: ...
def _set_block_adapt(adapt: bool) -> bool: ...
def _set_worker_fault(chunk: Optional[int] = None) -> None: ...
def _effective_span_lines(
    regex: str, flags: int = 0, max_span_lines: Optional[int] = None
) -> Optional[int]: ...
