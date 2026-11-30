Migrating from 2.x to 3.0
=========================

3.0 replaces the streaming engine. Instead of reading one line at a time
and re-scanning a sliding window, ``file_re`` now reads the file in large
blocks and searches each block in place, on several threads if asked to.
Existing calls keep working; this guide lists the results that can differ
from 2.x and then what is new.

Window mode no longer cuts matches short
----------------------------------------

2.x reported a match as soon as the window first contained it, before the
following lines had been read. A greedy multi-line pattern could therefore
come back truncated:

.. code-block:: python

   # File: "BEGIN\nx\ny\nEND\n"
   file_re.search(r"BEGIN(?:\n.*){0,3}", path, max_span_lines=5)
   # 2.x: 'BEGIN'
   # 3.0: 'BEGIN\nx\ny\nEND'

3.0 decides a match only once every line it could reach has been read.
The rule is now exact: a match that starts on line ``L`` may extend up to,
but not including, the line terminator of line ``L + max_span_lines - 1``.

Anchors refer to the file, not to the window
--------------------------------------------

In 2.x streaming modes, ``^`` and ``\A`` matched at the start of every
line or window and ``$`` matched at the end of every line, even without
:data:`re.MULTILINE`. In 3.0 they mean the same thing in every mode:
without :data:`re.MULTILINE`, ``^`` and ``\A`` match only at the start of
the file and ``$`` only at its end.

If you relied on the old behavior, add the flag:

.. code-block:: python

   # 2.x
   file_re.findall(r"^ERROR.*$", path, max_span_lines=1)

   # 3.0
   file_re.findall(r"^ERROR.*$", path, flags=re.MULTILINE, max_span_lines=1)

``\r\n`` is read as ``\n`` in every mode
----------------------------------------

2.x stripped ``\r\n`` in streaming modes but not in whole-file mode (on
Linux and macOS), so the same match had different offsets depending on
``max_span_lines``. 3.0 always reads ``\r\n`` as ``\n``, like Python's
text mode does. Offsets now agree across modes and with
``re.search(pattern, open(path).read())``.

A pattern that matches ``\r`` explicitly will no longer find it before a
newline. A lone ``\r`` that is not followed by ``\n`` is left alone.

Empty matches
-------------

``findall`` and ``finditer`` now follow the same rule in every mode: an
empty match is allowed directly after a non-empty one, and the scan
resumes one character after an empty match. 2.x could report the same
empty match twice in window mode, and its whole-file ``findall`` skipped
an empty match that touched the previous match.

Concatenated gzip members
-------------------------

``.gz`` files made of several concatenated members (for example logs
that were compressed and appended) are now read to the end. 2.x stopped
after the first member.

Reading on to further members raises the question of what to do with
bytes after the last one that are not a member at all. That is unchanged
in effect, and described in :doc:`large_files`: zero padding
(as tape archives and block devices add) and any other bytes that are
not the start of a gzip member are ignored, as ``gzip -d`` ignores them.
Zero padding between two members is skipped. A member that starts
properly and is damaged or cut short raises :class:`OSError`; in 2.x
that was only true of the first member, since the rest was never read.

Missing and unreadable files raise the specific exception
---------------------------------------------------------

2.x raised a bare :class:`OSError` with only a message for every
failure. 3.0 raises what :func:`open` raises: :class:`FileNotFoundError`,
:class:`PermissionError`, :class:`IsADirectoryError` and so on, with
``errno``, ``strerror`` and ``filename`` set. They are all subclasses of
:class:`OSError`, so ``except OSError`` keeps working, but the message
is now Python's (``[Errno 2] No such file or directory: 'app.log'``)
rather than the operating system's alone, and code that compared the
text of the message has to change.

Errors in the data itself (bytes that are not valid UTF-8, a damaged
compressed stream) are still a plain :class:`OSError` with a message and
no ``errno``. For text that cannot be decoded the message changed from
``stream did not contain valid UTF-8`` to one that says where the first
bad byte is: ``invalid UTF-8 at byte 400000 (line 100001)``.

``Match`` is implemented in Rust
--------------------------------

:class:`~file_re.Match` is now the object the Rust extension returns,
not a Python class wrapped around it. It builds its strings when you ask
for them, which is what makes iterating over many matches cheap.

- ``Match(...)`` can no longer be called from Python (it raises
  :class:`TypeError`), and a ``Match`` cannot be pickled or subclassed.
  ``file_re.Match`` and ``file_re.match.Match`` still name the type, so
  ``isinstance`` checks keep working.
