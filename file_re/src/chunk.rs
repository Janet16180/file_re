//! Cutting a byte stream into self-contained chunks of text.
//!
//! There are two ways to cut. [`RawReader`] reads a stream front to back and
//! cuts it at line boundaries; it is the only choice for compressed files
//! and the one used by single-threaded scans. [`RangeSource`] serves plain
//! files to several threads: the file is divided into byte ranges and
//! each thread reads the lines that *start* in its range, so nothing about
//! reading is sequential.
//!
//! Everything else that has to happen to a chunk (`\r\n` normalisation,
//! UTF-8 validation, character counting, searching) depends on that chunk
//! alone and is done by [`prepare`] and the scanner, on whichever thread
//! has the chunk.
//!
//! # Layout of a chunk
//!
//! ```text
//! | lead | core ............................ | overlap ........ |
//!        ^ core_start                        ^ core_end        ^ data.len()
//! ```
//!
//! * `lead` is the line terminator that precedes the chunk (absent in the
//!   first chunk), so `\b`, `^` and `\A` see what comes before the core.
//! * A chunk decides every match that *starts* in its core.
//! * `overlap` is the next `max_lines - 1` lines. They are the core of the
//!   following chunk too; here they only let a match that starts near the
//!   end of the core run to its full length.
//!
//! In whole-file mode there is a single chunk and no overlap.

use memchr::{memchr, memchr_iter, memrchr, memrchr_iter};
use std::fs::File;
use std::io::{self, Read};

/// Bytes cut from the file, not yet normalised or validated.
pub struct RawChunk {
    buf: Vec<u8>,
    /// The chunk is `buf[skip..len]`; the rest of the buffer is scratch.
    skip: usize,
    len: usize,
    /// Number of look-behind bytes at the start of the chunk (0 or 1).
    lead: usize,
    /// Where the core ends, as an offset into the chunk. `None` when the
    /// chunk runs to the end of the file.
    core_end: Option<usize>,
}

impl RawChunk {
    /// This chunk runs to the end of the file.
    pub fn last(&self) -> bool {
        self.core_end.is_none()
    }

    /// Bytes in the chunk.
    pub fn len(&self) -> usize {
        self.len - self.skip
    }
}

/// Normalised, valid UTF-8 text ready to be searched.
pub struct Chunk {
    buf: Vec<u8>,
    skip: usize,
    len: usize,
    pub core_start: usize,
    /// Match starts in `core_start..core_end` belong to this chunk. For the
    /// last chunk this is `data().len() + 1`, so an empty match at the very
    /// end of the file is included.
    pub core_end: usize,
    /// How much of the file the core is.
    pub core: Place,
    /// Where in the file `data()[core_start]` is. Filled in by the
    /// consumer, which sees the chunks in file order.
    pub base: Place,
    pub last: bool,
    /// Every byte is ASCII, so byte and character offsets coincide.
    pub ascii: bool,
    origin: Origin,
    /// Set when the chunk was cut short at text that cannot be decoded (see
    /// [`prepare`]). The scan has to end with an error after this chunk.
    pub undecodable: Option<Undecodable>,
}

/// Where the first byte that cannot be decoded is, relative to the start
/// of the core of the chunk it was found in.
#[derive(Clone, Copy, Debug)]
pub struct Undecodable {
    encoding: Encoding,
    /// Bytes of the file as stored.
    stored: usize,
    /// Line terminators.
    lines: usize,
}

impl Undecodable {
    /// The error to raise, given where the chunk's core is in the file.
    pub fn error(self, base: Place) -> io::Error {
        io::Error::new(
            io::ErrorKind::InvalidData,
            format!(
                "invalid {} at byte {} (line {})",
                self.encoding.name(),
                base.bytes.saturating_add(self.stored),
                base.lines.saturating_add(self.lines).saturating_add(1),
            ),
        )
    }
}

