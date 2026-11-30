//! Matching rules, and the search over one chunk that implements them.
//!
//! The file is read in large chunks cut at line boundaries (see
//! [`crate::chunk`]). Each chunk is searched in place, so the regex
//! engine's SIMD prefilters run over big buffers instead of one line at a
//! time.
//!
//! # Semantics of `max_lines`
//!
//! Matches of one pattern are reported left to right and never overlap.
//! With `max_lines = Some(n)` a match may touch at most `n` consecutive
//! lines: if it starts on line `L` it must end before the line terminator
//! of line `L + n - 1`. The next match is the one a regex search restricted
//! to that range would return for the smallest start position that has any
//! such match. Anchors and word boundaries always see the real file: `\A`
//! only matches at the start of the file and `\z` only at its end, whatever
//! the window is.
//!
//! After an empty match the scan resumes one character later.
//!
//! The result is independent of where chunk boundaries fall and of how many
//! threads search the chunks.
//!
//! # Searching chunks independently
//!
//! The match found at a given start position depends only on the text, not
//! on where the search began. What does depend on history is the position
//! the scan resumes from: a match that starts in one chunk can end inside
//! its overlap, which is the beginning of the next chunk's core. A chunk is
//! therefore searched speculatively from the start of its core, and the
//! result is repaired once the true resume position `p` is known (see
//! [`Scan::repair`]):
//!
//! * Speculative matches that start before `p` lie inside the previous
//!   chunk's last match and are dropped.
//! * If the speculative scan resumed at or before `p` after the last of
//!   those, both scans look for the leftmost match at or after `p` and
//!   agree from there on. This includes the common case where nothing
//!   starts before `p`.
//! * Otherwise a speculative match straddles `p` and may hide matches that
//!   start between `p` and its end; the chunk is searched again from `p`.
//!
//! `p` is never past the first `max_lines - 1` lines of the core, so only
//! the matches that start there (the chunk's *zone*) have to be remembered
//! with their original positions.

use crate::chunk::{count_chars, Chunk};
use crate::search::{Scratch, Searcher};
use memchr::{memchr, memchr_iter, memrchr, memrchr_iter};
use regex_automata::Match;
use std::ops::Range;

/// After this many matches that were too long for the window, stop trying
/// the whole buffer first and search window by window instead. This bounds
/// the cost of patterns such as `(?s)BEGIN.*END` whose unrestricted match
/// runs to the end of every chunk.
pub const OVERSIZE_LIMIT: u32 = 32;

/// Marks a capture group that did not participate in a match.
pub const NO_GROUP: usize = usize::MAX;

/// Matches of one pattern in one chunk, stored flat.
///
/// Each match takes `stride` words: [`HEAD`] words about where it is,
/// relative to the chunk's core (its character span, the number of line
/// terminators before it, and its span in the bytes of the file), then the
/// byte span of every group (group 0 first) as offsets into the chunk's
/// data.
pub struct Hits {
    words: Vec<usize>,
    stride: usize,
}

/// Words of a record before the group spans.
const HEAD: usize = 5;

/// Where a match is, relative to the core of its chunk.
#[derive(Clone, Copy)]
pub struct Found {
    /// Span in characters.
    pub chars: (usize, usize),
    /// Line terminators before it.
    pub line: usize,
    /// Span in the bytes of the file.
    pub stored: (usize, usize),
}

/// The parts of a chunk that the lines of some matches lie in: whole
/// lines with their terminators, in order, not overlapping.
pub struct Pieces {
    ranges: Vec<Range<usize>>,
    /// Total length of the ranges.
    pub bytes: usize,
}

impl Hits {
    pub fn new(group_len: usize) -> Self {
        Self {
            words: Vec::new(),
            stride: HEAD + 2 * group_len,
        }
    }

    pub fn len(&self) -> usize {
        self.words.len() / self.stride
    }

    fn record(&self, i: usize) -> &[usize] {
        &self.words[i * self.stride..(i + 1) * self.stride]
    }

    /// Where match `i` is, relative to the chunk's core.
    pub fn found(&self, i: usize) -> Found {
        let r = self.record(i);
        Found {
            chars: (r[0], r[1]),
            line: r[2],
            stored: (r[3], r[4]),
        }
    }

