//! Pattern compilation: flag translation, the line-mode variant and the
//! cache behind the module-level functions.

use crate::search::Searcher;
use regex_automata::meta::{self, Regex};
use regex_automata::util::syntax;
use regex_automata::PatternID;
use regex_syntax::ast::{self, Ast};
use regex_syntax::hir::{
    Capture, Class, ClassBytes, ClassBytesRange, ClassUnicode, ClassUnicodeRange, Hir, HirKind,
    Repetition,
};
use std::collections::HashMap;
use std::error::Error;
use std::ops::Range;
use std::sync::{Arc, Mutex, OnceLock, PoisonError};

pub const RE_IGNORECASE: u32 = 2;
pub const RE_LOCALE: u32 = 4;
pub const RE_MULTILINE: u32 = 8;
pub const RE_DOTALL: u32 = 16;
pub const RE_VERBOSE: u32 = 64;
pub const RE_ASCII: u32 = 256;

/// Widest window chosen automatically for a pattern whose matches span a
/// bounded number of lines. Every chunk carries that many lines of overlap,
/// so past this the whole-file scan the caller asked for is the better
/// plan.
const MAX_AUTO_LINES: usize = 256;

/// Entries kept by the compile cache before it is emptied.
const CACHE_CAPACITY: usize = 512;

/// A compiled regex plus the metadata needed to build `Match` objects.
pub struct Compiled {
    re: Searcher,
    pattern: String,
    flags: u32,
    /// What is compiled: `pattern`, or what `re.ASCII` makes of it.
    source: String,
    /// `(name, group index)` for every named group, in group order.
    pub names: Vec<(String, usize)>,
    /// The pattern with `\n` removed from everything it can consume, built
    /// on first use. `None` when that is the same regex as `re`.
    line_re: OnceLock<Option<Searcher>>,
    /// The most `\n` a match can contain; `None` if there is no bound.
    max_newlines: OnceLock<Option<usize>>,
}

fn syntax_config(flags: u32) -> syntax::Config {
    syntax::Config::new()
        .case_insensitive(flags & RE_IGNORECASE != 0)
        .multi_line(flags & RE_MULTILINE != 0)
        .dot_matches_new_line(flags & RE_DOTALL != 0)
        .ignore_whitespace(flags & RE_VERBOSE != 0)
}

/// The innermost cause of an error: for a pattern that does not compile,
/// the message with the caret diagram.
fn root_cause(e: &dyn Error) -> String {
    let mut cause = e;
    while let Some(next) = cause.source() {
        cause = next;
    }
    cause.to_string()
}

/// Collects what `re.ASCII` changes in a pattern.
///
/// In Python the flag makes `\w`, `\W`, `\d`, `\D`, `\s`, `\S`, `\b` and
/// `\B` go by ASCII and leaves everything else (`.`, literals, other
/// classes) matching any character. The regex engine can only switch
/// Unicode off for all of them at once, so the pattern is compiled in
/// Unicode mode with those escapes written out as what they mean. `\B`
/// has no such form: an ASCII `\B` is also true between the bytes of a
/// character, and the engine does not take it in a pattern that has to
/// match whole characters. It is refused.
struct AsciiEscapes {
    /// Parts of the pattern to replace, in the order they occur.
    edits: Vec<(Range<usize>, &'static str)>,
    /// Whether an inline `(?u)` is in force, per enclosing group.
    unicode: Vec<bool>,
    /// The pattern has a `\B` the flag applies to.
    not_boundary: bool,
}

impl AsciiEscapes {
    fn in_force(&self) -> bool {
        !self.unicode.last().copied().unwrap_or(false)
    }