/// A position in the file, or the size of a part of it, in the three units
/// positions are reported in.
#[derive(Clone, Copy, Default)]
pub struct Place {
    /// Characters of the decoded text.
    pub chars: usize,
    /// Bytes of the file as it is stored (after decompression).
    pub bytes: usize,
    /// Line terminators.
    pub lines: usize,
}

impl Place {
    pub fn advance(&mut self, by: Place) {
        self.chars += by.chars;
        self.bytes += by.bytes;
        self.lines += by.lines;
    }
}

/// How the text of a chunk relates to the bytes it was read as.
///
/// Reading changes the text in two steps: the `\r` of every `\r\n` is
/// dropped, then the bytes are decoded. Most chunks come through both
/// unchanged, and then nothing is recorded.
#[derive(Default)]
struct Origin {
    /// Offsets, in the text after the first step, of the `\n` that lost its
    /// `\r`, in order.
    dropped: Vec<usize>,
    decoded: Decoded,
}

/// What decoding did to the bytes.
#[derive(Default)]
enum Decoded {
    /// Nothing: they were valid UTF-8.
    #[default]
    Unchanged,
    /// Invalid UTF-8 sequences were replaced. After each replacement: the
    /// offset in the text and the offset in the bytes that it continues
    /// from.
    Repaired(Vec<(usize, usize)>),
    /// Every byte became one character.
    ByteWise,
}

/// The encodings a file can be read as.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Encoding {
    Utf8,
    Ascii,
    Latin1,
    Cp1252,
}

/// What bytes 0x80 to 0x9F are in Windows-1252; zero where undefined.
const CP1252_HIGH: [u16; 32] = [
    0x20AC, 0, 0x201A, 0x0192, 0x201E, 0x2026, 0x2020, 0x2021, 0x02C6, 0x2030, 0x0160, 0x2039,
    0x0152, 0, 0x017D, 0, 0, 0x2018, 0x2019, 0x201C, 0x201D, 0x2022, 0x2013, 0x2014, 0x02DC,
    0x2122, 0x0161, 0x203A, 0x0153, 0, 0x017E, 0x0178,
];

impl Encoding {
    /// The name Python's `codecs.lookup` gives the encoding.
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "utf-8" => Some(Self::Utf8),
            "ascii" => Some(Self::Ascii),
            "iso8859-1" => Some(Self::Latin1),
            "cp1252" => Some(Self::Cp1252),
            _ => None,
        }
    }

    fn name(self) -> &'static str {
        match self {
            Self::Utf8 => "UTF-8",
            Self::Ascii => "ASCII",
            Self::Latin1 => "Latin-1",
            Self::Cp1252 => "Windows-1252",
        }
    }

    /// The character a byte of a single-byte encoding stands for.
    fn decode(self, byte: u8) -> Option<char> {
        match self {
            _ if byte < 0x80 => Some(char::from(byte)),
            Self::Latin1 => Some(char::from(byte)),
            Self::Cp1252 if byte >= 0xA0 => Some(char::from(byte)),
            Self::Cp1252 => CP1252_HIGH
                .get(usize::from(byte - 0x80))
                .filter(|code| **code != 0)
                .and_then(|code| char::from_u32(u32::from(*code))),
            Self::Ascii | Self::Utf8 => None,
        }
    }

    /// Offset of the first byte of `text` that does not decode.
    fn first_undecodable(self, text: &[u8]) -> Option<usize> {
        match self {
            Self::Utf8 => std::str::from_utf8(text).err().map(|e| e.valid_up_to()),
            _ => text.iter().position(|byte| self.decode(*byte).is_none()),
        }
    }
}

impl Chunk {
    pub fn data(&self) -> &[u8] {
        &self.buf[self.skip..self.len]
    }