    /// Byte span of `group` in match `i`, or `None` if it did not
    /// participate (or does not exist).
    pub fn group(&self, i: usize, group: usize) -> Option<(usize, usize)> {
        let r = self.record(i);
        let start = *r.get(HEAD + 2 * group)?;
        let end = *r.get(HEAD + 1 + 2 * group)?;
        (start != NO_GROUP).then_some((start, end))
    }

    fn byte_span(&self, i: usize) -> (usize, usize) {
        let r = self.record(i);
        (r[HEAD], r[HEAD + 1])
    }

    pub fn push(&mut self, found: Found, caps: &Scratch) {
        self.words.reserve(self.stride);
        self.words.extend_from_slice(&[
            found.chars.0,
            found.chars.1,
            found.line,
            found.stored.0,
            found.stored.1,
        ]);
        for group in 0..(self.stride - HEAD) / 2 {
            let (start, end) = caps
                .caps
                .get_group(group)
                .map_or((NO_GROUP, NO_GROUP), |span| (span.start, span.end));
            self.words.push(start);
            self.words.push(end);
        }
    }

    /// The lines of `hay` the matches touch.
    ///
    /// A match touches the lines from the one it starts on to the one it
    /// ends on. A match that ends with a line terminator ends on the line
    /// that terminator belongs to, not on the next one.
    pub fn pieces(&self, hay: &[u8]) -> Pieces {
        let mut ranges: Vec<Range<usize>> = Vec::new();
        let mut bytes = 0;
        for record in self.words.chunks_exact(self.stride) {
            let (start, end) = (record[HEAD], record[HEAD + 1]);
            // Where the last line the match touches ends, terminator
            // included.
            let line_end = || {
                if end > start && hay[end - 1] == b'\n' {
                    end
                } else {
                    memchr(b'\n', &hay[end..]).map_or(hay.len(), |i| end + i + 1)
                }
            };
            // Matches are in order, so only the last piece can already
            // have the line this one starts on. A piece that runs to the
            // end of the text has everything.
            match ranges
                .last_mut()
                .filter(|piece| start < piece.end || piece.end == hay.len())
            {
                Some(piece) if end > piece.end => {
                    let to = line_end();
                    bytes += to - piece.end;
                    piece.end = to;
                }
                Some(_) => {}
                None => {
                    let from = memrchr(b'\n', &hay[..start]).map_or(0, |i| i + 1);
                    let to = line_end();
                    bytes += to - from;
                    ranges.push(from..to);
                }
            }
        }
        Pieces { ranges, bytes }
    }

    /// Copy `pieces`, which must be this set's own pieces of `hay`, out of
    /// `hay` and make the group spans refer to the copy, so the matches no
    /// longer need the chunk.
    pub fn compact(&mut self, hay: &[u8], pieces: &Pieces) -> Vec<u8> {
        let mut text = Vec::with_capacity(pieces.bytes);
        let mut ranges = pieces.ranges.iter();
        let mut piece: Option<&Range<usize>> = None;
        // How far the current piece moved towards the front.
        let mut shift = 0;
        for record in self.words.chunks_exact_mut(self.stride) {
            let start = record[HEAD];
            if !piece.is_some_and(|piece| start < piece.end || piece.end == hay.len()) {
                let Some(next) = ranges.next() else {
                    break;
                };
                shift = next.start - text.len();
                text.extend_from_slice(&hay[next.clone()]);
                piece = Some(next);
            }
            for word in &mut record[HEAD..] {
                if *word != NO_GROUP {
                    *word -= shift;
                }
            }
        }
        text
    }
}

/// The line or lines of `text` that a match at `start..end` touches,
/// without the terminator of the last one. `text` has to hold those lines
/// whole.
pub fn lines_touched(text: &[u8], start: usize, end: usize) -> Range<usize> {
    let from = memrchr(b'\n', &text[..start]).map_or(0, |i| i + 1);
    let to = if end > start && text[end - 1] == b'\n' {
        end - 1
    } else {
        memchr(b'\n', &text[end..]).map_or(text.len(), |i| end + i)
    };
    from..to
}

/// The speculative result for one pattern in one chunk.
pub struct Scan {
    pub hits: Hits,
    /// How far into the next chunk's core the scan resumes.
    pub carry: usize,
    /// For the first matches, those that start in the chunk's zone: where
    /// each starts and where the scan resumed after it.
    zone: Vec<(usize, usize)>,
}