    fn class(&mut self, class: &ast::ClassPerl) {
        if !self.in_force() {
            return;
        }
        let text = match (&class.kind, class.negated) {
            (ast::ClassPerlKind::Word, false) => "[a-zA-Z0-9_]",
            (ast::ClassPerlKind::Word, true) => "[^a-zA-Z0-9_]",
            (ast::ClassPerlKind::Digit, false) => "[0-9]",
            (ast::ClassPerlKind::Digit, true) => "[^0-9]",
            (ast::ClassPerlKind::Space, false) => r"[\t\n\x0B\x0C\r\x20]",
            (ast::ClassPerlKind::Space, true) => r"[^\t\n\x0B\x0C\r\x20]",
        };
        self.edits
            .push((class.span.start.offset..class.span.end.offset, text));
    }
}

impl ast::Visitor for AsciiEscapes {
    type Output = Self;
    type Err = std::convert::Infallible;

    fn finish(self) -> Result<Self, Self::Err> {
        Ok(self)
    }

    fn visit_pre(&mut self, node: &Ast) -> Result<(), Self::Err> {
        match node {
            // Flags last until the end of the group they are set in.
            Ast::Group(group) => {
                let mut unicode = !self.in_force();
                if let ast::GroupKind::NonCapturing(flags) = &group.kind {
                    unicode = flags.flag_state(ast::Flag::Unicode).unwrap_or(unicode);
                }
                self.unicode.push(unicode);
            }
            Ast::Flags(set) => {
                if let Some(unicode) = set.flags.flag_state(ast::Flag::Unicode) {
                    match self.unicode.last_mut() {
                        Some(current) => *current = unicode,
                        None => self.unicode.push(unicode),
                    }
                }
            }
            Ast::ClassPerl(class) => self.class(class),
            Ast::Assertion(assertion) if self.in_force() => {
                let span = assertion.span.start.offset..assertion.span.end.offset;
                match assertion.kind {
                    ast::AssertionKind::WordBoundary => self.edits.push((span, r"(?-u:\b)")),
                    ast::AssertionKind::NotWordBoundary => self.not_boundary = true,
                    _ => {}
                }
            }
            _ => {}
        }
        Ok(())
    }

    fn visit_post(&mut self, node: &Ast) -> Result<(), Self::Err> {
        if let Ast::Group(_) = node {
            self.unicode.pop();
        }
        Ok(())
    }

    fn visit_class_set_item_pre(&mut self, item: &ast::ClassSetItem) -> Result<(), Self::Err> {
        if let ast::ClassSetItem::Perl(class) = item {
            self.class(class);
        }
        Ok(())
    }
}

/// `pattern` as `re.ASCII` means it.
fn ascii_source(pattern: &str, flags: u32) -> Result<String, String> {
    let parsed = ast::parse::ParserBuilder::new()
        .ignore_whitespace(flags & RE_VERBOSE != 0)
        .build()
        .parse(pattern)
        .map_err(|e| e.to_string())?;
    let escapes = AsciiEscapes {
        edits: Vec::new(),
        // The bottom entry is for the pattern as a whole.
        unicode: vec![false],
        not_boundary: false,
    };
    let Ok(escapes) = ast::visit(&parsed, escapes);
    if escapes.not_boundary {
        return Err(
            r"\B is not supported together with re.ASCII: drop the flag, or write the pattern without \B"
                .to_string(),
        );
    }
    let mut source = String::with_capacity(pattern.len());
    let mut copied = 0;
    for (span, text) in &escapes.edits {
        source.push_str(pattern.get(copied..span.start).unwrap_or_default());
        source.push_str(text);
        copied = span.end;
    }
    source.push_str(pattern.get(copied..).unwrap_or_default());
    Ok(source)
}

fn meta_config() -> meta::Config {
    // Same limits the `regex` crate applies by default.
    meta::Config::new()
        .utf8_empty(true)
        .nfa_size_limit(Some(10 * (1 << 20)))
        .hybrid_cache_capacity(2 * (1 << 20))
}

impl Compiled {
    /// Compile `pattern` with Python `re` flag bits. The error is the
    /// message to show the user.
    pub fn new(pattern: &str, flags: u32) -> Result<Self, String> {
        if flags & RE_LOCALE != 0 {
            return Err(
                "re.LOCALE is not supported by file_re (no equivalent in Rust regex engine)"
                    .to_string(),
            );
        }
        let source = if flags & RE_ASCII != 0 {
            ascii_source(pattern, flags)?
        } else {
            pattern.to_string()
        };
        let syntax = syntax_config(flags);
        let build = |source: &str, syntax: syntax::Config| {
            Regex::builder()
                .syntax(syntax)
                .configure(meta_config())
                .build(source)
                .map_err(|e| root_cause(&e))
        };
        let re = build(&source, syntax).map_err(|e| {
            // Report what is wrong with the pattern as it was written, if
            // that has the same problem.
            match build(pattern, syntax_config(flags)) {
                Err(original) if source != pattern => original,
                _ => e,
            }
        })?;
        let names = re
            .group_info()
            .pattern_names(PatternID::ZERO)
            .enumerate()
            .filter_map(|(i, name)| name.map(|n| (n.to_string(), i)))
            .collect();
        let hir = syntax::parse_with(&source, &syntax).ok();
        Ok(Self {
            re: Searcher::new(re, hir.as_ref()),
            pattern: pattern.to_string(),
            flags,
            source,
            names,
            line_re: OnceLock::new(),
            max_newlines: OnceLock::new(),
        })
    }

