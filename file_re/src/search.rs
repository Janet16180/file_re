//! The single-match search the scanner is built on.
//!
//! [`Searcher::search`] returns what the regex engine's leftmost-first
//! search returns. For most patterns it simply calls the engine. Patterns
//! that always start with one literal string and are *one-pass* get a
//! shortcut: the engine would find such a match with a forward scan for
//! its end, a reverse scan for its start and a third pass for the groups,
//! whereas here a substring search finds the candidates and a one-pass
//! automaton anchored at a candidate yields the match and its groups
//! together. Every match starts with the literal, so trying its
//! occurrences from left to right finds the leftmost match, and an
//! anchored leftmost-first search at a given position has one answer
//! whichever automaton computes it.
//!
//! [`Required`] is a different kind of help, for patterns that do not start
//! with a literal but must *contain* one, such as `^.*ERROR.*$`. The regex
//! engine has to run its automaton over every byte for those. Knowing that
//! every match contains one of a few strings lets the scanner find the
//! places where a match is possible with a substring search and skip the
//! text in between (see `Cursor::next` in [`crate::scanner`]).

use aho_corasick::{AhoCorasick, MatchKind};
use memchr::memmem;
use regex_automata::dfa::onepass;
use regex_automata::meta::Regex;
use regex_automata::nfa::thompson;
use regex_automata::util::captures::Captures;
use regex_automata::{Anchored, Input, Match, PatternID};
use regex_syntax::hir::literal::{ExtractKind, Extractor};
use regex_syntax::hir::{Hir, HirKind};
use std::ops::Range;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;

/// Candidates that may fail in one search before it is handed to the
/// engine instead.
const MAX_FAILS_PER_SEARCH: u32 = 32;

/// The shortcut is given up for good once this many candidates failed and
/// failures outnumber matches by [`FAIL_RATIO`]: a failed candidate can
/// cost a long scan, which the engine's own search avoids.
const FAILS_BEFORE_JUDGING: u64 = 4096;
const FAIL_RATIO: u64 = 8;

/// Matches a thread counts on its own before adding them to the count the
/// judging goes by.
const MATCHES_PER_REPORT: u64 = 1024;

struct Shortcut {
    /// Every match starts with this.
    finder: memmem::Finder<'static>,
    dfa: onepass::DFA,
    disabled: AtomicBool,
    fails: AtomicU64,
    matches: AtomicU64,
}

/// Strings of which every match contains at least one.
pub struct Required {
    finder: Finder,
    /// Length of the shortest string.
    min_len: usize,
    literals: Vec<Vec<u8>>,
}

enum Finder {
    One(Box<memmem::Finder<'static>>),
    Many(AhoCorasick),
    /// A large set of short and long strings, looked for separately.
    Split {
        short: AhoCorasick,
        long: AhoCorasick,
        /// Length of the longest short string.
        longest_short: usize,
    },
}

/// Strings of fewer bytes than this are "short".
///
/// The multi-string search filters positions by the first few bytes of
/// every string: as many as the shortest string has, up to this many. One
/// two-byte string among thirty therefore has all thirty filtered by two
/// bytes, and in text where those are common nearly every hit of the
/// filter is a false alarm that costs a comparison.
const LONG: usize = 4;

/// A set of more strings than this that has both short and long ones is
/// searched as two sets. That reads the text twice but lets the long
/// strings be filtered by more bytes. With fewer strings the filter has
/// few false alarms either way and one pass is faster.
const SPLIT_OVER: usize = 20;

/// Start of the leftmost occurrence in `hay[from..end]`.
fn leftmost(ac: &AhoCorasick, hay: &[u8], from: usize, end: usize) -> Option<usize> {
    let input = aho_corasick::Input::new(hay).span(from..end);
    Some(ac.try_find(input).ok()??.start())
}

/// A larger set of required strings than this is not used: finding them
/// stops being much cheaper than running the pattern.
const MAX_REQUIRED: usize = 64;

/// The same limit for the strings of all the patterns of a scan together.
const MAX_UNION: usize = 256;

/// Strings shorter than this occur too often to be worth looking for.
const MIN_REQUIRED_LEN: usize = 2;

impl Required {
    /// Work out a set of required strings for `hir`, if it has a useful
    /// one.
    fn build(hir: &Hir) -> Option<Self> {
        Self::from_literals(required_literals(hir)?)
    }

    fn from_literals(literals: Vec<Vec<u8>>) -> Option<Self> {
        let min_len = literals.iter().map(Vec::len).min()?;
        let build = |strings: &[&Vec<u8>]| {
            AhoCorasick::builder()
                .match_kind(MatchKind::LeftmostFirst)
                .build(strings)
                .ok()
        };
        let all: Vec<&Vec<u8>> = literals.iter().collect();
        let (short, long): (Vec<&Vec<u8>>, Vec<&Vec<u8>>) =
            all.iter().partition(|literal| literal.len() < LONG);
        let split = all.len() > SPLIT_OVER && !short.is_empty() && !long.is_empty();
        let finder = match literals.as_slice() {
            [one] => Finder::One(Box::new(memmem::Finder::new(one).into_owned())),
            _ if split => Finder::Split {
                longest_short: short.iter().map(|literal| literal.len()).max()?,
                short: build(&short)?,
                long: build(&long)?,
            },
            _ => Finder::Many(build(&all)?),
        };
        Some(Self {
            finder,
            min_len,
            literals,
        })
    }

