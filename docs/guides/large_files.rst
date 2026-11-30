Large files and ``max_span_lines``
==================================

``file_re`` is designed around a single dial for memory usage:
``max_span_lines``. The rest of the API is deliberately identical to
:mod:`re`, so the only choice you need to make is how wide a match can
reasonably span.

The three modes
---------------

``max_span_lines=None`` (default)
    A match may span the whole file, as with :mod:`re`. If the pattern
    itself limits how many lines a match can touch (it cannot consume a
    ``\n``, or only a bounded number of them), ``file_re`` works that
    limit out and scans as if you had passed it as ``max_span_lines``;
    the result is the same and the file is read in blocks. Otherwise the
    whole file is read into memory and scanned as one string, and memory
    cost is proportional to the file size.

``max_span_lines=1``
    The file is streamed in blocks. A match cannot cross a ``\n``.
    Memory cost is one read block (256 KiB) or the longest line,
    whichever is larger, per thread. This is the fastest path for big files when
    the pattern is single-line.

``max_span_lines=N`` (``N > 1``)
    The file is streamed in blocks. A match that starts on line ``L``
    may extend up to, but not including, the line terminator of line
    ``L + N - 1``. Memory cost is one read block or about ``2N`` lines,
    whichever is larger, per thread. This is the recommended path for
    multi-GB log files where individual events span a known, bounded
    number of lines.

The modes only differ in how far a match may reach. Everything else is
the same in all three: anchors such as ``^``, ``$`` and ``\A`` refer to
the real start and end of the file (or of each line with
:data:`re.MULTILINE`), ``\r\n`` is read as ``\n``, and offsets are
character offsets into the whole file. The cost of a scan does not grow
with ``N``.

Memory trade-offs
-----------------

Consider a 50 GB log where events are typically 3-5 lines long.

- ``None`` would require ~50 GB of RAM if the pattern can span any
  number of lines (``\s+``, ``[^x]+``, ``.*`` with :data:`re.DOTALL`).
- ``1`` is cheap but will miss any event whose record crosses a newline.
- ``5`` keeps memory flat at a few kilobytes and captures the multi-line
  events correctly.

The choice is entirely about the pattern, not the file:

.. code-block:: python

   from file_re import file_re

   # Single-line pattern: go as tight as possible.
   for m in file_re.finditer(r"\bERROR\b", "huge.log", max_span_lines=1):
       handle(m)

   # Multi-line event that is known to span at most 5 lines.
   pattern = r"BEGIN TXN\n(?:.*\n){0,3}END TXN"
   for m in file_re.finditer(pattern, "huge.log", max_span_lines=5):
       handle(m)

Behavior when a match would exceed the window
---------------------------------------------

A match is limited to the ``N`` lines that begin with the line it starts
on. If the pattern can match within those lines, that match is reported,
even when a longer one would exist with a wider window; if it cannot,
nothing is reported for that starting point. If you suspect events can
span more lines than you expect, measure the worst case before sizing
the window.

Very wide windows
-----------------

``max_span_lines`` is meant for the few lines an event spans. It also
works with thousands of lines, with two costs that small windows do not
have.

**Memory.** A scan holds one block of the file per thread. A block is
256 KiB by default, and it always includes the lines of one window, so
the window does not matter until it is larger than that. From there on
the blocks grow to about twice the size of the window. With lines of 100
bytes:

.. list-table::
   :header-rows: 1
   :widths: 30 35 35

   * - ``max_span_lines``
     - Window
     - Block, per thread
   * - 1 to about 1,000
     - up to 100 KB
     - 256 KiB
   * - 20,000
     - 2 MB
     - about 4 MB
   * - 1,000,000
     - 100 MB
     - about 200 MB

``max_memory`` cannot push a block below what the window needs. A window
close to the size of the file costs about what ``max_span_lines=None``
costs, so use that instead.

**Patterns that start often and rarely finish.** A match is searched for
from each place the pattern can start, and a search that fails has to
read to the end of its window before giving up. With a small window that
is a few lines. With a wide one it is the whole window, for every
starting place:

.. code-block:: python

   # "step" occurs on most lines; "END" almost never follows within
   # 20,000 lines. Every occurrence of "step" costs a 20,000-line scan.
   file_re.findall(r"(?s)step \w+$.*END", path, re.M, max_span_lines=20000)