    /// Where in the bytes the chunk was read as, counted from the start of
    /// the core, the text at `at` comes from. `chars` is the number of
    /// characters between the start of the core and `at`.
    pub fn stored_offset(&self, at: usize, chars: usize) -> usize {
        let Origin { dropped, decoded } = &self.origin;
        // Undo the decoding, then count the `\r` dropped before that point.
        let undecoded = match decoded {
            Decoded::Unchanged if dropped.is_empty() => return at - self.core_start,
            Decoded::Unchanged => at,
            Decoded::Repaired(points) => {
                match points
                    .partition_point(|(text, _)| *text <= at)
                    .checked_sub(1)
                {
                    Some(i) => points[i].1 + (at - points[i].0),
                    None => at,
                }
            }
            Decoded::ByteWise => self.core_start + chars,
        };
        undecoded + dropped.partition_point(|newline| *newline < undecoded) - self.core_start
    }

    /// Give the allocation back for reuse.
    pub fn into_buffer(self) -> Vec<u8> {
        self.buf
    }
}

pub struct RawReader {
    reader: Box<dyn Read + Send>,
    size_hint: Option<u64>,
    /// Bytes read but not yet handed out, starting with `lead` look-behind
    /// bytes.
    buf: Vec<u8>,
    lead: usize,
    eof: bool,
    done: bool,
    max_lines: Option<usize>,
    block: usize,
    /// Read on until the core is at least as long as the overlap.
    balance: bool,
    /// A finished chunk's buffer to use for the next one.
    spare: Option<Vec<u8>>,
}

fn out_of_memory(e: std::collections::TryReserveError) -> io::Error {
    io::Error::new(io::ErrorKind::OutOfMemory, e)
}

impl RawReader {
    pub fn new(
        reader: Box<dyn Read + Send>,
        size_hint: Option<u64>,
        max_lines: Option<usize>,
        block: usize,
        balance: bool,
    ) -> Self {
        Self {
            reader,
            size_hint,
            buf: Vec::new(),
            lead: 0,
            eof: false,
            done: false,
            max_lines,
            block: block.max(1),
            balance,
            spare: None,
        }
    }

    /// Offer a buffer of a finished chunk for reuse.
    pub fn recycle(&mut self, buf: Vec<u8>) {
        if buf.capacity() > 0 {
            self.spare = Some(buf);
        }
    }

    /// Read `want` more bytes into `buf`; sets `eof` when the stream ends.
    fn read_more(&mut self, want: usize) -> io::Result<()> {
        self.buf.try_reserve(want).map_err(out_of_memory)?;
        let limit = u64::try_from(want).unwrap_or(u64::MAX);
        let got = self
            .reader
            .by_ref()
            .take(limit)
            .read_to_end(&mut self.buf)?;
        if got < want {
            self.eof = true;
        }
        Ok(())
    }

    fn finish(&mut self) -> RawChunk {
        self.done = true;
        let buf = std::mem::take(&mut self.buf);
        RawChunk {
            skip: 0,
            len: buf.len(),
            buf,
            lead: self.lead,
            core_end: None,
        }
    }