    /// Strings of which every match of *any* of `searchers` contains one,
    /// if each of them has such a set and together they are few enough. A
    /// text with none of these strings has no match for any of them.
    pub fn union(searchers: &[Searcher]) -> Option<Self> {
        let mut all: Vec<Vec<u8>> = Vec::new();
        for searcher in searchers {
            for literal in &searcher.contained.as_ref()?.literals {
                if !all.contains(literal) {
                    all.push(literal.clone());
                }
            }
        }
        (all.len() <= MAX_UNION).then(|| Self::from_literals(all))?
    }

    /// An index that every match starting at or after `from` reaches: such
    /// a match ends after it. `None` means there is no such match at all.
    pub fn next_reach(&self, hay: &[u8], from: usize) -> Option<usize> {
        if from > hay.len() {
            return None;
        }
        // The leftmost occurrence of any of the strings. Every occurrence
        // a later match could contain starts at or after it, and so ends
        // at least `min_len` bytes after its start.
        let start = match &self.finder {
            Finder::One(finder) => from + finder.find(&hay[from..])?,
            Finder::Many(ac) => leftmost(ac, hay, from, hay.len())?,
            Finder::Split {
                short,
                long,
                longest_short,
            } => {
                let long = leftmost(long, hay, from, hay.len());
                // A short string that starts before the long one ends
                // before this.
                let end = long.map_or(hay.len(), |start| {
                    start.saturating_add(*longest_short).min(hay.len())
                });
                let short = leftmost(short, hay, from, end);
                match (long, short) {
                    (Some(long), Some(short)) => long.min(short),
                    (long, short) => long.or(short)?,
                }
            }
        };
        Some(start + self.min_len - 1)
    }
}

/// The best set of strings, one of which every match of `hir` contains.
fn required_literals(hir: &Hir) -> Option<Vec<Vec<u8>>> {
    // Longer strings are rarer; among equals, fewer strings search faster.
    fn better(a: &[Vec<u8>], b: &[Vec<u8>]) -> bool {
        let key = |set: &[Vec<u8>]| {
            (
                set.iter().map(Vec::len).min().unwrap_or(0),
                usize::MAX - set.len(),
            )
        };
        key(a) > key(b)
    }
    // What every match of `hir` starts with is also something it contains.
    let own = {
        let mut extractor = Extractor::new();
        extractor
            .kind(ExtractKind::Prefix)
            .limit_total(MAX_REQUIRED);
        extractor
            .extract(hir)
            .literals()
            .map(|lits| {
                lits.iter()
                    .map(|l| l.as_bytes().to_vec())
                    .collect::<Vec<_>>()
            })
            .filter(|set| {
                !set.is_empty()
                    && set.len() <= MAX_REQUIRED
                    && set.iter().all(|l| l.len() >= MIN_REQUIRED_LEN)
            })
    };
    let inner = match hir.kind() {
        // Every part of a concatenation is in every match: take the best.
        HirKind::Concat(subs) => subs
            .iter()
            .filter_map(required_literals)
            .reduce(|best, set| if better(&set, &best) { set } else { best }),
        HirKind::Capture(cap) => required_literals(&cap.sub),
        HirKind::Repetition(rep) if rep.min >= 1 => required_literals(&rep.sub),
        // A match is one of the alternatives: all of them must contribute.
        HirKind::Alternation(subs) => subs
            .iter()
            .map(required_literals)
            .try_fold(Vec::new(), |mut all, set| {
                all.extend(set?);
                Some(all)
            })
            .filter(|all| all.len() <= MAX_REQUIRED),
        _ => None,
    };
    match (own, inner) {
        (Some(a), Some(b)) => Some(if better(&b, &a) { b } else { a }),
        (a, b) => a.or(b),
    }
}

/// A compiled pattern ready to search with. Cloning is cheap.
#[derive(Clone)]
pub struct Searcher {
    re: Regex,
    shortcut: Option<Arc<Shortcut>>,
    /// Strings every match contains one of, if known.
    contained: Option<Arc<Required>>,
    /// `contained`, when the scanner should jump between its occurrences.
    required: Option<Arc<Required>>,
}

/// Per-thread working memory for one [`Searcher`]. After a successful
/// search it holds the group spans of the match.
pub struct Scratch {
    pub caps: Captures,
    onepass: Option<onepass::Cache>,
    /// Matches the shortcut found since they were last added to its
    /// count. Kept here so that threads matching side by side do not all
    /// write to one counter for every match.
    matched: u64,
}

impl Searcher {
    /// `hir` must be what `re` was built from.
    pub fn new(re: Regex, hir: Option<&Hir>) -> Self {
        let shortcut = hir.and_then(|hir| Shortcut::build(&re, hir)).map(Arc::new);
        let contained = hir.and_then(Required::build).map(Arc::new);
        // A pattern the shortcut handles already jumps from one candidate
        // to the next.
        let required = contained.clone().filter(|_| shortcut.is_none());
        Self {
            re,
            shortcut,
            contained,
            required,
        }
    }

