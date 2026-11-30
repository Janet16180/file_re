Module-level functions
======================

.. currentmodule:: file_re

These module-level entry points mirror :mod:`re` and are thin adapters
around the Rust extension. Each accepts a :class:`str` or any
:class:`os.PathLike` as the file path and dispatches on
``max_span_lines``. They are also available directly on the package:
``file_re.search``, ``file_re.scan`` and so on.

.. autoclass:: file_re.core.file_re_cls
   :members: search, match, findall, finditer, scan, compile
   :no-show-inheritance:
