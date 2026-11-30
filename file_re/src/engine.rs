//! Drives the scan of one file with one or more patterns and hands the
//! matches out in file order.
//!
//! With one thread everything runs inline and lazily: a chunk is read when
//! the previous one is exhausted, and matches are produced a batch at a
//! time.
//!
//! With more threads the file is processed in rounds of scoped threads.
//! Each worker prepares a chunk and searches it with every pattern
//! independently, speculatively from the start of the chunk's core. Where
//! the chunks come from depends on the input:
//!
//! * A plain file is divided into byte ranges and every worker reads its
//!   own ranges into a buffer it keeps reusing, so the text is still in the
//!   CPU cache when it is searched. The ranges are made at least as long
//!   as the overlap their chunks carry, or the workers would mostly read
//!   each other's text.
//! * A compressed file can only be decoded front to back: a reader thread
//!   cuts chunks into a bounded channel that the workers take from.
//!
//! The calling thread collects the results through a bounded channel, puts
//! them back in file order, repairs the scans whose start position depended
//! on the previous chunk (see [`crate::scanner`]) and assigns character
//! offsets by summing the per-chunk character counts. A round ends after a
//! limited number of chunks and bytes so that an iterator can hand out its
//! matches before more of the file is read; nothing runs between rounds.
//!
//! An error ends the scan, after the matches of the chunks before the one
//! it happened in. Text that cannot be decoded is the exception: its chunk
//! is cut short (see [`prepare`]) and the error comes after the matches
//! that are decided before that text, wherever chunks happen to be cut.
//! A worker thread that panics also ends the scan: the round
//! still ends, because every channel closes when the threads at its other
//! end are gone, and the chunk the worker had is reported as an error
//! instead of being left out.
//!
//! Whole-file mode has a single chunk, so there the threads are spread over
//! the patterns instead.
//!
//! # Who owns the text
//!
//! Matches are handed out as entries of a [`MatchBlock`]. A block normally
//! carries a copy of just the lines its matches touch, so chunk buffers go
//! straight back to whoever fills them and a match that is kept alive does
//! not keep a whole chunk alive. Only when those lines are a large part of
//! the chunk does the block share the chunk instead of copying.
//!
//! # Where a match is
//!
//! Positions are reported in characters, in bytes of the file as stored
//! and in lines. A chunk knows how much its core is in each unit (see
//! [`Place`]); the consumer, which gets the chunks in file order, adds
//! them up, including for chunks that had no match or were not searched
//! at all, and each match records where it is relative to its core.

use crate::chunk::{
    count_chars, prepare, Chunk, Encoding, Place, RangeSource, RawChunk, RawReader, Undecodable,
};
use crate::read_file::Opened;
use crate::scanner::{lines_touched, Cursor, Hits, Pieces, Repair, Scan};
use crate::search::{Required, Scratch, Searcher};
use std::collections::VecDeque;
use std::io;
use std::ops::Range;
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicUsize, Ordering};
use std::sync::mpsc::{sync_channel, Receiver, SyncSender};
use std::sync::{Arc, Mutex, PoisonError};
use std::thread;

/// Bytes requested from the reader per chunk when nothing else decides it.
pub static BLOCK_SIZE: AtomicUsize = AtomicUsize::new(256 * 1024);

/// Whether chunks grow beyond the block size so that their cores are not
/// shorter than their overlaps. Tests turn this off to get chunk
/// boundaries exactly where the block size puts them.
pub static BLOCK_ADAPT: AtomicBool = AtomicBool::new(true);

/// Test hook: a worker thread handed a chunk with at least this sequence
/// number in its round panics, as a bug in the worker would.
pub static WORKER_FAULT: AtomicUsize = AtomicUsize::new(usize::MAX);

/// Smallest chunk a memory limit can ask for. Below this the cost of
/// handling a chunk outweighs the text in it.
const MIN_LIMITED_BLOCK: usize = 64 * 1024;

/// Chunks per worker in one round. A round has to be long enough for the
/// cost of starting its threads not to matter. The first round has one
/// chunk per worker and every round twice as many as the one before, up to
/// this: a caller that stops after a few matches has not paid for a long
/// round, and ranges that turn out too short for the window are made
/// longer before many of them have been read.
const ROUND_CHUNKS_PER_THREAD: usize = 32;

pub struct Options {
    pub max_lines: Option<usize>,
    /// Worker threads; `0` means one per CPU.
    pub threads: usize,
    /// Soft limit on the text held at once, split evenly between threads.
    pub max_memory: Option<usize>,
    /// What the bytes of the file are.
    pub encoding: Encoding,
    /// Replace what cannot be decoded with U+FFFD instead of failing.
    pub lossy: bool,
    /// Matches produced per pattern before control returns to the caller
    /// (single-threaded scans only).
    pub batch: usize,
}

/// The text the group spans of a [`MatchBlock`] point into.
enum Text {
    /// A copy of the lines the matches touch, each with its terminator.
    Excerpt(Vec<u8>),
    /// The chunk the matches were found in.
    Whole(Arc<Chunk>),
}