    pub fn regex(&self) -> &Regex {
        &self.re
    }

    /// Strings every match contains one of, when that is known and useful.
    pub fn required(&self) -> Option<&Required> {
        self.required.as_deref()
    }

    /// Number of groups, counting group 0.
    pub fn group_len(&self) -> usize {
        self.re.group_info().group_len(PatternID::ZERO)
    }

    pub fn scratch(&self) -> Scratch {
        Scratch {
            caps: self.re.create_captures(),
            onepass: self.shortcut.as_ref().map(|s| s.dfa.create_cache()),
            matched: 0,
        }
    }

    /// The leftmost-first match that lies within `range` of `hay`.
    /// Assertions see the text outside the range.
    pub fn search(&self, hay: &[u8], range: Range<usize>, scratch: &mut Scratch) -> Option<Match> {
        if let (Some(shortcut), Some(cache)) = (&self.shortcut, scratch.onepass.as_mut()) {
            if !shortcut.disabled.load(Ordering::Relaxed) {
                let found = shortcut.search(
                    hay,
                    range.clone(),
                    cache,
                    &mut scratch.caps,
                    &mut scratch.matched,
                );
                if let Some(found) = found {
                    return found;
                }
            }
        }
        self.re
            .search_captures(&Input::new(hay).range(range), &mut scratch.caps);
        scratch.caps.get_match()
    }

    /// The match that starts exactly at `range.start`, if there is one.
    pub fn search_anchored(
        &self,
        hay: &[u8],
        range: Range<usize>,
        scratch: &mut Scratch,
    ) -> Option<Match> {
        let input = Input::new(hay).range(range).anchored(Anchored::Yes);
        self.re.search_captures(&input, &mut scratch.caps);
        scratch.caps.get_match()
    }
}

impl Shortcut {
    fn build(re: &Regex, hir: &Hir) -> Option<Self> {
        let mut extractor = Extractor::new();
        extractor.kind(ExtractKind::Prefix);
        let prefixes = extractor.extract(hir);
        let [literal] = prefixes.literals()? else {
            return None;
        };
        if literal.is_empty() {
            return None;
        }
        let nfa = thompson::Compiler::new().build_from_hir(hir).ok()?;
        let dfa = onepass::Builder::new().build_from_nfa(nfa).ok()?;
        // The match's groups are written into the engine's capture slots.
        let same_groups = dfa
            .get_nfa()
            .group_info()
            .pattern_names(PatternID::ZERO)
            .eq(re.group_info().pattern_names(PatternID::ZERO));
        same_groups.then(|| Self {
            finder: memmem::Finder::new(literal.as_bytes()).into_owned(),
            dfa,
            disabled: AtomicBool::new(false),
            fails: AtomicU64::new(0),
            matches: AtomicU64::new(0),
        })
    }

    /// `None` means the caller has to ask the engine.
    fn search(
        &self,
        hay: &[u8],
        range: Range<usize>,
        cache: &mut onepass::Cache,
        caps: &mut Captures,
        matched: &mut u64,
    ) -> Option<Option<Match>> {
        let mut at = range.start;
        let mut fails = 0u32;
        let outcome = loop {
            let Some(offset) = self.finder.find(hay.get(at..range.end)?) else {
                caps.set_pattern(None);
                break Some(None);
            };
            let candidate = at + offset;
            let input = Input::new(hay)
                .range(candidate..range.end)
                .anchored(Anchored::Yes);
            if self.dfa.try_search(cache, &input, caps).is_err() {
                break None;
            }
            if let Some(found) = caps.get_match() {
                *matched += 1;
                if *matched >= MATCHES_PER_REPORT {
                    self.matches.fetch_add(*matched, Ordering::Relaxed);
                    *matched = 0;
                }
                break Some(Some(found));
            }
            fails += 1;
            if fails > MAX_FAILS_PER_SEARCH {
                break None;
            }
            // Occurrences may overlap, so move on by one byte only.
            at = candidate + 1;
        };
        if fails > 0 {
            let total = self.fails.fetch_add(u64::from(fails), Ordering::Relaxed);
            let matches = self.matches.fetch_add(*matched, Ordering::Relaxed) + *matched;
            *matched = 0;
            if total > FAILS_BEFORE_JUDGING && total / FAIL_RATIO > matches {
                self.disabled.store(true, Ordering::Relaxed);
            }
        }
        outcome
    }
}