    /// The next chunk in file order, or `None` after the last one. Exactly
    /// one chunk has `last` set, even for an empty file.
    pub fn next_chunk(&mut self) -> io::Result<Option<RawChunk>> {
        if self.done {
            return Ok(None);
        }
        let Some(n) = self.max_lines else {
            // Whole-file mode. Size the buffer once instead of growing it;
            // if the file does not fit in memory, report it rather than
            // abort.
            if let Some(size) = self.size_hint.and_then(|s| usize::try_from(s).ok()) {
                self.buf
                    .try_reserve(size.saturating_add(1))
                    .map_err(out_of_memory)?;
            }
            self.reader.read_to_end(&mut self.buf)?;
            return Ok(Some(self.finish()));
        };
        let mut want = self.block;
        loop {
            if !self.eof {
                self.read_more(want)?;
            }
            if self.eof {
                return Ok(Some(self.finish()));
            }
            // The core ends where the last `n - 1` complete lines begin: a
            // match starting on line L is decidable once line L + n - 1 is
            // complete.
            let body = &self.buf[self.lead..];
            let cut = memrchr(b'\n', body).and_then(|last_nl| {
                memrchr_iter(b'\n', &body[..=last_nl])
                    .nth(n - 1)
                    .map(|core_nl| (self.lead + core_nl + 1, self.lead + last_nl + 1))
            });
            // The overlap is read, checked and searched again as part of
            // the next chunk. A core at least as long keeps that to no more
            // than the work of reading the file twice, however wide the
            // window is.
            let cut = cut.filter(|(core_end, complete)| {
                !self.balance || core_end - self.lead >= complete - core_end
            });
            let Some((core_end, complete)) = cut else {
                // Not enough decidable lines yet. Grow geometrically so
                // very long lines (or very large windows) are not rescanned
                // a quadratic number of times.
                want = self.block.max(self.buf.len());
                continue;
            };
            // What follows the core is needed again: as overlap of this
            // chunk and as the start of the next one.
            let mut next = self.spare.take().unwrap_or_default();
            next.clear();
            let tail = &self.buf[core_end - 1..];
            next.try_reserve(tail.len().saturating_add(self.block))
                .map_err(out_of_memory)?;
            next.extend_from_slice(tail);
            self.buf.truncate(complete);
            let buf = std::mem::replace(&mut self.buf, next);
            let lead = std::mem::replace(&mut self.lead, 1);
            return Ok(Some(RawChunk {
                skip: 0,
                len: buf.len(),
                buf,
                lead,
                core_end: Some(core_end),
            }));
        }
    }
}

/// A plain file served as independent byte ranges.
///
/// A range owns the lines whose first byte lies in it. Its chunk is those
/// lines, the terminator before them and the `max_lines - 1` lines after
/// them, read with positioned reads so any number of threads can work on
/// different ranges at once.
pub struct RangeSource {
    file: File,
    size: u64,
    max_lines: usize,
}

/// Bytes at the start of the file that [`RangeSource::overlap_estimate`]
/// looks at.
const SAMPLE: usize = 64 * 1024;

#[cfg(unix)]
fn read_at(file: &File, buf: &mut [u8], offset: u64) -> io::Result<usize> {
    std::os::unix::fs::FileExt::read_at(file, buf, offset)
}

#[cfg(windows)]
fn read_at(file: &File, buf: &mut [u8], offset: u64) -> io::Result<usize> {
    std::os::windows::fs::FileExt::seek_read(file, buf, offset)
}

impl RangeSource {
    /// Whether this platform has positioned reads.
    pub const SUPPORTED: bool = cfg!(any(unix, windows));

    pub fn new(file: File, size: u64, max_lines: usize) -> Self {
        Self {
            file,
            size,
            max_lines: max_lines.max(1),
        }
    }

    pub fn size(&self) -> u64 {
        self.size
    }

    /// A guess at how many bytes of overlap a chunk carries, from the
    /// length of the lines at the start of the file. Ranges shorter than
    /// their overlap make every thread read mostly text that belongs to
    /// other ranges.
    pub fn overlap_estimate(&self) -> io::Result<u64> {
        let Some(lines) = self.max_lines.checked_sub(1).filter(|lines| *lines > 0) else {
            return Ok(0);
        };
        let mut sample = Vec::new();
        let mut filled = 0;
        self.read_to(&mut sample, &mut filled, 0, SAMPLE)?;
        let sample = &sample[..filled];
        let per_line = sample.len() / (bytecount::count(sample, b'\n') + 1) + 1;
        let estimate = per_line.saturating_mul(lines);
        Ok(u64::try_from(estimate).unwrap_or(u64::MAX))
    }