/// A batch of matches of one pattern from one chunk.
pub struct MatchBlock {
    text: Text,
    hits: Hits,
    /// Where in the file the positions of the hits are relative to.
    base: Place,
}

/// One match: an entry of a [`MatchBlock`].
pub struct Hit {
    /// Index of the pattern that matched.
    pub pattern: usize,
    pub block: Arc<MatchBlock>,
    pub index: usize,
}

/// Whether matches whose lines take `copied` bytes of a chunk of `len`
/// bytes are better served by sharing the chunk than by copying them.
fn share_chunk(copied: usize, len: usize) -> bool {
    copied > len / 2
}

impl MatchBlock {
    /// Package `hits` found in `chunk`: with a copy of the lines they
    /// touch, or sharing the chunk if that would be most of it.
    fn new(chunk: &Arc<Chunk>, mut hits: Hits) -> Self {
        let hay = chunk.data();
        let pieces = hits.pieces(hay);
        let text = if share_chunk(pieces.bytes, hay.len()) {
            Text::Whole(chunk.clone())
        } else {
            Text::Excerpt(hits.compact(hay, &pieces))
        };
        Self {
            text,
            hits,
            base: chunk.base,
        }
    }

    fn bytes(&self) -> &[u8] {
        match &self.text {
            Text::Excerpt(text) => text,
            Text::Whole(chunk) => chunk.data(),
        }
    }

    /// Absolute character span of match `index`.
    pub fn char_span(&self, index: usize) -> (usize, usize) {
        let (start, end) = self.hits.found(index).chars;
        (self.base.chars + start, self.base.chars + end)
    }

    /// Span of match `index` in the bytes of the file.
    pub fn stored_span(&self, index: usize) -> (usize, usize) {
        let (start, end) = self.hits.found(index).stored;
        (self.base.bytes + start, self.base.bytes + end)
    }

    /// Number of line terminators in the file before match `index`.
    pub fn lines_before(&self, index: usize) -> usize {
        self.base.lines + self.hits.found(index).line
    }

    /// The line or lines match `index` touches, without the terminator of
    /// the last.
    pub fn lines(&self, index: usize) -> Option<&[u8]> {
        let (start, end) = self.hits.group(index, 0)?;
        let text = self.bytes();
        if start > end || end > text.len() {
            return None;
        }
        text.get(lines_touched(text, start, end))
    }

    /// Bytes of `group` in match `index`, if it participated.
    pub fn group(&self, index: usize, group: usize) -> Option<&[u8]> {
        let (start, end) = self.hits.group(index, group)?;
        self.bytes().get(start..end)
    }

    /// Absolute character span of `group` in match `index`.
    pub fn group_char_span(&self, index: usize, group: usize) -> Option<(usize, usize)> {
        let (whole_start, _) = self.hits.group(index, 0)?;
        let (start, end) = self.hits.group(index, group)?;
        let text = self.bytes();
        let base = self.char_span(index).0;
        let char_start = base + count_chars(text.get(whole_start..start)?);
        let char_end = char_start + count_chars(text.get(start..end)?);
        Some((char_start, char_end))
    }
}

/// Progress of one pattern through one chunk.
struct PatState {
    block: Option<Arc<MatchBlock>>,
    /// Next entry of `block` to hand out.
    head: usize,
    /// `None` once the pattern has no more matches to find in the chunk.
    cursor: Option<Cursor>,
}

impl PatState {
    fn next_start(&self) -> Option<usize> {
        let block = self.block.as_ref()?;
        (self.head < block.hits.len()).then(|| block.hits.found(self.head).chars.0)
    }

    fn needs_refill(&self) -> bool {
        self.cursor.is_some() && self.next_start().is_none()
    }
}

struct ChunkState {
    /// The text, while a pattern is still searching it.
    chunk: Option<Arc<Chunk>>,
    pats: Vec<PatState>,
}

impl PatState {
    /// A pattern whose matches in the chunk are all known.
    fn complete(block: MatchBlock, skip: usize) -> Self {
        Self {
            block: Some(Arc::new(block)),
            head: skip,
            cursor: None,
        }
    }
}

/// What a worker reports for one chunk.
enum Outcome {
    Scanned(Box<Scanned>),
    /// The byte range had no line start in it.
    Empty,
}

struct Scanned {
    /// Bytes of text in the chunk, overlap included.
    len: usize,
    core_start: usize,
    core_end: usize,
    /// How much of the file the core is.
    core: Place,
    last: bool,
    /// The chunk was cut short here; the scan ends after it.
    undecodable: Option<Undecodable>,
    /// The chunk itself, when the matches share it or it may have to be
    /// searched again and cannot be read again.
    chunk: Option<Chunk>,
    /// Per pattern, the speculative scan and the copied lines of its
    /// matches (unless the chunk was kept). Empty when nothing matched.
    pats: Vec<(Scan, Option<Vec<u8>>)>,
}

type Report = (usize, io::Result<Outcome>);

enum Source {
    Stream(RawReader),
    Ranges {
        source: RangeSource,
        /// File offset of the next range to hand out.
        next: u64,
        /// Bytes per range.
        block: u64,
    },
}

pub struct Engine {
    source: Source,
    regs: Vec<Searcher>,
    /// With several patterns: strings one of which any match of any of
    /// them contains. A chunk without them is skipped for all patterns
    /// after one search instead of one per pattern.
    union: Option<Required>,
    group_lens: Vec<usize>,
    caps: Vec<Scratch>,
    max_lines: Option<usize>,
    encoding: Encoding,
    lossy: bool,
    batch: usize,
    threads: usize,
    /// A round ends after this many chunks or this many bytes of ranges,
    /// whichever comes first.
    round_chunks: usize,
    round_bytes: u64,
    /// Chunks the next round may have; grows to `round_chunks`.
    ramp: usize,
    /// Whether ranges may still be made longer (see [`BLOCK_ADAPT`]).
    adapt: bool,
    /// Buffers of finished chunks, for reuse.
    pool: Mutex<Vec<Vec<u8>>>,
    pool_cap: usize,
    /// Bytes into the next chunk's core where each pattern resumes.
    carry: Vec<usize>,
    /// Per pattern, how often a match was too long for its window.
    oversize: Vec<AtomicU32>,
    /// Where in the file the next chunk's core starts.
    base: Place,
    cur: Option<ChunkState>,
    queue: VecDeque<ChunkState>,
    eof: bool,
    err: Option<io::Error>,
}

/// The read-only state the workers of a round share.
struct Shared<'a> {
    regs: &'a [Searcher],
    union: Option<&'a Required>,
    oversize: &'a [AtomicU32],
    pool: &'a Mutex<Vec<Vec<u8>>>,
    pool_cap: usize,
    max_lines: Option<usize>,
    encoding: Encoding,
    lossy: bool,
    /// Sequence number of the first chunk that failed; later chunks are
    /// not worth searching.
    stop_at: AtomicUsize,
}

impl Shared<'_> {
    fn take_buffer(&self) -> Vec<u8> {
        lock(self.pool).pop().unwrap_or_default()
    }

    fn give_buffer(&self, buf: Vec<u8>) {
        let mut pool = lock(self.pool);
        if pool.len() < self.pool_cap {
            pool.push(buf);
        }
    }

    /// Prepare one chunk and search it with every pattern from the start
    /// of its core. `rereadable` says the chunk can be produced again if a
    /// scan turns out to need redoing.
    fn scan(
        &self,
        raw: RawChunk,
        caps: &mut [Scratch],
        rereadable: bool,
    ) -> io::Result<(Outcome, Option<Vec<u8>>)> {
        let chunk = prepare(raw, self.lossy, self.encoding, self.max_lines)?;
        if no_match_possible(self.union, &chunk) {
            let scanned = Scanned {
                len: chunk.data().len(),
                core_start: chunk.core_start,
                core_end: chunk.core_end,
                core: chunk.core,
                last: chunk.last,
                undecodable: chunk.undecodable,
                chunk: None,
                pats: Vec::new(),
            };
            return Ok((
                Outcome::Scanned(Box::new(scanned)),
                Some(chunk.into_buffer()),
            ));
        }
        let mut scans: Vec<Scan> = self
            .regs
            .iter()
            .zip(self.oversize)
            .zip(caps)
            .map(|((re, oversize), caps)| {
                let mut count = oversize.load(Ordering::Relaxed);
                let scan = Scan::speculative(&chunk, re, self.max_lines, caps, &mut count);
                oversize.fetch_max(count, Ordering::Relaxed);
                scan
            })
            .collect();
        let hay = chunk.data();
        let len = hay.len();
        let any = scans.iter().any(|s| s.hits.len() > 0);
        if !any {
            scans.clear();
        }
        let pieces: Vec<Pieces> = scans.iter().map(|s| s.hits.pieces(hay)).collect();
        let keep = any
            && (pieces.iter().any(|p| share_chunk(p.bytes, len))
                || (!rereadable && scans.iter().any(Scan::may_need_rescan)));
        let pats = scans
            .into_iter()
            .zip(&pieces)
            .map(|(mut scan, pieces)| {
                let text = (!keep).then(|| scan.hits.compact(hay, pieces));
                (scan, text)
            })
            .collect();
        let mut scanned = Scanned {
            len,
            core_start: chunk.core_start,
            core_end: chunk.core_end,
            core: chunk.core,
            last: chunk.last,
            undecodable: chunk.undecodable,
            chunk: None,
            pats,
        };
        let spare = if keep {
            scanned.chunk = Some(chunk);
            None
        } else {
            Some(chunk.into_buffer())
        };
        Ok((Outcome::Scanned(Box::new(scanned)), spare))
    }

    fn report(&self, seq: usize, outcome: io::Result<Outcome>, tx: &SyncSender<Report>) -> bool {
        let ends_scan = match &outcome {
            Err(_) => true,
            Ok(Outcome::Scanned(scanned)) => scanned.undecodable.is_some(),
            Ok(Outcome::Empty) => false,
        };
        if ends_scan {
            self.stop_at.fetch_min(seq, Ordering::Relaxed);
        }
        tx.send((seq, outcome)).is_ok()
    }

    fn stopped(&self) -> bool {
        self.stop_at.load(Ordering::Relaxed) != usize::MAX
    }

    /// Whether chunk `seq` comes after one that failed, so that nobody
    /// will look at its result.
    fn unwanted(&self, seq: usize) -> bool {
        seq > self.stop_at.load(Ordering::Relaxed)
    }

    /// Called by a worker for every chunk it is handed.
    fn handed(&self, seq: usize) {
        assert!(
            seq < WORKER_FAULT.load(Ordering::Relaxed),
            "file_re worker fault requested by a test"
        );
    }
}