/// What [`Scan::repair`] decided.
pub enum Repair {
    /// Drop this many matches from the front; the rest stand, and the scan
    /// carries this far into the next chunk.
    Skip(usize, usize),
    /// The chunk has to be searched again from the resume position.
    Rescan,
}

impl Scan {
    /// Search `chunk` with `re` from the start of its core.
    pub fn speculative(
        chunk: &Chunk,
        re: &Searcher,
        max_lines: Option<usize>,
        caps: &mut Scratch,
        oversize: &mut u32,
    ) -> Self {
        Self::from(chunk, re, max_lines, caps, oversize, 0)
    }

    /// Search `chunk` with `re`, resuming `carry` bytes into its core.
    pub fn from(
        chunk: &Chunk,
        re: &Searcher,
        max_lines: Option<usize>,
        caps: &mut Scratch,
        oversize: &mut u32,
        carry: usize,
    ) -> Self {
        let mut cursor = Cursor::new(chunk, carry, *oversize);
        let mut hits = Hits::new(re.group_len());
        while !cursor.fill(chunk, re, max_lines, caps, &mut hits, usize::MAX) {}
        *oversize = cursor.oversize;
        let hay = chunk.data();
        let zone = zone(chunk, max_lines);
        let zone = (0..hits.len())
            .map(|i| hits.byte_span(i))
            .take_while(|(start, _)| zone.contains(start))
            .map(|(start, end)| (start, resume_after(hay, start, end)))
            .collect();
        Self {
            hits,
            carry: cursor.carry_out(chunk),
            zone,
        }
    }

    /// Whether [`Scan::repair`] can ask for a rescan: only if a match starts
    /// where the previous chunk's scan may end.
    pub fn may_need_rescan(&self) -> bool {
        !self.zone.is_empty()
    }

    /// Adjust a speculative scan to a scan that really resumes `carry`
    /// bytes into the core. `core` is the core's byte range in the chunk.
    pub fn repair(&self, carry: usize, core: Range<usize>) -> Repair {
        let pos = core.start.saturating_add(carry);
        let dropped = self
            .zone
            .iter()
            .take_while(|(start, _)| *start < pos)
            .count();
        match dropped.checked_sub(1).map(|last| self.zone[last].1) {
            Some(resumed) if resumed > pos => Repair::Rescan,
            _ if dropped < self.hits.len() => Repair::Skip(dropped, self.carry),
            // Nothing is left, so the scan is still where it resumed.
            _ => Repair::Skip(dropped, pos.saturating_sub(core.end)),
        }
    }
}

/// The part of the core a scan of the previous chunk can end in: its first
/// `max_lines - 1` lines.
fn zone(chunk: &Chunk, max_lines: Option<usize>) -> Range<usize> {
    let hay = chunk.data();
    let core = chunk.core_start..chunk.core_end.min(hay.len());
    let lines = max_lines.map_or(0, |n| n - 1);
    let end = match lines.checked_sub(1) {
        None => core.start,
        Some(nth) => memchr_iter(b'\n', &hay[core.clone()])
            .nth(nth)
            .map_or(chunk.core_end, |i| core.start + i + 1),
    };
    core.start..end
}

/// Where the scan resumes after a match at `start..end`.
fn resume_after(hay: &[u8], start: usize, end: usize) -> usize {
    if end > start {
        return end;
    }
    // Step over one character after an empty match.
    let mut p = end + 1;
    while p < hay.len() && (hay[p] & 0xC0) == 0x80 {
        p += 1;
    }
    p
}

/// The scan position of one pattern inside one chunk.
pub struct Cursor {
    /// Next search start, as an offset into the chunk's data.
    pos: usize,
    /// Where the scan resumes after the last match it returned.
    resume: usize,
    /// `cur_char` is the character offset of `data[cur_byte]`, relative to
    /// the core.
    cur_byte: usize,
    cur_char: usize,
    /// `cur_line` is the number of line terminators between the start of
    /// the core and `data[line_byte]`.
    line_byte: usize,
    cur_line: usize,
    /// Copied from the chunk: bytes are characters, nothing to count.
    ascii: bool,
    core_start: usize,
    pub oversize: u32,
    /// How the required-string search is paying off in this chunk.
    jumps: u32,
    jumped: usize,
    window: WindowEnd,
}