On a 39 MB log this pattern takes about 2 seconds, where one that finds
its ``END`` nearby, such as ``(?s)BEGIN.*?END``, takes about 0.1 seconds
with the same window. The time grows with the number of starting places
times the width of the window. To avoid it:

- Size the window to the event, not to a safe upper bound.
- Start the pattern with the rarer end of the event: something that
  occurs once per event rather than once per line.
- If the two ends really can be far apart, find them separately with
  :func:`file_re.scan` and pair them up in Python. Each is then a
  single-line pattern.

Search returns the first match
------------------------------

In windowed mode, :meth:`~file_re.core.file_re_cls.search` returns the
first match the scanner encounters as the window slides forward. This
matches the semantics of :func:`re.search` against the full concatenated
text. If you need the longest match, iterate and pick it yourself:

.. code-block:: python

   from file_re import file_re

   longest = max(
       file_re.finditer(r"(hi\n)+", "logs.txt", max_span_lines=10),
       key=lambda m: m.end() - m.start(),
       default=None,
   )

.. note::

   This is a breaking change from ``file_re`` 1.x, which attempted to
   return a "longer" match by continuing to scan after the first hit.
   See :doc:`migration_1_to_2` for details.

Several patterns in one pass
----------------------------

When you are looking for more than one thing, :func:`file_re.scan` reads
the file once for all of them:

.. code-block:: python

   from file_re import file_re

   patterns = {
       "error": r"ERROR: (\w+) failed code=(\d+)",
       "txn": r"BEGIN TXN id=(\d+)\n(?:.*\n){0,3}END TXN",
       "slow": r"took (\d{4,})ms",
   }
   for name, m in file_re.scan("huge.log", patterns, max_span_lines=5):
       handle(name, m)

Every pattern is matched independently, exactly as
:func:`~file_re.finditer` would match it on its own, so matches of
different patterns may overlap. Pairs come out ordered by where the match
starts; patterns that match at the same position come out in the order of
the mapping. The values can be strings or compiled
:class:`~file_re.Pattern` objects, which keep their own flags.

Threads
-------

``scan``, ``findall`` and ``finditer`` accept ``threads=``. The default
is ``1``; ``0`` means one thread per CPU. The result is the same for any
value.

.. code-block:: python

   hits = file_re.findall(pattern, "huge.log", max_span_lines=1, threads=8)

What the threads are spread over depends on the mode:

- With ``max_span_lines`` set, the file is cut into blocks and the blocks
  are searched in parallel. For a plain file each thread also reads its
  own blocks, so both IO and matching scale. A compressed file has to be
  decoded front to back by one thread, which then limits the speed-up to
  the share of time spent matching.
- With ``max_span_lines=None`` and a pattern that can span any number
  of lines, the file is one block. ``scan`` searches its patterns in
  parallel; a single pattern runs on one thread. Patterns with a bounded
  span are scanned in blocks, as above, even without ``max_span_lines``.

Threads are started for the duration of a batch of blocks and stopped
again, so an iterator you stop consuming holds no threads. The GIL is
released while they run.

``max_memory``
~~~~~~~~~~~~~~

``max_memory=`` is a soft limit, in bytes, on the file text a threaded
scan holds at once when the file is read in blocks. It is divided between
the threads: blocks are at most ``max_memory / threads`` bytes (but not
smaller than 64 KiB, nor larger than the default 256 KiB), and a batch
holds at most ``max_memory`` bytes of blocks. The limit is soft because a
block always extends to the end of its last line plus ``max_span_lines -
1`` lines, and because the matches themselves are not counted. When those
extra lines are longer than a block, blocks are made as long as they are:
shorter ones would only make every thread read the same text again and
again.

Multiprocessing over many files
-------------------------------

Threads parallelise the scan of one file. For many files, or for
compressed files where decoding is the bottleneck, fan out across a pool
of processes instead. Each worker holds a bounded window (for example
``max_span_lines=5``) so total resident memory stays flat no matter how
large the files are.

.. code-block:: python

   from concurrent.futures import ProcessPoolExecutor
   from pathlib import Path

   from file_re import file_re

   PATTERN = r"BEGIN TXN\n(?:.*\n){0,3}END TXN"

   def count_matches(shard: Path) -> int:
       total = 0
       for _ in file_re.finditer(PATTERN, shard, max_span_lines=5):
           total += 1
       return total

   def run(shards: list[Path]) -> int:
       with ProcessPoolExecutor(max_workers=16) as pool:
           return sum(pool.map(count_matches, shards))

   if __name__ == "__main__":
       shards = sorted(Path("/var/log/app").glob("*.log.gz"))
       print(run(shards))