    pub fn pattern(&self) -> &str {
        &self.pattern
    }

    pub fn flags(&self) -> u32 {
        self.flags
    }

    /// Number of groups, counting group 0.
    pub fn group_len(&self) -> usize {
        self.re.group_len()
    }

    /// Index of the group called `name`.
    pub fn group_index(&self, name: &str) -> Option<usize> {
        self.names.iter().find(|(n, _)| n == name).map(|(_, i)| *i)
    }

    /// The window that gives this pattern the same matches as
    /// `max_lines`, but is as narrow as possible.
    ///
    /// A match that can contain at most `k` line terminators touches at
    /// most `k + 1` lines, so any window at least that wide (including no
    /// window at all) restricts nothing: the scan can use `k + 1` and read
    /// the file in chunks instead of as a whole. Patterns without a bound,
    /// or with one too large to be worth it, keep what was asked for.
    pub fn effective_lines(&self, max_lines: Option<usize>) -> Option<usize> {
        let bound = self
            .max_newlines
            .get_or_init(|| {
                let hir = syntax::parse_with(&self.source, &syntax_config(self.flags)).ok()?;
                max_newlines(&hir)
            })
            .and_then(|k| k.checked_add(1))
            .filter(|lines| *lines <= MAX_AUTO_LINES);
        match (max_lines, bound) {
            (Some(n), Some(lines)) => Some(n.min(lines)),
            (Some(n), None) => Some(n),
            (None, bound) => bound,
        }
    }

    /// The regex to search with for a given `max_lines`.
    ///
    /// In line mode a match cannot contain `\n`, so a search restricted to
    /// one line finds exactly what the pattern with `\n` removed from every
    /// class and literal finds unrestricted. Using that variant keeps
    /// patterns such as `[^ ]+` or `\s+`, which would otherwise run across
    /// line ends, on the scanner's fast path.
    pub fn searcher_for(&self, max_lines: Option<usize>) -> &Searcher {
        if max_lines != Some(1) {
            return &self.re;
        }
        self.line_re
            .get_or_init(|| self.build_line_variant())
            .as_ref()
            .unwrap_or(&self.re)
    }