    /// Fill `buf[*filled..target]` from the file, where `buf[0]` is the byte
    /// at `base`. Stops early only at the end of the file.
    #[cfg(any(unix, windows))]
    fn read_to(
        &self,
        buf: &mut Vec<u8>,
        filled: &mut usize,
        base: u64,
        target: usize,
    ) -> io::Result<()> {
        if buf.len() < target {
            buf.try_reserve(target - buf.len()).map_err(out_of_memory)?;
            buf.resize(target, 0);
        }
        while *filled < target {
            let offset = base + u64::try_from(*filled).map_err(io::Error::other)?;
            match read_at(&self.file, &mut buf[*filled..target], offset) {
                Ok(0) => break,
                Ok(n) => *filled += n,
                Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
                Err(e) => return Err(e),
            }
        }
        Ok(())
    }

    #[cfg(not(any(unix, windows)))]
    fn read_to(&self, _: &mut Vec<u8>, _: &mut usize, _: u64, _: usize) -> io::Result<()> {
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "positioned reads are not available on this platform",
        ))
    }

    /// Read the chunk of the range `lo..hi` of the file into `buf` (whose
    /// old contents are scratch). Returns `Err`, handing the buffer back,
    /// when no line starts in the range.
    pub fn read_range(
        &self,
        lo: u64,
        hi: u64,
        mut buf: Vec<u8>,
    ) -> io::Result<Result<RawChunk, Vec<u8>>> {
        let too_big = |_| io::Error::other("file range does not fit in memory");
        let hi = hi.min(self.size);
        if lo >= hi {
            return Ok(Err(buf));
        }
        // One byte of look-behind: a line starts in the range if the byte
        // before it is a terminator.
        let base = lo.saturating_sub(1);
        let lead = usize::from(lo > 0);
        let available = usize::try_from(self.size - base).unwrap_or(usize::MAX);
        // Local index of the last byte of the range.
        let range_last = usize::try_from(hi - base)
            .map_err(too_big)?
            .saturating_sub(1);
        let slack = usize::try_from(hi - lo).unwrap_or(usize::MAX).min(4096);
        let mut filled = 0usize;
        let read_more = |buf: &mut Vec<u8>, filled: &mut usize, at_least: usize| {
            // Grow geometrically past the first read so a long line is not
            // rescanned a quadratic number of times.
            let target = at_least
                .max(filled.saturating_mul(2))
                .saturating_add(slack)
                .min(available);
            let before = *filled;
            self.read_to(buf, filled, base, target)?;
            Ok::<bool, io::Error>(*filled > before)
        };
        read_more(&mut buf, &mut filled, range_last + 1)?;

        // First line that starts in the range.
        let skip = if lead == 0 {
            0
        } else {
            match memchr(b'\n', &buf[..range_last.min(filled)]) {
                Some(i) => i,
                None => return Ok(Err(buf)),
            }
        };
        // The core ends where the first line of a later range starts.
        let mut searched = range_last.max(skip + lead).min(filled);
        let core_end = loop {
            if let Some(i) = memchr(b'\n', &buf[searched..filled]) {
                break Some(searched + i + 1);
            }
            searched = filled;
            if !read_more(&mut buf, &mut filled, 0)? {
                break None;
            }
        };
        let at_eof = |end: usize| u64::try_from(end).is_ok_and(|end| base + end >= self.size);
        let Some(core_end) = core_end.filter(|&end| !at_eof(end)) else {
            return Ok(Ok(RawChunk {
                buf,
                skip,
                len: filled,
                lead,
                core_end: None,
            }));
        };
        // Overlap: the next `max_lines - 1` complete lines, or whatever is
        // left of the file.
        let len = match self.max_lines.checked_sub(2) {
            None => core_end,
            Some(nth) => loop {
                if let Some(i) = memchr_iter(b'\n', &buf[core_end..filled]).nth(nth) {
                    break core_end + i + 1;
                }
                if !read_more(&mut buf, &mut filled, 0)? {
                    break filled;
                }
            },
        };
        Ok(Ok(RawChunk {
            buf,
            skip,
            len,
            lead,
            core_end: Some(core_end - skip),
        }))
    }
}