/// Where the window of a position ends: the index of the `n`th line
/// terminator at or after it, or the end of the text if there are fewer.
///
/// Successive positions are close together compared with a wide window, so
/// the answer for one position is kept and moved by as many terminators as
/// lie between it and the next position. Counting `n` terminators afresh
/// every time would cost a walk over the whole window per search.
#[derive(Default)]
struct WindowEnd {
    /// The last position asked about and the terminator its window ends
    /// at; `None` if the text ran out first.
    last: Option<(usize, Option<usize>)>,
}

impl WindowEnd {
    fn of(&mut self, hay: &[u8], pos: usize, n: usize) -> usize {
        if n == 1 {
            return memchr(b'\n', &hay[pos..]).map_or(hay.len(), |i| pos + i);
        }
        let afresh = || memchr_iter(b'\n', &hay[pos..]).nth(n - 1).map(|i| pos + i);
        let end = match self.last {
            // Fewer than `n` terminators follow `at`, so fewer follow `pos`.
            Some((at, None)) if at <= pos => None,
            Some((at, Some(end))) if at <= pos && pos <= end => {
                // Each terminator left behind moves the end on by one.
                match bytecount::count(&hay[at..pos], b'\n').checked_sub(1) {
                    None => Some(end),
                    Some(nth) => memchr_iter(b'\n', &hay[end + 1..])
                        .nth(nth)
                        .map(|i| end + 1 + i),
                }
            }
            Some((at, Some(end))) if pos < at => {
                // Each terminator taken back in moves the end back by one,
                // unless the whole window now lies before `at`.
                match bytecount::count(&hay[pos..at], b'\n').checked_sub(1) {
                    None => Some(end),
                    Some(nth) if nth + 1 < n => memrchr_iter(b'\n', &hay[..end]).nth(nth),
                    Some(_) => afresh(),
                }
            }
            _ => afresh(),
        };
        self.last = Some((pos, end));
        end.unwrap_or(hay.len())
    }
}

/// After this many jumps to a required string, check that they skip enough
/// text ([`MIN_JUMP`] bytes each on average) to be worth their overhead;
/// if not, the rest of the chunk is searched the plain way.
const JUMPS_BEFORE_JUDGING: u32 = 32;
const MIN_JUMP: usize = 512;

impl Cursor {
    /// Start scanning `carry` bytes into the chunk's core.
    pub fn new(chunk: &Chunk, carry: usize, oversize: u32) -> Self {
        let pos = chunk.core_start.saturating_add(carry);
        Self {
            pos,
            resume: pos,
            cur_byte: chunk.core_start,
            cur_char: 0,
            line_byte: chunk.core_start,
            cur_line: 0,
            ascii: chunk.ascii,
            core_start: chunk.core_start,
            oversize,
            jumps: 0,
            jumped: 0,
            window: WindowEnd::default(),
        }
    }

    /// How far into the next chunk's core the scan has to resume.
    pub fn carry_out(&self, chunk: &Chunk) -> usize {
        self.resume.saturating_sub(chunk.core_end)
    }

    fn accept(&mut self, chunk: &Chunk, m: Match) -> Found {
        let hay = chunk.data();
        let (s, e) = (m.start(), m.end());
        let (cs, ce) = if self.ascii {
            (s - self.core_start, e - self.core_start)
        } else {
            let cs = self.cur_char + count_chars(&hay[self.cur_byte..s]);
            (cs, cs + count_chars(&hay[s..e]))
        };
        self.cur_byte = e;
        self.cur_char = ce;
        self.cur_line += bytecount::count(&hay[self.line_byte..s], b'\n');
        self.line_byte = s;
        self.pos = resume_after(hay, s, e);
        self.resume = self.pos;
        Found {
            chars: (cs, ce),
            line: self.cur_line,
            stored: (chunk.stored_offset(s, cs), chunk.stored_offset(e, ce)),
        }
    }