fn thread_error() -> io::Error {
    io::Error::other("a file_re worker thread stopped unexpectedly")
}

impl Engine {
    /// `regs` are the patterns to search for; a `Searcher` is a cheap handle.
    pub fn new(input: Opened, regs: Vec<Searcher>, options: &Options) -> Self {
        let threads = match options.threads {
            0 => thread::available_parallelism().map_or(1, |n| n.get()),
            n => n,
        };
        let base = BLOCK_SIZE.load(Ordering::Relaxed).max(1);
        let adapt = BLOCK_ADAPT.load(Ordering::Relaxed);
        let chunked = threads > 1 && options.max_lines.is_some();
        let per_round = threads.saturating_mul(ROUND_CHUNKS_PER_THREAD);
        // The memory limit is spread over the threads. Chunks larger than
        // the default would only fall out of the CPU cache, so a generous
        // limit buys more chunks per round instead.
        let (block, round_chunks) = match options.max_memory {
            Some(limit) => {
                let block = (limit / threads).max(MIN_LIMITED_BLOCK).min(base);
                (block, (limit / block).clamp(threads, per_round))
            }
            None => (base, per_round),
        };
        let pool_cap = if chunked { round_chunks } else { 2 };
        let wide = |n: usize| u64::try_from(n).unwrap_or(u64::MAX);
        let round_bytes = wide(block).saturating_mul(wide(round_chunks));
        let source = match (input, options.max_lines) {
            (Opened::Plain(file, size), Some(n))
                if chunked && size > 0 && RangeSource::SUPPORTED =>
            {
                Source::Ranges {
                    source: RangeSource::new(file, size, n),
                    next: 0,
                    block: wide(block),
                }
            }
            (Opened::Plain(file, size), max_lines) => Source::Stream(RawReader::new(
                Box::new(file),
                Some(size),
                max_lines,
                block,
                adapt,
            )),
            (Opened::Stream(reader), max_lines) => {
                Source::Stream(RawReader::new(reader, None, max_lines, block, adapt))
            }
        };
        let group_lens: Vec<usize> = regs.iter().map(Searcher::group_len).collect();
        let union = (regs.len() > 1).then(|| Required::union(&regs)).flatten();
        Self {
            source,
            union,
            caps: regs.iter().map(Searcher::scratch).collect(),
            carry: vec![0; regs.len()],
            oversize: regs.iter().map(|_| AtomicU32::new(0)).collect(),
            group_lens,
            regs,
            max_lines: options.max_lines,
            encoding: options.encoding,
            lossy: options.lossy,
            batch: options.batch.max(1),
            threads,
            round_chunks,
            round_bytes,
            ramp: threads,
            adapt,
            pool: Mutex::new(Vec::new()),
            pool_cap,
            base: Place::default(),
            cur: None,
            queue: VecDeque::new(),
            eof: false,
            err: None,
        }
    }

    /// The next match in file order that is already available. Matches are
    /// ordered by start; patterns that match at the same position come out
    /// in pattern order. `None` means [`Engine::advance`] has to run.
    pub fn pop_ready(&mut self) -> Option<Hit> {
        loop {
            if self.cur.is_none() {
                self.cur = Some(self.queue.pop_front()?);
            }
            let state = self.cur.as_mut()?;
            let mut best: Option<(usize, usize)> = None;
            for (pattern, pat) in state.pats.iter().enumerate() {
                match pat.next_start() {
                    Some(start) => {
                        if best.is_none_or(|(least, _)| start < least) {
                            best = Some((start, pattern));
                        }
                    }
                    // Its next match could come before the others'.
                    None if pat.cursor.is_some() => return None,
                    None => {}
                }
            }
            if let Some((_, pattern)) = best {
                let pat = &mut state.pats[pattern];
                let block = pat.block.clone()?;
                let index = pat.head;
                pat.head += 1;
                return Some(Hit {
                    pattern,
                    block,
                    index,
                });
            }
            // Every pattern is done with this chunk. Unless a block shares
            // its text, reuse the allocation.
            if let Some(ChunkState { chunk, pats }) = self.cur.take() {
                drop(pats);
                if let Some(Ok(chunk)) = chunk.map(Arc::try_unwrap) {
                    let mut pool = lock(&self.pool);
                    if pool.len() < self.pool_cap {
                        pool.push(chunk.into_buffer());
                    }
                }
            }
        }
    }