/// SIMD count of bytes that are not UTF-8 continuation bytes.
pub fn count_chars(bytes: &[u8]) -> usize {
    bytecount::num_chars(bytes)
}

/// Rewrite `\r\n` as `\n` in place. Returns the new length of the text and
/// where the offset `mark` (which must not fall between a `\r` and its
/// `\n`) ended up. The new offset of every `\n` that lost its `\r` is
/// added to `dropped`.
fn normalize_crlf(text: &mut [u8], mark: usize, dropped: &mut Vec<usize>) -> (usize, usize) {
    let len = text.len();
    let mut r = 0;
    // Nothing moves until the first pair.
    loop {
        match memchr(b'\r', &text[r..]) {
            None => return (len, mark),
            Some(i) if text.get(r + i + 1) == Some(&b'\n') => {
                r += i;
                break;
            }
            Some(i) => r += i + 1,
        }
    }
    let mut w = r;
    let mut new_mark = mark;
    while r < len {
        if text[r] == b'\r' && text.get(r + 1) == Some(&b'\n') {
            // Drop the `\r`; the `\n` is copied with the next run.
            r += 1;
            dropped.push(w);
            if r <= mark {
                new_mark -= 1;
            }
        }
        // Copy up to and including the next `\r` that is kept, or up to
        // the next pair.
        let run = match memchr(b'\r', &text[r + 1..]) {
            Some(i) => i + 1,
            None => len - r,
        };
        text.copy_within(r..r + run, w);
        w += run;
        r += run;
    }
    (w, new_mark)
}

/// Decode UTF-8 that has invalid sequences in it, replacing each with
/// U+FFFD as `String::from_utf8_lossy` does. Returns the text, where the
/// offset `split` ended up, and the points after each replacement (see
/// [`Decoded::Repaired`]).
///
/// `split` has to be a line boundary. A line terminator is never part of
/// an invalid sequence, so the result does not depend on where the chunk
/// was cut.
fn repair_utf8(text: &[u8], split: usize) -> (String, usize, Vec<(usize, usize)>) {
    let mut repaired = String::with_capacity(text.len());
    let mut points = Vec::new();
    let mut new_split = 0;
    let mut read = 0;
    for (part, base) in [(&text[..split], 0), (&text[split..], split)] {
        new_split = repaired.len();
        read = base;
        for piece in part.utf8_chunks() {
            repaired.push_str(piece.valid());
            read += piece.valid().len();
            if !piece.invalid().is_empty() {
                repaired.push(char::REPLACEMENT_CHARACTER);
                read += piece.invalid().len();
                points.push((repaired.len(), read));
            }
        }
    }
    debug_assert_eq!(read, text.len());
    (repaired, new_split, points)
}

/// Decode text in a single-byte encoding. Returns the text as UTF-8 and
/// where the offset `split` ended up. Bytes the encoding does not define
/// become U+FFFD; without `errors="replace"`, [`prepare`] has already cut
/// the text short before the first of them.
fn transcode(text: &[u8], split: usize, encoding: Encoding) -> io::Result<(String, usize)> {
    let mut decoded = String::new();
    decoded
        .try_reserve(text.len().saturating_add(text.len() / 2))
        .map_err(out_of_memory)?;
    let mut new_split = 0;
    for (part, at_split) in [(&text[..split], false), (&text[split..], true)] {
        if at_split {
            new_split = decoded.len();
        }
        for byte in part {
            decoded.push(
                encoding
                    .decode(*byte)
                    .unwrap_or(char::REPLACEMENT_CHARACTER),
            );
        }
    }
    Ok((decoded, new_split))
}

