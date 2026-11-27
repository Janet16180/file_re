Flags
=====

``file_re`` accepts the same flag bitmask as :mod:`re`. Every entry
point that takes a ``flags`` keyword forwards it to the underlying Rust
regex engine after translation. Because ``file_re`` uses the Rust
``regex`` crate, a few flags behave differently than they do in CPython
``re`` and are documented here.

Supported flags
---------------

.. list-table::
   :header-rows: 1
   :widths: 20 30 50

   * - Python flag
     - Rust handling
     - Notes
   * - :data:`re.IGNORECASE` (``re.I``)
     - ``case_insensitive(true)``
     - Full parity with :mod:`re`.
   * - :data:`re.MULTILINE` (``re.M``)
     - ``multi_line(true)``
     - ``^`` and ``$`` match at line boundaries.
   * - :data:`re.DOTALL` (``re.S``)
     - ``dot_matches_new_line(true)``
     - ``.`` matches ``\n``.
   * - :data:`re.VERBOSE` (``re.X``)
     - ``ignore_whitespace(true)``
     - Full parity with :mod:`re`.
   * - :data:`re.UNICODE` (``re.U``)
     - Default-on; no-op.
     - Unicode character classes are always on in Rust's ``regex``.
   * - :data:`re.ASCII` (``re.A``)
     - The escapes it affects are rewritten.
     - As in :mod:`re`, with two differences; see below.
   * - :data:`re.DEBUG`
     - Ignored; emits :class:`UserWarning`.
     - Rust ``regex`` has no equivalent debug output.
   * - :data:`re.LOCALE` (``re.L``)
     - Raises :class:`ValueError`.
     - No Rust equivalent; :mod:`re` itself discourages this flag.

Flags combine the same way as in :mod:`re`:

.. code-block:: python

   import re
   from file_re import file_re

   match = file_re.search(
       r"^error:.*$",
       "server.log",
       flags=re.IGNORECASE | re.MULTILINE,
   )

Rust-vs-Python divergences
--------------------------

``re.ASCII``
~~~~~~~~~~~~

:data:`re.ASCII` means what it means in :mod:`re`: ``\w``, ``\W``,
``\d``, ``\D``, ``\s``, ``\S`` and ``\b`` go by ASCII only, also inside
a character class such as ``[\w-]``. Everything else is
unaffected: ``.``, literals and other classes still match any Unicode
character.

.. code-block:: python

   import re
   from file_re import file_re

   # File: "naïve café\n"
   file_re.findall(r"\w+", path)                  # ['naïve', 'café']
   file_re.findall(r"\w+", path, flags=re.ASCII)  # ['na', 've', 'caf']
   file_re.findall(r"caf.", path, flags=re.ASCII)  # ['café']

The Rust ``regex`` crate can only switch Unicode off for a whole
pattern, which would make ``.`` match single bytes, so ``file_re``
instead writes the affected escapes out before compiling: ``\w`` becomes
``[a-zA-Z0-9_]``, ``\b`` an ASCII word boundary, and so on.
``Pattern.pattern`` is still the pattern as you wrote it. A group written
``(?u:...)`` keeps Unicode classes inside it, as in :mod:`re`. Python's
inline form of the flag, ``(?a)``, is not understood by the Rust parser;
pass ``flags=re.ASCII`` instead.

Two differences remain.

``\B`` is not supported together with :data:`re.ASCII` and raises
:class:`ValueError`: the Rust engine has no ASCII "not a word boundary"
for patterns that match whole characters. Drop the flag, or write the
pattern without ``\B``. Without the flag ``\B`` works as usual.

Together with :data:`re.IGNORECASE`, Python
ignores case for ASCII letters only: ``é`` does not match ``É``.
``file_re`` keeps ignoring case for all letters, so there ``é`` matches
``É``, ``k`` matches ``K`` (the Kelvin sign) and ``s`` matches ``ſ``.

``re.LOCALE``
~~~~~~~~~~~~~

CPython implements :data:`re.LOCALE` by consulting the current C locale
at match time for byte patterns. Rust's ``regex`` has no locale
concept and ``file_re`` does not attempt to emulate one. Passing
:data:`re.LOCALE` raises :class:`ValueError`:

.. code-block:: python

   import re
   from file_re import file_re

   file_re.search(r"\w+", "data.txt", flags=re.LOCALE)
   # ValueError: re.LOCALE is not supported by file_re.

If you have existing :mod:`re` code that uses :data:`re.LOCALE`, note
that :mod:`re` itself deprecated the flag for ``str`` patterns in
Python 3.6. The usual migration is to drop the flag and rely on the
default Unicode semantics.

``re.DEBUG``
~~~~~~~~~~~~

The Rust ``regex`` crate does not have an equivalent of :mod:`re`'s
debug print. ``file_re`` ignores :data:`re.DEBUG` and emits a
:class:`UserWarning` so the loss of behavior is visible:

.. code-block:: text

   UserWarning: re.DEBUG is not supported by file_re and is ignored.

Inline directives
-----------------

Inline flags such as ``(?i)``, ``(?m)``, ``(?s)``, and ``(?x)`` are
handled by the Rust ``regex`` crate directly and are always supported
regardless of the ``flags`` keyword. The underlying compiler uses
``RegexBuilder``, so keyword flags and inline directives compose
predictably.

``$`` without ``re.MULTILINE``
------------------------------

Without :data:`re.MULTILINE`, ``$`` matches only at the very end of the
file. :mod:`re` also lets it match just before a final newline, so
``re.search(r"end$", "the end\n")`` finds a match where ``file_re`` on a
file with the same content does not. Use ``\n?$``, or
:data:`re.MULTILINE`, if the file may end with a newline.

This holds in every ``max_span_lines`` mode: the end of a line or of the
window is not the end of the file.