    /// Do the work needed before [`Engine::pop_ready`] can make progress:
    /// search further into the current chunk or read more of the file.
    /// Returns `false` at the end of the file. This is the part worth
    /// running without the GIL.
    pub fn advance(&mut self) -> io::Result<bool> {
        if self
            .cur
            .as_ref()
            .is_some_and(|s| s.pats.iter().any(PatState::needs_refill))
        {
            self.refill();
            return Ok(true);
        }
        if self.cur.is_some() || !self.queue.is_empty() {
            return Ok(true);
        }
        if self.eof {
            return match self.err.take() {
                Some(e) => Err(e),
                None => Ok(false),
            };
        }
        let read = if self.threads > 1 && self.max_lines.is_some() {
            self.run_round()
        } else {
            self.read_inline()
        };
        // The scan ends at the first error: what follows it in the file
        // could not be placed any more.
        if let Err(e) = read {
            self.fail(e);
        }
        Ok(true)
    }

    /// Search on in the current chunk for every pattern that has run out of
    /// ready matches.
    fn refill(&mut self) {
        let Some(state) = self.cur.as_mut() else {
            return;
        };
        let Some(chunk) = state.chunk.as_ref() else {
            return;
        };
        for (p, pat) in state.pats.iter_mut().enumerate() {
            if !pat.needs_refill() {
                continue;
            }
            let Some(cursor) = pat.cursor.as_mut() else {
                continue;
            };
            let mut hits = Hits::new(self.group_lens[p]);
            cursor.oversize = self.oversize[p].load(Ordering::Relaxed);
            let done = cursor.fill(
                chunk,
                &self.regs[p],
                self.max_lines,
                &mut self.caps[p],
                &mut hits,
                self.batch,
            );
            self.oversize[p].store(cursor.oversize, Ordering::Relaxed);
            if done {
                self.carry[p] = cursor.carry_out(chunk);
                pat.cursor = None;
            }
            pat.block = Some(Arc::new(MatchBlock::new(chunk, hits)));
            pat.head = 0;
        }
    }

    /// Give a chunk read on this thread its place in the file and wrap it
    /// for sharing.
    fn place(&mut self, mut chunk: Chunk) -> Arc<Chunk> {
        chunk.base = self.base;
        self.base.advance(chunk.core);
        if chunk.last {
            self.eof = true;
        }
        Arc::new(chunk)
    }

    /// Read the next chunk on this thread. Inline scans always read a
    /// stream.
    fn read_prepared(&mut self) -> io::Result<Option<Chunk>> {
        let Source::Stream(reader) = &mut self.source else {
            self.eof = true;
            return Ok(None);
        };
        if let Some(buf) = lock(&self.pool).pop() {
            reader.recycle(buf);
        }
        match reader.next_chunk()? {
            Some(raw) => prepare(raw, self.lossy, self.encoding, self.max_lines).map(Some),
            None => {
                self.eof = true;
                Ok(None)
            }
        }
    }

    /// Read one chunk on this thread and start scanning it.
    fn read_inline(&mut self) -> io::Result<()> {
        let Some(chunk) = self.read_prepared()? else {
            return Ok(());
        };
        let failure = chunk.undecodable.map(|u| u.error(self.base));
        self.start_inline(chunk);
        if let Some(e) = failure {
            self.fail(e);
        }
        Ok(())
    }

    /// Start scanning a chunk read on this thread.
    fn start_inline(&mut self, chunk: Chunk) {
        if no_match_possible(self.union.as_ref(), &chunk) {
            // Same bookkeeping as for a chunk every pattern searched in
            // vain, without searching.
            self.base.advance(chunk.core);
            self.eof |= chunk.last;
            let core_len = chunk.core_end - chunk.core_start;
            for carry in &mut self.carry {
                *carry = carry.saturating_sub(core_len);
            }
            let mut pool = lock(&self.pool);
            if pool.len() < self.pool_cap {
                pool.push(chunk.into_buffer());
            }
            return;
        }
        let chunk = self.place(chunk);
        if self.threads > 1 && self.regs.len() > 1 {
            // A single chunk (whole-file mode): spread the patterns.
            let pats = self.scan_patterns_in_parallel(&chunk);
            self.cur = Some(ChunkState { chunk: None, pats });
            return;
        }
        let pats = (0..self.regs.len())
            .map(|p| PatState {
                block: None,
                head: 0,
                cursor: Some(Cursor::new(&chunk, self.carry[p], 0)),
            })
            .collect();
        self.cur = Some(ChunkState {
            chunk: Some(chunk),
            pats,
        });
        self.refill();
    }