- ``group()`` with an integer that is out of range, including a negative
  one, raises :class:`IndexError`. 2.x indexed the group list from the end
  for negative numbers. An unknown group name is still a
  :class:`KeyError`.
- ``group()`` with an argument that is neither an integer nor a string
  raises :class:`IndexError`; 2.x silently ignored it.
- ``groupdict()`` returns a new dict on every call.

New, all as in :class:`re.Match`: ``start()``, ``end()`` and ``span()``
accept a group, ``groups()`` and ``groupdict()`` accept a default, and
``m[group]`` is the same as ``m.group(group)``.

A ``Match`` keeps a copy of the line or lines it is on (they are what
``m.line`` returns), not the block of the file it was found in, so
holding on to matches costs memory in proportion to the lines they are
on. Matches on the same line share one copy. The exception is a batch of
matches whose lines make up more than half of their block (or of the
file, in whole-file mode): those share the block instead of copying
from it.

The default mode reads in blocks when the pattern allows it
-----------------------------------------------------------

``max_span_lines=None`` still means that a match may span the whole
file. But most patterns cannot: ``ERROR: (\w+)`` can never cross a line
end, and ``BEGIN\n(?:.*\n){0,3}END`` touches at most five lines. When
the pattern has such a bound (up to 256 lines), 3.0 scans as if you had
passed that ``max_span_lines`` yourself, because the matches are the
same. The file is then read in blocks instead of being loaded whole,
and ``threads`` and ``max_memory`` apply. For the same reason an
explicit ``max_span_lines`` that is wider than the pattern needs is
narrowed.

Matches, groups and offsets do not change. Two things you can observe:

- Memory use for these patterns no longer grows with the file.
- A file with invalid UTF-8 somewhere in the middle used to fail before
  any match was returned. Now ``search`` can return a match found before
  the bad bytes, and ``finditer`` yields the matches before them and then
  raises :class:`OSError`. ``findall`` still raises. The error ends the
  iteration: asking the iterator for more afterwards raises
  :class:`StopIteration`. See *Encodings and files that are not valid
  UTF-8* in :doc:`large_files` for exactly which matches come first.

Patterns with no bound, such as ``\s+``, ``[^x]+`` or anything with
:data:`re.DOTALL` and ``.*``, are scanned over the whole file as before.

``findall`` with one group returns strings
------------------------------------------

For a pattern with exactly one capture group, ``findall`` now returns a
list of that group's text, as :func:`re.findall` does. 2.x returned a
list of one-element tuples.

.. code-block:: python

   file_re.findall(r"id=(\d+)", path)
   # 2.x: [('17',), ('42',)]
   # 3.0: ['17', '42']

Code that unpacked the tuples (``for (ident,) in ...``) has to drop the
unpacking. To keep getting tuples whatever the number of groups, use
``[m.groups() for m in file_re.finditer(pattern, path)]``. As before, a
group that did not take part in the match is ``None`` (``re.findall``
gives ``""`` there).

``re.ASCII`` means what it means in Python
------------------------------------------

2.x switched Unicode off for the whole pattern, so with
:data:`re.ASCII` a ``.`` or ``[^a]`` could not be compiled at all
(*pattern can match invalid UTF-8*) and every class was ASCII-only. In
3.0 the flag does what it does in :mod:`re`: ``\w``, ``\W``, ``\d``,
``\D``, ``\s``, ``\S`` and ``\b`` go by ASCII, and everything else
keeps matching any character. Patterns that used to be rejected now
compile, and a pattern such as ``caf.`` with :data:`re.ASCII` now
matches ``café``. The :class:`UserWarning` that the flag used to emit
is gone. See :doc:`flags` for the two remaining differences: ``\B``
cannot be used together with the flag (as in 2.x, now with a message
that says so), and case-insensitive matching still covers non-ASCII
letters.

File paths
----------

Every function accepts any :class:`os.PathLike`, not only :class:`str`
and :class:`pathlib.Path`. Anything else now raises :class:`TypeError`
before the file is opened.

Line mode never sees the line terminator
----------------------------------------

With ``max_span_lines=1`` the pattern is compiled so that nothing in it
can consume ``\n``. The matches are the same as before; patterns such as
``[^ ]+`` or ``\s+``, which used to run across line ends and fall back to
a slow line-by-line search, now stay on the fast path.

New in 3.0
----------