A few notes on this pattern:

- Shard at natural file boundaries (per-hour logs, per-host logs,
  rotated files).
- ``file_re`` releases the GIL while reading and matching, so a thread
  pool also works.
- Patterns that start with, or contain, a literal string get the best
  throughput: the file is searched for the string with SIMD substring
  search and the regex only runs near the candidates. A pattern such as
  ``\w+\s+\d+``, with no fixed string in it, has to run over every byte.

Compressed files
----------------

All three modes work transparently on ``.gz``, ``.xz``, ``.zst`` and
``.bz2`` files, chosen by extension. Decompression is sequential, so for
compressed logs the multiprocessing pattern above scales better than
``threads``.

Files made of several compressed streams one after the other are read to
the end.

Bytes after the compressed data
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A ``.gz`` or ``.bz2`` file sometimes carries bytes after its last
compressed stream that are not compressed data: zero padding added by a
backup or tape tool, or stray bytes left by a writer that was
interrupted. ``file_re`` reads everything up to that point and ignores
the rest, without an error:

.. code-block:: python

   # log.gz = a gzip stream followed by 512 zero bytes
   file_re.findall(r"ERROR", "log.gz")     # the matches in the stream

This is what the ``gzip`` and ``bzip2`` command-line tools do
(``gzip -d`` prints *trailing garbage ignored*) and what 2.x did.
Python's :mod:`gzip` module is stricter: it accepts zero padding but
raises :class:`gzip.BadGzipFile` for other bytes.

What is ignored and what is an error:

- Zero bytes after a stream, or between two streams, are skipped.
- Other bytes that are not the start of a new stream end the file
  quietly. Everything before them has been read.
- A stream that starts properly but is damaged or cut short raises
  :class:`OSError`.

The consequence to be aware of: in a file made of several streams, if
the *header* of a later stream is corrupted, that stream and everything
after it are treated as stray bytes, so the scan ends early and reports
nothing. If a silently shortened result would be a problem, check the
file first with ``gzip -t`` or ``bzip2 -t``. ``gzip -t`` reports stray
bytes as a warning (*trailing garbage ignored*, exit status 2) and says
nothing about zero padding.

Whole lines and line numbers
----------------------------

Every match knows the line it is on, so a pattern does not have to
match the whole line to give you the whole line:

.. code-block:: python

   for m in file_re.finditer(r"timeout after \d+ms", "huge.log", max_span_lines=1):
       print(m.lineno, m.line)

``m.lineno`` is the number of the line the match starts on, counting
from 1. ``m.line`` is the text from the start of that line to the end of
the line the match ends on, without the final line terminator; for a
match within one line that is simply the line. Lines end with ``\n``
(``\r\n`` is read as ``\n``); a ``\r`` on its own does not end a line.
Two details: a match that ends with a line terminator ends on the line
the terminator belongs to, not on the next one, and an empty match is on
the line at its position, so an empty match at the end of a file that
ends with ``\n`` is on an empty last line.

This is also the faster way to write it. ``^.*timeout.*$`` makes the
regex engine walk every line that has the word in it from its start;
``timeout`` alone is found by a substring search, and the line comes for
free. A match keeps a copy of its line, not of the block it was found
in, and matches on the same line share the copy.

Byte offsets
------------

``start()``, ``end()`` and ``span()`` count characters of the decoded
text, as in :mod:`re`. To find a match again in the file itself, use
``byte_start()``, ``byte_end()`` and ``byte_span()``: offsets into the
file's bytes as they are stored.

.. code-block:: python

   m = file_re.search(r"checkpoint \d+", "huge.log", max_span_lines=1)
   with open("huge.log", "rb") as f:
       f.seek(m.byte_start())
       data = f.read(m.byte_end() - m.byte_start())   # b"checkpoint 17"

They count everything that reading leaves out or changes: the ``\r`` of
every ``\r\n``, the bytes of multi-byte characters, and with
``errors="replace"`` the invalid bytes behind each U+FFFD. A ``\n`` that
was read from ``\r\n`` starts at the ``\r``. For a compressed file the
offsets refer to the decompressed data, which cannot be seeked in
directly.