    /// Search one shared chunk with every pattern, using up to `threads`
    /// threads. Threads that cannot be started are simply done without:
    /// this thread works through the patterns as well.
    fn scan_patterns_in_parallel(&self, chunk: &Arc<Chunk>) -> Vec<PatState> {
        let (regs, group_lens, max_lines) = (&self.regs, &self.group_lens, self.max_lines);
        let scan = |p: usize, re: &Searcher| {
            let mut caps = re.scratch();
            let mut cursor = Cursor::new(chunk, 0, 0);
            let mut hits = Hits::new(group_lens[p]);
            while !cursor.fill(chunk, re, max_lines, &mut caps, &mut hits, usize::MAX) {}
            hits
        };
        let next = AtomicUsize::new(0);
        let work = || {
            let mut found = Vec::new();
            loop {
                let p = next.fetch_add(1, Ordering::Relaxed);
                let Some(re) = regs.get(p) else {
                    return found;
                };
                found.push((p, scan(p, re)));
            }
        };
        let helpers = self.threads.min(regs.len()).saturating_sub(1);
        let mut found = thread::scope(|scope| {
            let handles: Vec<_> = (0..helpers)
                .filter_map(|_| thread::Builder::new().spawn_scoped(scope, work).ok())
                .collect();
            let mut found = work();
            for handle in handles {
                // A helper that died is covered below: its patterns are
                // searched again on this thread.
                found.extend(handle.join().unwrap_or_default());
            }
            found
        });
        found.sort_by_key(|(p, _)| *p);
        let mut found = found.into_iter().peekable();
        regs.iter()
            .enumerate()
            .map(|(p, re)| {
                let hits = match found.next_if(|(q, _)| *q == p) {
                    Some((_, hits)) => hits,
                    None => scan(p, re),
                };
                PatState::complete(MatchBlock::new(chunk, hits), 0)
            })
            .collect()
    }

    /// Match every pattern anchored at the start of the file and return the
    /// first pattern's match. Only valid on a fresh engine.
    pub fn match_start(&mut self) -> io::Result<Option<Hit>> {
        let Some(chunk) = self.read_prepared()? else {
            return Ok(None);
        };
        if let Some(undecodable) = chunk.undecodable {
            if chunk.core_start >= chunk.core_end {
                // The start of the file is not decided before the text
                // that cannot be decoded.
                return Err(undecodable.error(self.base));
            }
        }
        let chunk = self.place(chunk);
        self.eof = true;
        let mut cursor = Cursor::new(&chunk, 0, 0);
        let mut hits = Hits::new(self.group_lens[0]);
        let caps = &mut self.caps[0];
        let found = cursor.match_start(&chunk, &self.regs[0], self.max_lines, caps);
        Ok(found.map(|found| {
            hits.push(found, caps);
            Hit {
                pattern: 0,
                block: Arc::new(MatchBlock::new(&chunk, hits)),
                index: 0,
            }
        }))
    }