``scan``: several patterns in one pass
    :func:`file_re.scan` takes a mapping of names to patterns and yields
    ``(name, match)`` pairs in file order. Each pattern is matched exactly
    as :func:`~file_re.finditer` would match it, but the file is read and
    decoded once.

    .. code-block:: python

       patterns = {"err": r"ERROR: (\w+)", "txn": r"BEGIN TXN id=(\d+)"}
       for name, m in file_re.scan("server.log", patterns, max_span_lines=5):
           ...

``threads`` and ``max_memory``
    ``scan``, ``findall`` and ``finditer`` take ``threads=`` (default
    ``1``; ``0`` means one per CPU) and a soft ``max_memory=`` in bytes.
    Results do not depend on either. See :doc:`large_files`.

``errors="replace"``
    Bytes that are not valid UTF-8 still raise :class:`OSError` by
    default. With ``errors="replace"`` each invalid sequence is read as
    U+FFFD, exactly as ``bytes.decode("utf-8", "replace")`` would, and
    offsets refer to the decoded text.

``.zst`` and ``.bz2``
    Zstandard and bzip2 files are decoded transparently, like ``.gz`` and
    ``.xz``. Multi-frame and multi-stream files are read to the end.
    Bytes after the last bzip2 stream are ignored, as for ``.gz``.

``encoding=``
    Every function takes ``encoding=``: ``"utf-8"`` (default),
    ``"ascii"``, ``"latin-1"`` or ``"cp1252"``, under any name
    :mod:`codecs` knows them by. The text is what
    ``bytes.decode(encoding, errors)`` gives. Other encodings, UTF-16
    and ``utf-8-sig`` among them, raise :class:`ValueError`.

``Match.lineno`` and ``Match.line``
    ``m.lineno`` is the number of the line the match starts on, counting
    from 1, and ``m.line`` is the whole text of the line or lines it
    touches. A pattern no longer has to be wrapped in ``^.*`` and ``.*$``
    to get at the line it matched on.

Byte offsets
    ``m.byte_start()``, ``m.byte_end()`` and ``m.byte_span()`` say where
    the match is in the bytes of the file (of the decompressed data, for
    a compressed file), so the place can be found again with ``seek``.
    ``start()``, ``end()`` and ``span()`` still count characters.

Ctrl-C
    A scan can be interrupted: :class:`KeyboardInterrupt` is raised
    between blocks, within a fraction of a second on a file of any size.
    An iterator that was interrupted can be asked for more matches
    afterwards. In 2.x a call only returned to Python when it was done.

Compile cache
    The module-level functions keep the patterns they compile (up to 512),
    as :mod:`re` does, so calling ``file_re.search(pattern, path)`` in a
    loop no longer recompiles the pattern each time.

Performance
-----------

- Streaming modes are several times faster, and for patterns that find
  their match the cost no longer grows with ``max_span_lines``. Two
  things do grow with a window of thousands of lines: the read blocks
  (to about twice the window, per thread) and the time for a pattern
  that can start in many places and rarely completes. Both are described
  under "Very wide windows" in :doc:`large_files`.
- ``finditer`` and ``search`` in whole-file mode no longer recount
  characters from the start of the file for every match.
- For large files, ``max_span_lines`` is now faster than whole-file mode
  as well as lighter, because the read buffer is reused.
- ``findall`` builds its result list directly and ``finditer`` no longer
  builds a string per group per match, so patterns with very many
  matches are two to five times faster than in 2.x.
- With ``threads``, plain files are read and searched in parallel.
- Patterns that begin with a literal string and have many matches skip
  two of the regex engine's three passes per match.
- ``.gz`` files are inflated by a faster decoder.
- Patterns that must contain a fixed string without starting with it,
  such as ``^.*ERROR.*$``, no longer run the regex over every byte when
  ``max_span_lines`` is set (or the pattern cannot span many lines): the
  string is searched for first and the pattern only runs on the lines
  around each occurrence.
- ``scan`` looks for the fixed strings of all its patterns in one pass
  and skips the parts of the file that contain none of them.
- A large set of fixed strings (more than 20) that mixes very short
  ones with long ones (``\*E`` next to ``Test Completed Successfully``)
  is searched for in two passes, one per kind, which is faster than one
  pass in which the short strings slow down the search for all of them.
- A threaded scan starts with a few blocks per thread and doubles that
  every batch, so an iterator that is abandoned after its first matches
  has read little of the file.