Interrupting a scan
-------------------

Ctrl-C works during a scan. :class:`KeyboardInterrupt` is raised between
two blocks, so within a fraction of a second whatever the size of the
file, and an iterator that was interrupted can be asked for more matches
afterwards. The exception is a file that is read whole
(``max_span_lines=None`` with a pattern that can span any number of
lines): reading it, and a single search through it that finds nothing
for a long stretch, cannot be interrupted part-way.

Errors
------

A file that cannot be opened or read raises what :func:`open` would:
:class:`FileNotFoundError`, :class:`PermissionError` and the other
subclasses of :class:`OSError`, with ``errno`` and ``filename`` set.
Damaged compressed data and invalid UTF-8 (below) raise a plain
:class:`OSError`. An iterator raises the error when it reaches the place
in the file, after the matches before it, and is finished afterwards.

Pipes and files that are still being written
--------------------------------------------

file_re reads a file to its end. A named pipe (FIFO), ``/dev/stdin`` or
process substitution such as ``<(zcat a.gz b.gz)`` works as long as the
program writing to it finishes, because the scan ends when the writer
closes the pipe.

Following a source that keeps running is not supported: a pipe whose
writer stays open, or a log that is still growing (``tail -f``). file_re
reads in blocks of 256 KiB and does not search a block until it is full
or the input has ended, so a matching line can wait until enough text
arrives after it, or until the writer exits. To watch live output, read
it line by line with :mod:`re`::

   import re

   pattern = re.compile(r"ERROR: (\w+)")
   with open("/tmp/live.fifo", encoding="utf-8") as stream:
       for line in stream:
           if m := pattern.search(line):
               print(m.group(1))

Encodings and files that are not valid UTF-8
--------------------------------------------

Files are read as UTF-8 unless you pass ``encoding=``. Four encodings
are supported: ``"utf-8"``, ``"ascii"``, ``"latin-1"`` (ISO 8859-1) and
``"cp1252"`` (Windows-1252), under any of the names :mod:`codecs` knows
them by. The text you match against is what
``bytes.decode(encoding, errors)`` would give.

.. code-block:: python

   file_re.findall(r"Größe: (\d+)", "legacy.log", encoding="cp1252")

Anything else raises :class:`ValueError`. In particular UTF-16 and
UTF-32 are not supported, and neither is ``utf-8-sig``: a UTF-8 file
that starts with a byte order mark is read as UTF-8 and the mark is the
first character of the text (``\ufeff``).

By default a byte sequence that cannot be decoded raises
:class:`OSError` when the scan reaches it: invalid UTF-8, a byte above
127 with ``"ascii"``, or one of the five bytes Windows-1252 leaves
undefined. ``"latin-1"`` defines every byte, so it never fails. Pass
``errors="replace"`` to read each invalid sequence as U+FFFD instead, as
``open(path, errors="replace")`` does. Character offsets then refer to
the decoded text; the byte offsets still point at the original bytes.

The message says where the first such byte is, as a byte offset (counted
like :meth:`Match.byte_start`, so in the decompressed data for a
compressed file) and a line number::

   OSError: invalid UTF-8 at byte 400000 (line 100001)

so ``sed -n 100001p app.log`` shows the line.

What comes before the error does not depend on how the file is read in
blocks or on ``threads``:

- ``finditer`` and ``scan`` yield every match that cannot depend on the
  bad line, then raise. With one-line matches (``max_span_lines=1``, or
  any pattern that cannot cross a line end) that is every match on the
  lines before it. With a window of ``n`` lines, a match that starts on
  one of the ``n - 1`` lines just before the bad line is left out, since
  its window reaches the bad line and the match could have run into it.
  For example, ``a(?:\nb)?`` on ``"a\n"`` followed by a bad line yields
  nothing: had the bad line been ``b``, the match would have been
  ``"a\nb"``.
- ``search`` returns the first of those matches, and raises only if there
  is none. ``match`` returns its result if the start of the file is
  decided before the bad line, and raises otherwise.
- ``findall`` raises: it returns all matches or none.
- A file read whole (a pattern that can span any number of lines with
  ``max_span_lines=None``) decides nothing before the whole file is
  read, so the error comes before any match.