    /// Read and search one round of chunks on scoped threads, then queue
    /// their matches in file order.
    fn run_round(&mut self) -> io::Result<()> {
        let workers = self.threads;
        let round_chunks = self.ramp.min(self.round_chunks);
        self.ramp = round_chunks.saturating_mul(2);
        let round_bytes = self.round_bytes;
        let shared = Shared {
            regs: &self.regs,
            union: self.union.as_ref(),
            oversize: &self.oversize,
            pool: &self.pool,
            pool_cap: self.pool_cap,
            max_lines: self.max_lines,
            encoding: self.encoding,
            lossy: self.lossy,
            stop_at: AtomicUsize::new(usize::MAX),
        };
        let shared = &shared;
        // Room for every report of the round, so that a worker never has to
        // wait for this thread to wake up and take one.
        let (res_tx, res_rx) = sync_channel::<Report>(round_chunks);
        let mut reports: Vec<Report> = Vec::new();
        // A worker that panicked: whatever it was working on is lost.
        let mut died = false;
        let wide = |n: usize| u64::try_from(n).unwrap_or(u64::MAX);

        // Offset and length of the round's ranges, for chunks that are
        // read again.
        let mut ranges = (0u64, 0u64);
        // `Ok(true)` when the round reached the end of the file.
        let read_result = match &mut self.source {
            Source::Ranges {
                source,
                next,
                block,
            } => {
                let source = &*source;
                if self.adapt && *next == 0 {
                    *block = (*block).max(source.overlap_estimate()?);
                }
                let (first, width) = (*next, (*block).max(1));
                ranges = (first, width);
                // Longer ranges mean fewer of them per round, but never
                // fewer than there are workers.
                let wanted = source.size().saturating_sub(first).div_ceil(width);
                let allowed = (round_bytes / width)
                    .max(wide(workers))
                    .min(wide(round_chunks));
                let count = usize::try_from(wanted.min(allowed)).unwrap_or(round_chunks);
                *next = first.saturating_add(wide(count).saturating_mul(width));
                let done = *next >= source.size();
                let claimed = AtomicUsize::new(0);
                let claimed = &claimed;
                let work = move |res_tx: SyncSender<Report>| {
                    let mut caps: Vec<Scratch> =
                        shared.regs.iter().map(Searcher::scratch).collect();
                    let mut buf = shared.take_buffer();
                    loop {
                        // Ranges are claimed in order, so once one is
                        // unwanted all later ones are. A range claimed
                        // before the one that failed is still reported:
                        // its matches come before the error.
                        let k = claimed.fetch_add(1, Ordering::Relaxed);
                        if k >= count {
                            shared.give_buffer(buf);
                            return;
                        }
                        shared.handed(k);
                        if shared.unwanted(k) {
                            shared.give_buffer(buf);
                            return;
                        }
                        let lo = first.saturating_add(wide(k).saturating_mul(width));
                        let hi = lo.saturating_add(width);
                        let outcome = match source.read_range(lo, hi, std::mem::take(&mut buf)) {
                            Ok(Ok(raw)) => shared.scan(raw, &mut caps, true).map(|(o, spare)| {
                                buf = spare.unwrap_or_else(|| shared.take_buffer());
                                o
                            }),
                            Ok(Err(unused)) => {
                                buf = unused;
                                Ok(Outcome::Empty)
                            }
                            Err(e) => Err(e),
                        };
                        if !shared.report(k, outcome, &res_tx) {
                            return;
                        }
                    }
                };
                thread::scope(|scope| {
                    let handles: Vec<_> = (0..workers)
                        .filter_map(|_| {
                            let res_tx = res_tx.clone();
                            thread::Builder::new()
                                .name("file_re-worker".into())
                                .spawn_scoped(scope, move || work(res_tx))
                                .ok()
                        })
                        .collect();
                    drop(res_tx);
                    reports.extend(res_rx.iter());
                    let started = handles.len();
                    for handle in handles {
                        died |= handle.join().is_err();
                    }
                    if started == 0 {
                        return Err(io::Error::other("could not start a file_re worker thread"));
                    }
                    Ok(done)
                })
            }
            Source::Stream(reader) => {
                let (raw_tx, raw_rx) = sync_channel::<(usize, RawChunk)>(workers);
                // Every worker owns a share of the receiving end. When the
                // last worker is gone, however it went, the channel closes
                // and the reader stops waiting for room in it.
                let raw_rx = Arc::new(Mutex::new(raw_rx));
                let read = move || -> io::Result<bool> {
                    let mut sent = 0u64;
                    for seq in 0..round_chunks {
                        if shared.stopped() || (sent >= round_bytes && seq >= workers) {
                            break;
                        }
                        reader.recycle(shared.take_buffer());
                        let Some(raw) = reader.next_chunk()? else {
                            return Ok(true);
                        };
                        let last = raw.last();
                        sent = sent.saturating_add(wide(raw.len()));
                        if raw_tx.send((seq, raw)).is_err() {
                            // No worker is left to search the chunk.
                            return Err(thread_error());
                        }
                        if last {
                            return Ok(true);
                        }
                    }
                    Ok(false)
                };
                let work = move |res_tx: SyncSender<Report>, raw_rx: Arc<Mutex<Receiver<_>>>| {
                    let mut caps: Vec<Scratch> =
                        shared.regs.iter().map(Searcher::scratch).collect();
                    loop {
                        let message = lock(&raw_rx).recv();
                        let Ok((seq, raw)) = message else {
                            return;
                        };
                        shared.handed(seq);
                        if shared.unwanted(seq) {
                            continue;
                        }
                        let outcome = shared.scan(raw, &mut caps, false).map(|(o, spare)| {
                            if let Some(buf) = spare {
                                shared.give_buffer(buf);
                            }
                            o
                        });
                        if !shared.report(seq, outcome, &res_tx) {
                            return;
                        }
                    }
                };
                thread::scope(|scope| {
                    let reader_handle = thread::Builder::new()
                        .name("file_re-reader".into())
                        .spawn_scoped(scope, read)?;
                    let handles: Vec<_> = (0..workers)
                        .filter_map(|_| {
                            let res_tx = res_tx.clone();
                            let raw_rx = raw_rx.clone();
                            thread::Builder::new()
                                .name("file_re-worker".into())
                                .spawn_scoped(scope, move || work(res_tx, raw_rx))
                                .ok()
                        })
                        .collect();
                    drop(res_tx);
                    drop(raw_rx);
                    reports.extend(res_rx.iter());
                    let started = handles.len();
                    for handle in handles {
                        died |= handle.join().is_err();
                    }
                    let read_result = reader_handle.join().unwrap_or_else(|_| Err(thread_error()));
                    if started == 0 {
                        return Err(io::Error::other("could not start a file_re worker thread"));
                    }
                    read_result
                })
            }
        };

        reports.sort_by_key(|(seq, _)| *seq);
        let mut expected = 0usize;
        // Bytes of overlap the round's chunks carried.
        let mut overlap = 0usize;
        for (seq, outcome) in reports {
            if seq != expected {
                // A chunk went missing; only possible if a worker died.
                self.fail(thread_error());
                return Ok(());
            }
            expected += 1;
            match outcome {
                Ok(Outcome::Scanned(scanned)) => {
                    overlap = overlap.saturating_add(scanned.len.saturating_sub(scanned.core_end));
                    let lo = ranges.0.saturating_add(wide(seq).saturating_mul(ranges.1));
                    let range = lo..lo.saturating_add(ranges.1);
                    let failure = scanned.undecodable.map(|u| u.error(self.base));
                    if let Err(e) = self.queue_scanned(*scanned, range) {
                        self.fail(e);
                        return Ok(());
                    }
                    if let Some(e) = failure {
                        // Chunks after this one were not wanted.
                        self.fail(e);
                        return Ok(());
                    }
                }
                Ok(Outcome::Empty) => {}
                Err(e) => {
                    self.fail(e);
                    return Ok(());
                }
            }
        }
        if died {
            // The chunk it had was the last of the round, or came after
            // one that was skipped.
            self.fail(thread_error());
            return Ok(());
        }
        if let (Source::Ranges { block, .. }, true) = (&mut self.source, self.adapt) {
            // The estimate the ranges were sized by can be off: lines get
            // longer further into a file.
            if let Some(average) = overlap.checked_div(expected) {
                *block = (*block).max(wide(average));
            }
        }
        match read_result {
            Ok(true) => self.eof = true,
            Ok(false) if expected == 0 => self.fail(thread_error()),
            Ok(false) => {}
            Err(e) => self.fail(e),
        }
        Ok(())
    }