    fn build_line_variant(&self) -> Option<Searcher> {
        let hir = syntax::parse_with(&self.source, &syntax_config(self.flags)).ok()?;
        let mut changed = false;
        let stripped = strip_newline(&hir, &mut changed);
        if !changed {
            return None;
        }
        let line_re = Regex::builder()
            .configure(meta_config())
            .build_from_hir(&stripped)
            .ok()?;
        // The rewrite keeps every capture group; if that ever stops being
        // true, searching with the original is still correct, just slower.
        let same_groups = line_re.group_info().pattern_names(PatternID::ZERO).eq(self
            .re
            .regex()
            .group_info()
            .pattern_names(PatternID::ZERO));
        same_groups.then(|| Searcher::new(line_re, Some(&stripped)))
    }
}

/// The most `\n` a match of `hir` can contain, or `None` if unbounded.
fn max_newlines(hir: &Hir) -> Option<usize> {
    match hir.kind() {
        HirKind::Empty | HirKind::Look(_) => Some(0),
        HirKind::Literal(literal) => Some(literal.0.iter().filter(|b| **b == b'\n').count()),
        HirKind::Class(Class::Unicode(class)) => Some(usize::from(
            class.iter().any(|r| r.start() <= '\n' && '\n' <= r.end()),
        )),
        HirKind::Class(Class::Bytes(class)) => Some(usize::from(
            class.iter().any(|r| r.start() <= b'\n' && b'\n' <= r.end()),
        )),
        HirKind::Repetition(rep) => match (max_newlines(&rep.sub)?, rep.max) {
            (0, _) => Some(0),
            (each, Some(times)) => each.checked_mul(usize::try_from(times).ok()?),
            (_, None) => None,
        },
        HirKind::Capture(cap) => max_newlines(&cap.sub),
        HirKind::Concat(subs) => subs
            .iter()
            .try_fold(0usize, |sum, h| sum.checked_add(max_newlines(h)?)),
        HirKind::Alternation(subs) => subs
            .iter()
            .try_fold(0usize, |most, h| Some(most.max(max_newlines(h)?))),
    }
}

/// Rebuild `hir` so that it can never consume a `\n`.
fn strip_newline(hir: &Hir, changed: &mut bool) -> Hir {
    match hir.kind() {
        HirKind::Empty | HirKind::Look(_) => hir.clone(),
        HirKind::Literal(literal) => {
            if literal.0.contains(&b'\n') {
                *changed = true;
                Hir::fail()
            } else {
                hir.clone()
            }
        }
        HirKind::Class(Class::Unicode(class)) => {
            if !class.iter().any(|r| r.start() <= '\n' && '\n' <= r.end()) {
                return hir.clone();
            }
            *changed = true;
            let mut class = class.clone();
            class.difference(&ClassUnicode::new([ClassUnicodeRange::new('\n', '\n')]));
            Hir::class(Class::Unicode(class))
        }
        HirKind::Class(Class::Bytes(class)) => {
            if !class.iter().any(|r| r.start() <= b'\n' && b'\n' <= r.end()) {
                return hir.clone();
            }
            *changed = true;
            let mut class = class.clone();
            class.difference(&ClassBytes::new([ClassBytesRange::new(b'\n', b'\n')]));
            Hir::class(Class::Bytes(class))
        }
        HirKind::Repetition(rep) => Hir::repetition(Repetition {
            min: rep.min,
            max: rep.max,
            greedy: rep.greedy,
            sub: Box::new(strip_newline(&rep.sub, changed)),
        }),
        HirKind::Capture(cap) => Hir::capture(Capture {
            index: cap.index,
            name: cap.name.clone(),
            sub: Box::new(strip_newline(&cap.sub, changed)),
        }),
        HirKind::Concat(subs) => {
            Hir::concat(subs.iter().map(|h| strip_newline(h, changed)).collect())
        }
        HirKind::Alternation(subs) => {
            Hir::alternation(subs.iter().map(|h| strip_newline(h, changed)).collect())
        }
    }
}

type Cache = Mutex<HashMap<(String, u32), Arc<Compiled>>>;

/// Compile through a process-wide cache, like the module-level functions of
/// `re` do, so calling `file_re.search(pattern, ...)` in a loop compiles
/// the pattern once.
pub fn cached(pattern: &str, flags: u32) -> Result<Arc<Compiled>, String> {
    static CACHE: OnceLock<Cache> = OnceLock::new();
    let cache = CACHE.get_or_init(Cache::default);
    let key = (pattern.to_string(), flags);
    {
        let map = cache.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some(hit) = map.get(&key) {
            return Ok(hit.clone());
        }
    }
    // Compile outside the lock; a racing duplicate is harmless.
    let compiled = Arc::new(Compiled::new(pattern, flags)?);
    let mut map = cache.lock().unwrap_or_else(PoisonError::into_inner);
    if map.len() >= CACHE_CAPACITY {
        map.clear();
    }
    map.insert(key, compiled.clone());
    Ok(compiled)
}