/// Turn raw bytes into searchable text: `\r\n` becomes `\n` and the bytes
/// are decoded to UTF-8. With `lossy`, what cannot be decoded is replaced
/// by U+FFFD.
///
/// Without `lossy`, a chunk with text that cannot be decoded is cut short
/// so that it holds only what can be decided without the line that text
/// is on (line `B`): with a window of `n` lines, the core keeps the matches
/// that start on lines before `B - n + 1`, whose windows end before `B`.
/// The data ends where line `B` starts, so it has the same shape as any
/// other chunk that is not the last. The chunk records where the text is,
/// and the scan ends with an error once its matches are handed out.
/// `max_lines` is `None` in whole-file mode, where nothing is decided
/// before the whole file is.
pub fn prepare(
    raw: RawChunk,
    lossy: bool,
    encoding: Encoding,
    max_lines: Option<usize>,
) -> io::Result<Chunk> {
    let RawChunk {
        mut buf,
        mut skip,
        len,
        lead,
        core_end,
    } = raw;
    let mut last = core_end.is_none();
    let mut stored_core = core_end.unwrap_or(len - skip) - lead;
    let mut origin = Origin::default();
    let text = &mut buf[skip..len];
    let (text_len, mut core_end) = normalize_crlf(text, core_end.unwrap_or(0), &mut origin.dropped);
    let mut len = skip + text_len;
    let text = &buf[skip..len];
    // ASCII is the same in every encoding.
    let mut ascii = text.is_ascii();
    let mut undecodable = None;
    if let Some(bad) = (!ascii && !lossy)
        .then(|| encoding.first_undecodable(text))
        .flatten()
    {
        // A line terminator always decodes, so the look-behind byte is
        // before `bad` and `line_start >= lead`.
        let line_start = memrchr(b'\n', &text[..bad]).map_or(0, |i| i + 1);
        let decided = match max_lines {
            Some(n) => memrchr_iter(b'\n', &text[..line_start])
                .nth(n - 1)
                .map_or(lead, |i| i + 1)
                .max(lead),
            None => lead,
        };
        // Offsets in `text` are after `\r\n` normalisation.
        let stored = |at: usize| at + origin.dropped.partition_point(|nl| *nl < at) - lead;
        undecodable = Some(Undecodable {
            encoding,
            stored: stored(bad),
            lines: bytecount::count(&text[lead..bad], b'\n'),
        });
        core_end = if last { decided } else { core_end.min(decided) };
        stored_core = stored(core_end);
        last = false;
        len = skip + line_start;
        ascii = buf[skip..len].is_ascii();
    }
    let text = &buf[skip..len];
    if !ascii {
        let split = if last { text.len() } else { core_end };
        let decoded = if encoding != Encoding::Utf8 {
            let (decoded, new_split) = transcode(text, split, encoding)?;
            origin.decoded = Decoded::ByteWise;
            Some((decoded, new_split))
        } else if !lossy || std::str::from_utf8(text).is_ok() {
            // Without `lossy` the text was checked above.
            None
        } else {
            let (repaired, new_split, points) = repair_utf8(text, split);
            origin.decoded = Decoded::Repaired(points);
            Some((repaired, new_split))
        };
        if let Some((decoded, new_split)) = decoded {
            core_end = new_split;
            buf = decoded.into_bytes();
            skip = 0;
            len = buf.len();
        }
    }
    let text = &buf[skip..len];
    let core_end = if last { text.len() + 1 } else { core_end };
    let core = &text[lead..core_end.min(text.len())];
    let core = Place {
        chars: if ascii { core.len() } else { count_chars(core) },
        bytes: stored_core,
        // Only the chunks that follow need this one's count.
        lines: if last {
            0
        } else {
            bytecount::count(core, b'\n')
        },
    };
    Ok(Chunk {
        buf,
        skip,
        len,
        core_start: lead,
        core_end,
        core,
        base: Place::default(),
        last,
        ascii,
        origin,
        undecodable,
    })
}