    /// Find the next match that starts in the chunk's core. On success
    /// `caps` holds byte spans into the chunk's data.
    pub fn next(
        &mut self,
        chunk: &Chunk,
        re: &Searcher,
        max_lines: Option<usize>,
        caps: &mut Scratch,
    ) -> Option<Found> {
        let hay = chunk.data();
        loop {
            if self.pos >= chunk.core_end {
                return None;
            }
            let worthwhile =
                self.jumps < JUMPS_BEFORE_JUDGING || self.jumped / MIN_JUMP >= self.jumps as usize;
            if let Some(required) = re.required().filter(|_| worthwhile) {
                // Every match from here on contains a required string, so
                // it reaches at least `reach`.
                let Some(reach) = required.next_reach(hay, self.pos) else {
                    self.pos = chunk.core_end;
                    return None;
                };
                if let Some(n) = max_lines {
                    // A match touches at most `n` lines, so one that
                    // reaches `reach` starts no more than `n - 1` lines
                    // above it. Search just the lines up to that of
                    // `reach`, with room for a match starting on the last
                    // of them; nothing before them can match.
                    let first = memrchr_iter(b'\n', &hay[self.pos..reach])
                        .nth(n - 1)
                        .map_or(self.pos, |i| self.pos + i + 1);
                    let last_end = memchr(b'\n', &hay[reach..]).map_or(hay.len(), |i| reach + i);
                    let limit = self.window.of(hay, reach, n);
                    self.jumps += 1;
                    self.jumped += last_end.saturating_sub(self.pos);
                    if first >= chunk.core_end {
                        self.pos = chunk.core_end;
                        return None;
                    }
                    let Some(m) = re
                        .search(hay, first..limit, caps)
                        .filter(|m| m.start() <= last_end)
                    else {
                        // No match starts on these lines.
                        self.pos = last_end + 1;
                        continue;
                    };
                    if m.start() >= chunk.core_end {
                        self.pos = chunk.core_end;
                        return None;
                    }
                    if memchr_iter(b'\n', &hay[m.range()]).nth(n - 1).is_none() {
                        return Some(self.accept(chunk, m));
                    }
                    // Found within the lines searched, but too long for the
                    // window of the line it starts on: decide that line by
                    // its own window, as below.
                    let start = m.start();
                    let line_end = memchr(b'\n', &hay[start..]).map_or(hay.len(), |i| start + i);
                    let own_limit = self.window.of(hay, start, n);
                    if let Some(m) = re
                        .search(hay, start..own_limit, caps)
                        .filter(|m| m.start() <= line_end)
                    {
                        return Some(self.accept(chunk, m));
                    }
                    self.pos = line_end + 1;
                    continue;
                }
            }
            let mut start = self.pos;
            if self.oversize < OVERSIZE_LIMIT {
                // Fast path: search everything loaded in one call.
                let m = re
                    .search(hay, self.pos..hay.len(), caps)
                    .filter(|m| m.start() < chunk.core_end);
                let Some(m) = m else {
                    self.pos = chunk.core_end;
                    return None;
                };
                let fits = match max_lines {
                    None => true,
                    Some(n) => memchr_iter(b'\n', &hay[m.range()]).nth(n - 1).is_none(),
                };
                if fits {
                    return Some(self.accept(chunk, m));
                }
                // Too long for the window. A shorter match may still start on
                // the same line, so retry restricted to that line's window.
                self.oversize += 1;
                start = m.start();
            }
            let n = max_lines.unwrap_or(1);
            let line_end = memchr(b'\n', &hay[start..]).map_or(hay.len(), |i| start + i);
            let limit = self.window.of(hay, start, n);
            if let Some(m) = re.search(hay, start..limit, caps) {
                if m.start() <= line_end {
                    return Some(self.accept(chunk, m));
                }
            }
            // Nothing starts on this line; later lines get their own window.
            self.pos = line_end + 1;
        }
    }

    /// Match anchored at the very start of the file. Only valid on a fresh
    /// cursor over the first chunk.
    pub fn match_start(
        &mut self,
        chunk: &Chunk,
        re: &Searcher,
        max_lines: Option<usize>,
        caps: &mut Scratch,
    ) -> Option<Found> {
        let hay = chunk.data();
        let limit = match max_lines {
            None => hay.len(),
            Some(n) => memchr_iter(b'\n', hay).nth(n - 1).unwrap_or(hay.len()),
        };
        re.search_anchored(hay, 0..limit, caps)
            .map(|m| self.accept(chunk, m))
    }

    /// Append up to `limit` matches to `hits`. Returns `true` once the
    /// chunk has no more matches for this pattern.
    pub fn fill(
        &mut self,
        chunk: &Chunk,
        re: &Searcher,
        max_lines: Option<usize>,
        caps: &mut Scratch,
        hits: &mut Hits,
        limit: usize,
    ) -> bool {
        for _ in 0..limit {
            match self.next(chunk, re, max_lines, caps) {
                Some(found) => hits.push(found, caps),
                None => return true,
            }
        }
        false
    }
}