    /// Remember an error to raise once the matches before it are consumed.
    fn fail(&mut self, e: io::Error) {
        self.eof = true;
        self.err.get_or_insert(e);
    }

    /// Put one searched chunk in the queue, repairing each pattern's scan
    /// if it has to resume past the start of the core. `range` is the
    /// part of the file the chunk was read for, when it was read by range.
    fn queue_scanned(&mut self, scanned: Scanned, range: Range<u64>) -> io::Result<()> {
        let Scanned {
            len: _,
            core_start,
            core_end,
            core: core_size,
            last,
            undecodable: _,
            chunk,
            pats,
        } = scanned;
        let base = self.base;
        self.base.advance(core_size);
        self.eof |= last;
        let core = core_start..core_end;
        if pats.is_empty() {
            // Nothing starts in this core, whatever the resume position.
            for carry in &mut self.carry {
                *carry = carry.saturating_sub(core.len());
            }
            return Ok(());
        }
        let mut chunk = chunk.map(|mut chunk| {
            chunk.base = base;
            Arc::new(chunk)
        });
        let mut states = Vec::with_capacity(pats.len());
        for (p, (mut scan, text)) in pats.into_iter().enumerate() {
            let state = match scan.repair(self.carry[p], core.clone()) {
                Repair::Skip(skip, carry) => {
                    self.carry[p] = carry;
                    let text = match (text, &chunk) {
                        (Some(text), _) => Text::Excerpt(text),
                        // The chunk was kept in case it had to be searched
                        // again; the matches should not keep it any longer
                        // unless they are most of it.
                        (None, Some(chunk)) => {
                            let hay = chunk.data();
                            let pieces = scan.hits.pieces(hay);
                            if share_chunk(pieces.bytes, hay.len()) {
                                Text::Whole(chunk.clone())
                            } else {
                                Text::Excerpt(scan.hits.compact(hay, &pieces))
                            }
                        }
                        (None, None) => return Err(thread_error()),
                    };
                    let block = MatchBlock {
                        text,
                        hits: scan.hits,
                        base,
                    };
                    PatState::complete(block, skip)
                }
                Repair::Rescan => {
                    // Rare: fetch the text again if it was not kept.
                    let chunk = match &chunk {
                        Some(chunk) => chunk,
                        None => {
                            let Source::Ranges { source, .. } = &self.source else {
                                return Err(thread_error());
                            };
                            let buf = lock(&self.pool).pop().unwrap_or_default();
                            let raw = source
                                .read_range(range.start, range.end, buf)?
                                .map_err(|_| thread_error())?;
                            let mut again =
                                prepare(raw, self.lossy, self.encoding, self.max_lines)?;
                            again.base = base;
                            chunk.insert(Arc::new(again))
                        }
                    };
                    let mut oversize = self.oversize[p].load(Ordering::Relaxed);
                    let scan = Scan::from(
                        chunk,
                        &self.regs[p],
                        self.max_lines,
                        &mut self.caps[p],
                        &mut oversize,
                        self.carry[p],
                    );
                    self.carry[p] = scan.carry;
                    PatState::complete(MatchBlock::new(chunk, scan.hits), 0)
                }
            };
            states.push(state);
        }
        self.queue.push_back(ChunkState {
            chunk,
            pats: states,
        });
        Ok(())
    }
}

/// Whether the strings in `union` rule out a match of every pattern that
/// starts in the core of `chunk`.
fn no_match_possible(union: Option<&Required>, chunk: &Chunk) -> bool {
    union.is_some_and(|union| union.next_reach(chunk.data(), chunk.core_start).is_none())
}

fn lock<T>(mutex: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}
