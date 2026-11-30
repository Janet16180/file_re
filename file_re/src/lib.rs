use pyo3::exceptions::{PyIndexError, PyKeyError, PyOSError, PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString, PyTuple};
use std::path::{Path, PathBuf};
use std::sync::atomic::Ordering;
use std::sync::{Arc, Mutex, MutexGuard, TryLockError};

mod chunk;
mod compile;
mod engine;
mod read_file;
mod scanner;
mod search;

use chunk::Encoding;
use compile::Compiled;
use engine::{Engine, Hit, MatchBlock, Options};

/// Matches searched per pattern before an iterator returns to Python.
const ITER_BATCH: usize = 256;
/// The same for calls that collect every match anyway.
const COLLECT_BATCH: usize = 4096;

/// The Python exception for an IO error on `path`.
///
/// An error of the operating system becomes what `open()` raises for it:
/// the subclass of `OSError` that goes with the error number
/// (`FileNotFoundError`, `PermissionError`, ...), with `errno`, `strerror`
/// and `filename` set. Anything else, such as invalid UTF-8 or a damaged
/// compressed stream, is a plain `OSError` with a message.
fn io_to_py(e: std::io::Error, path: &Path) -> PyErr {
    #[cfg(unix)]
    if let Some(code) = e.raw_os_error() {
        // Called with these arguments, `OSError` picks the subclass.
        let text = e.to_string();
        let reason = text
            .strip_suffix(&format!(" (os error {code})"))
            .unwrap_or(&text)
            .to_string();
        return PyOSError::new_err((code, reason, path.as_os_str().to_os_string()));
    }
    #[cfg(not(unix))]
    if e.raw_os_error().is_some() {
        // The error number is not an `errno` here; go by the error's kind.
        let _ = path;
        return PyErr::from(e);
    }
    PyOSError::new_err(e.to_string())
}

fn compile_cached(pattern: &str, flags: u32) -> PyResult<Arc<Compiled>> {
    compile::cached(pattern, flags).map_err(PyValueError::new_err)
}

/// Arguments shared by every scanning entry point.
#[derive(Clone, Copy)]
struct ScanArgs<'a> {
    max_span_lines: Option<usize>,
    threads: usize,
    max_memory: Option<usize>,
    errors: &'a str,
    encoding: &'a str,
}

impl ScanArgs<'_> {
    fn options(&self, batch: usize) -> PyResult<Options> {
        if self.max_span_lines == Some(0) {
            return Err(PyValueError::new_err("max_span_lines must be >= 1"));
        }
        if self.max_memory == Some(0) {
            return Err(PyValueError::new_err("max_memory must be >= 1"));
        }
        let lossy = match self.errors {
            "strict" => false,
            "replace" => true,
            other => {
                return Err(PyValueError::new_err(format!(
                    "errors must be 'strict' or 'replace', not {other:?}"
                )))
            }
        };
        // The Python layer passes the name `codecs.lookup` gives.
        let encoding = Encoding::from_name(self.encoding).ok_or_else(|| {
            PyValueError::new_err(format!(
                "encoding must be 'utf-8', 'ascii', 'latin-1' or 'cp1252', not {:?}",
                self.encoding
            ))
        })?;
        Ok(Options {
            encoding,
            max_lines: self.max_span_lines,
            threads: self.threads,
            max_memory: self.max_memory,
            lossy,
            batch,
        })
    }
}

/// The narrowest window that changes no pattern's matches: the widest of
/// what each pattern needs, or none if one of them needs the whole file.
fn effective_lines(patterns: &[Arc<Compiled>], max_lines: Option<usize>) -> Option<usize> {
    patterns
        .iter()
        .map(|c| c.effective_lines(max_lines))
        .try_fold(1usize, |widest, lines| Some(widest.max(lines?)))
}

fn open_engine(
    py: Python<'_>,
    file_path: &Path,
    patterns: &[Arc<Compiled>],
    args: ScanArgs<'_>,
    batch: usize,
) -> PyResult<Engine> {
    let mut options = args.options(batch)?;
    options.max_lines = effective_lines(patterns, options.max_lines);
    let regs = patterns
        .iter()
        .map(|c| c.searcher_for(options.max_lines).clone())
        .collect();
    // Opening can block for as long as another thread pleases: a FIFO
    // waits for a writer, and that writer may be a Python thread of this
    // process, which needs the GIL to get there.
    py.detach(|| read_file::open(file_path).map(|input| Engine::new(input, regs, &options)))
        .map_err(|e| io_to_py(e, file_path))
}

/// The next match, searching (without the GIL) as far as needed. `path`
/// is the file being read, for error messages.
fn next_hit(py: Python<'_>, engine: &mut Engine, path: &Path) -> PyResult<Option<Hit>> {
    loop {
        if let Some(hit) = engine.pop_ready() {
            return Ok(Some(hit));
        }
        // Between two stretches of searching is where Ctrl-C can take
        // effect. The engine is left as it is, so an iterator can go on
        // afterwards.
        py.check_signals()?;
        if !py
            .detach(|| engine.advance())
            .map_err(|e| io_to_py(e, path))?
        {
            return Ok(None);
        }
    }
}

fn text<'py>(py: Python<'py>, bytes: &[u8]) -> Bound<'py, PyString> {
    // Chunks are validated UTF-8 and group spans lie on character
    // boundaries, so this never has to replace anything.
    PyString::new(py, &String::from_utf8_lossy(bytes))
}

/// A single regex match against a file.
///
/// Mirrors :class:`re.Match`: ``group()``, ``groups()``, ``groupdict()``,
/// ``start()``, ``end()`` and ``span()``. Offsets are character offsets
/// into the decoded file. Capture groups that did not participate in the
/// match are ``None``.
///
/// A ``Match`` is created by the search functions; it cannot be
/// instantiated from Python. The strings it returns are built when they
/// are asked for, from the block of file text the match was found in,
/// which the object keeps alive.
#[pyclass(frozen, module = "file_re")]
struct Match {
    block: Arc<MatchBlock>,
    index: usize,
    compiled: Arc<Compiled>,
}

impl Match {
    fn new(hit: Hit, compiled: &Arc<Compiled>) -> Self {
        Self {
            block: hit.block,
            index: hit.index,
            compiled: compiled.clone(),
        }
    }

    /// Resolve a group given as an index or a name.
    fn group_index(&self, group: &Bound<'_, PyAny>) -> PyResult<usize> {
        if let Ok(name) = group.cast::<PyString>() {
            let name = name.to_str()?;
            return self
                .compiled
                .group_index(name)
                .ok_or_else(|| PyKeyError::new_err(name.to_string()));
        }
        let index: isize = group
            .extract()
            .map_err(|_| PyIndexError::new_err("no such group"))?;
        usize::try_from(index)
            .ok()
            .filter(|i| *i < self.compiled.group_len())
            .ok_or_else(|| PyIndexError::new_err("no such group"))
    }

    fn group_text<'py>(&self, py: Python<'py>, group: usize) -> Option<Bound<'py, PyString>> {
        self.block
            .group(self.index, group)
            .map(|bytes| text(py, bytes))
    }

    fn group_or<'py>(
        &self,
        py: Python<'py>,
        group: usize,
        default: &Bound<'py, PyAny>,
    ) -> Bound<'py, PyAny> {
        match self.group_text(py, group) {
            Some(s) => s.into_any(),
            None => default.clone(),
        }
    }

    fn char_span(&self, group: Option<&Bound<'_, PyAny>>) -> PyResult<(isize, isize)> {
        let span = match group {
            None => Some(self.block.char_span(self.index)),
            Some(group) => match self.group_index(group)? {
                0 => Some(self.block.char_span(self.index)),
                index => self.block.group_char_span(self.index, index),
            },
        };
        // Like `re`, a group that did not participate reports (-1, -1).
        let (start, end) = match span {
            Some((start, end)) => (isize::try_from(start), isize::try_from(end)),
            None => (Ok(-1), Ok(-1)),
        };
        match (start, end) {
            (Ok(start), Ok(end)) => Ok((start, end)),
            _ => Err(PyValueError::new_err("match offset out of range")),
        }
    }
}

#[pymethods]
impl Match {
    /// Return one or more subgroups of the match.
    ///
    /// With no arguments, returns the whole match. With one index or group
    /// name, returns that subgroup (``None`` if it did not participate).
    /// With several, returns a tuple.
    ///
    /// Raises
    /// ------
    /// IndexError
    ///     If an integer index is out of range.
    /// KeyError
    ///     If a string does not name a group.
    #[pyo3(signature = (*groups))]
    fn group<'py>(
        &self,
        py: Python<'py>,
        groups: &Bound<'py, PyTuple>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let none = py.None().into_bound(py);
        match groups.len() {
            0 => Ok(self.group_or(py, 0, &none)),
            1 => {
                let index = self.group_index(&groups.get_item(0)?)?;
                Ok(self.group_or(py, index, &none))
            }
            _ => {
                let mut values = Vec::new();
                for group in groups.iter() {
                    values.push(self.group_or(py, self.group_index(&group)?, &none));
                }
                Ok(PyTuple::new(py, values)?.into_any())
            }
        }
    }

    fn __getitem__<'py>(
        &self,
        py: Python<'py>,
        group: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let index = self.group_index(group)?;
        Ok(self.group_or(py, index, &py.None().into_bound(py)))
    }

    /// Return all capture groups as a tuple; groups that did not
    /// participate are ``default``.
    #[pyo3(signature = (default=None))]
    fn groups<'py>(
        &self,
        py: Python<'py>,
        default: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<Bound<'py, PyTuple>> {
        let none = py.None().into_bound(py);
        let default = default.unwrap_or(&none);
        PyTuple::new(
            py,
            (1..self.compiled.group_len()).map(|i| self.group_or(py, i, default)),
        )
    }

    /// Return the named groups as a dict; groups that did not participate
    /// are ``default``.
    #[pyo3(signature = (default=None))]
    fn groupdict<'py>(
        &self,
        py: Python<'py>,
        default: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<Bound<'py, PyDict>> {
        let none = py.None().into_bound(py);
        let default = default.unwrap_or(&none);
        let dict = PyDict::new(py);
        for (name, index) in &self.compiled.names {
            dict.set_item(name, self.group_or(py, *index, default))?;
        }
        Ok(dict)
    }

    /// Character offset where the match (or ``group``) begins; ``-1`` for a
    /// group that did not participate.
    #[pyo3(signature = (group=None))]
    fn start(&self, group: Option<&Bound<'_, PyAny>>) -> PyResult<isize> {
        Ok(self.char_span(group)?.0)
    }

    /// Character offset just past the match (or ``group``); ``-1`` for a
    /// group that did not participate.
    #[pyo3(signature = (group=None))]
    fn end(&self, group: Option<&Bound<'_, PyAny>>) -> PyResult<isize> {
        Ok(self.char_span(group)?.1)
    }

    /// ``(start, end)`` character offsets of the match (or ``group``).
    #[pyo3(signature = (group=None))]
    fn span(&self, group: Option<&Bound<'_, PyAny>>) -> PyResult<(isize, isize)> {
        self.char_span(group)
    }

    /// Number of the line the match starts on, counting from 1.
    ///
    /// Lines end with ``\n`` (``\r\n`` is read as ``\n``); a ``\r`` on its
    /// own does not end a line.
    #[getter]
    fn lineno(&self) -> usize {
        self.block.lines_before(self.index).saturating_add(1)
    }

    /// The whole text of the line or lines the match touches: from the
    /// start of the line it starts on to the end of the line it ends on,
    /// without that line's terminator.
    ///
    /// A match that ends with a line terminator ends on the line the
    /// terminator belongs to. An empty match is on the line at its
    /// position.
    #[getter]
    fn line<'py>(&self, py: Python<'py>) -> Bound<'py, PyString> {
        text(py, self.block.lines(self.index).unwrap_or_default())
    }

    /// Offset in the file's bytes where the match begins.
    ///
    /// Unlike ``start()`` this counts bytes, as they are stored in the
    /// file (after decompression): ``f.seek(m.byte_start())`` on the file
    /// opened in binary mode is where the match was read from.
    fn byte_start(&self) -> usize {
        self.block.stored_span(self.index).0
    }

    /// Offset in the file's bytes just past the match.
    fn byte_end(&self) -> usize {
        self.block.stored_span(self.index).1
    }

    /// ``(byte_start, byte_end)``.
    fn byte_span(&self) -> (usize, usize) {
        self.block.stored_span(self.index)
    }

    fn __repr__(&self) -> String {
        let (start, end) = self.block.char_span(self.index);
        let whole = self.block.group(self.index, 0).unwrap_or_default();
        format!(
            "<file_re.Match object; span=({start}, {end}), match='{}'>",
            String::from_utf8_lossy(whole)
        )
    }
}

/// The engine of an iterator, for the duration of one `__next__`.
fn claim(engine: &Mutex<Engine>) -> PyResult<MutexGuard<'_, Engine>> {
    // Never wait for the lock while holding the GIL: the thread that has
    // it may be waiting for the GIL.
    engine.try_lock().map_err(|e| match e {
        TryLockError::WouldBlock => {
            PyRuntimeError::new_err("file_re iterator is already running in another thread")
        }
        TryLockError::Poisoned(_) => {
            PyRuntimeError::new_err("file_re iterator cannot continue after an internal error")
        }
    })
}

/// Iterator over the matches of one pattern.
#[pyclass(module = "file_re")]
struct MatchIter {
    compiled: Arc<Compiled>,
    path: PathBuf,
    engine: Mutex<Engine>,
}

#[pymethods]
impl MatchIter {
    fn __iter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    fn __next__(&self, py: Python<'_>) -> PyResult<Option<Match>> {
        let mut engine = claim(&self.engine)?;
        Ok(next_hit(py, &mut engine, &self.path)?.map(|hit| Match::new(hit, &self.compiled)))
    }
}

/// Iterator over ``(name, Match)`` pairs of several patterns, in file
/// order.
#[pyclass(module = "file_re")]
struct ScanIter {
    names: Vec<Py<PyAny>>,
    compiled: Vec<Arc<Compiled>>,
    path: PathBuf,
    engine: Mutex<Engine>,
}

#[pymethods]
impl ScanIter {
    fn __iter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    fn __next__(&self, py: Python<'_>) -> PyResult<Option<(Py<PyAny>, Match)>> {
        let mut engine = claim(&self.engine)?;
        let Some(hit) = next_hit(py, &mut engine, &self.path)? else {
            return Ok(None);
        };
        let (name, compiled) = self
            .names
            .get(hit.pattern)
            .zip(self.compiled.get(hit.pattern))
            .ok_or_else(|| PyRuntimeError::new_err("match for an unknown pattern"))?;
        Ok(Some((name.clone_ref(py), Match::new(hit, compiled))))
    }
}

fn search_impl(
    py: Python<'_>,
    compiled: &Arc<Compiled>,
    file_path: &Path,
    args: ScanArgs<'_>,
    anchored: bool,
) -> PyResult<Option<Match>> {
    // One match is wanted, so do not search past it.
    let mut engine = open_engine(py, file_path, std::slice::from_ref(compiled), args, 1)?;
    let hit = if anchored {
        py.detach(|| engine.match_start())
            .map_err(|e| io_to_py(e, file_path))?
    } else {
        next_hit(py, &mut engine, file_path)?
    };
    Ok(hit.map(|hit| Match::new(hit, compiled)))
}

fn findall_impl<'py>(
    py: Python<'py>,
    compiled: &Arc<Compiled>,
    file_path: &Path,
    args: ScanArgs<'_>,
) -> PyResult<Bound<'py, PyList>> {
    let mut engine = open_engine(
        py,
        file_path,
        std::slice::from_ref(compiled),
        args,
        COLLECT_BATCH,
    )?;
    let groups = compiled.group_len();
    let out = PyList::empty(py);
    while let Some(hit) = next_hit(py, &mut engine, file_path)? {
        let group = |i: usize| hit.block.group(hit.index, i).map(|bytes| text(py, bytes));
        match groups {
            1 => out.append(group(0))?,
            // One group: its text, as `re.findall` gives it.
            2 => out.append(group(1))?,
            _ => out.append(PyTuple::new(py, (1..groups).map(group))?)?,
        }
    }
    Ok(out)
}

fn finditer_impl(
    py: Python<'_>,
    compiled: Arc<Compiled>,
    file_path: &Path,
    args: ScanArgs<'_>,
) -> PyResult<MatchIter> {
    let engine = open_engine(
        py,
        file_path,
        std::slice::from_ref(&compiled),
        args,
        ITER_BATCH,
    )?;
    Ok(MatchIter {
        compiled,
        path: file_path.to_path_buf(),
        engine: Mutex::new(engine),
    })
}

#[pyfunction]
#[pyo3(signature = (regex, file_path, flags=0, *, max_span_lines=None, errors="strict", encoding="utf-8"))]
fn _search(
    py: Python<'_>,
    regex: &str,
    file_path: PathBuf,
    flags: u32,
    max_span_lines: Option<usize>,
    errors: &str,
    encoding: &str,
) -> PyResult<Option<Match>> {
    Pattern::cached(regex, flags)?.search(py, file_path, max_span_lines, errors, encoding)
}

#[pyfunction]
#[pyo3(signature = (regex, file_path, flags=0, *, max_span_lines=None, errors="strict", encoding="utf-8"))]
fn _match(
    py: Python<'_>,
    regex: &str,
    file_path: PathBuf,
    flags: u32,
    max_span_lines: Option<usize>,
    errors: &str,
    encoding: &str,
) -> PyResult<Option<Match>> {
    Pattern::cached(regex, flags)?.match_(py, file_path, max_span_lines, errors, encoding)
}

#[pyfunction]
#[pyo3(signature = (regex, file_path, flags=0, *, max_span_lines=None, threads=1, max_memory=None, errors="strict", encoding="utf-8"))]
#[allow(clippy::too_many_arguments)]
fn _findall<'py>(
    py: Python<'py>,
    regex: &str,
    file_path: PathBuf,
    flags: u32,
    max_span_lines: Option<usize>,
    threads: usize,
    max_memory: Option<usize>,
    errors: &str,
    encoding: &str,
) -> PyResult<Bound<'py, PyList>> {
    Pattern::cached(regex, flags)?.findall(
        py,
        file_path,
        max_span_lines,
        threads,
        max_memory,
        errors,
        encoding,
    )
}

#[pyfunction]
#[pyo3(signature = (regex, file_path, flags=0, *, max_span_lines=None, threads=1, max_memory=None, errors="strict", encoding="utf-8"))]
#[allow(clippy::too_many_arguments)]
fn _finditer(
    py: Python<'_>,
    regex: &str,
    file_path: PathBuf,
    flags: u32,
    max_span_lines: Option<usize>,
    threads: usize,
    max_memory: Option<usize>,
    errors: &str,
    encoding: &str,
) -> PyResult<MatchIter> {
    Pattern::cached(regex, flags)?.finditer(
        py,
        file_path,
        max_span_lines,
        threads,
        max_memory,
        errors,
        encoding,
    )
}

/// Scan `file_path` once for several patterns. `names[i]` is yielded with
/// every match of `patterns[i]`.
#[pyfunction]
#[pyo3(signature = (file_path, names, patterns, *, max_span_lines=None, threads=1, max_memory=None, errors="strict", encoding="utf-8"))]
#[allow(clippy::too_many_arguments)]
fn _scan(
    py: Python<'_>,
    file_path: PathBuf,
    names: Vec<Py<PyAny>>,
    patterns: Vec<PyRef<'_, Pattern>>,
    max_span_lines: Option<usize>,
    threads: usize,
    max_memory: Option<usize>,
    errors: &str,
    encoding: &str,
) -> PyResult<ScanIter> {
    if names.len() != patterns.len() {
        return Err(PyValueError::new_err(
            "names and patterns must have the same length",
        ));
    }
    let compiled: Vec<Arc<Compiled>> = patterns.iter().map(|p| p.compiled.clone()).collect();
    let args = ScanArgs {
        max_span_lines,
        threads,
        max_memory,
        errors,
        encoding,
    };
    let engine = open_engine(py, &file_path, &compiled, args, ITER_BATCH)?;
    Ok(ScanIter {
        names,
        compiled,
        path: file_path,
        engine: Mutex::new(engine),
    })
}

/// Test hook: the window a scan for `regex` really uses when asked for
/// `max_span_lines`.
#[pyfunction]
#[pyo3(signature = (regex, flags=0, max_span_lines=None))]
fn _effective_span_lines(
    regex: &str,
    flags: u32,
    max_span_lines: Option<usize>,
) -> PyResult<Option<usize>> {
    Ok(compile_cached(regex, flags)?.effective_lines(max_span_lines))
}

/// Test hook: set how many bytes scans started from now on read per chunk.
/// Returns the previous value. Results never depend on this.
#[pyfunction]
fn _set_block_size(size: usize) -> usize {
    engine::BLOCK_SIZE.swap(size.max(1), Ordering::Relaxed)
}

/// Test hook: set whether scans started from now on read longer chunks
/// than the block size when the window is wide. Returns the previous
/// setting. Results never depend on this.
#[pyfunction]
fn _set_block_adapt(adapt: bool) -> bool {
    engine::BLOCK_ADAPT.swap(adapt, Ordering::Relaxed)
}

/// Test hook: make worker threads panic when they are handed the chunk
/// with this sequence number in a round, or a later one. `None` turns it
/// off.
#[pyfunction]
#[pyo3(signature = (chunk=None))]
fn _set_worker_fault(chunk: Option<usize>) {
    engine::WORKER_FAULT.store(chunk.unwrap_or(usize::MAX), Ordering::Relaxed);
}

#[pyclass(frozen, module = "file_re")]
struct Pattern {
    compiled: Arc<Compiled>,
}

#[pymethods]
impl Pattern {
    #[new]
    #[pyo3(signature = (pattern, flags=0))]
    fn new(pattern: &str, flags: u32) -> PyResult<Self> {
        let compiled = Compiled::new(pattern, flags).map_err(PyValueError::new_err)?;
        Ok(Self {
            compiled: Arc::new(compiled),
        })
    }

    /// Compile through the cache used by the module-level functions.
    #[staticmethod]
    #[pyo3(signature = (pattern, flags=0))]
    fn cached(pattern: &str, flags: u32) -> PyResult<Self> {
        Ok(Self {
            compiled: compile_cached(pattern, flags)?,
        })
    }

    #[getter]
    fn pattern(&self) -> &str {
        self.compiled.pattern()
    }

    #[getter]
    fn flags(&self) -> u32 {
        self.compiled.flags()
    }

    #[pyo3(signature = (file_path, max_span_lines=None, *, errors="strict", encoding="utf-8"))]
    fn search(
        &self,
        py: Python<'_>,
        file_path: PathBuf,
        max_span_lines: Option<usize>,
        errors: &str,
        encoding: &str,
    ) -> PyResult<Option<Match>> {
        let args = ScanArgs {
            max_span_lines,
            threads: 1,
            max_memory: None,
            errors,
            encoding,
        };
        search_impl(py, &self.compiled, &file_path, args, false)
    }

    #[pyo3(name = "match", signature = (file_path, max_span_lines=None, *, errors="strict", encoding="utf-8"))]
    fn match_(
        &self,
        py: Python<'_>,
        file_path: PathBuf,
        max_span_lines: Option<usize>,
        errors: &str,
        encoding: &str,
    ) -> PyResult<Option<Match>> {
        let args = ScanArgs {
            max_span_lines,
            threads: 1,
            max_memory: None,
            errors,
            encoding,
        };
        search_impl(py, &self.compiled, &file_path, args, true)
    }

    #[pyo3(signature = (file_path, max_span_lines=None, *, threads=1, max_memory=None, errors="strict", encoding="utf-8"))]
    #[allow(clippy::too_many_arguments)]
    fn findall<'py>(
        &self,
        py: Python<'py>,
        file_path: PathBuf,
        max_span_lines: Option<usize>,
        threads: usize,
        max_memory: Option<usize>,
        errors: &str,
        encoding: &str,
    ) -> PyResult<Bound<'py, PyList>> {
        let args = ScanArgs {
            max_span_lines,
            threads,
            max_memory,
            errors,
            encoding,
        };
        findall_impl(py, &self.compiled, &file_path, args)
    }

    #[pyo3(signature = (file_path, max_span_lines=None, *, threads=1, max_memory=None, errors="strict", encoding="utf-8"))]
    #[allow(clippy::too_many_arguments)]
    fn finditer(
        &self,
        py: Python<'_>,
        file_path: PathBuf,
        max_span_lines: Option<usize>,
        threads: usize,
        max_memory: Option<usize>,
        errors: &str,
        encoding: &str,
    ) -> PyResult<MatchIter> {
        let args = ScanArgs {
            max_span_lines,
            threads,
            max_memory,
            errors,
            encoding,
        };
        finditer_impl(py, self.compiled.clone(), &file_path, args)
    }

    fn __repr__(&self) -> String {
        format!(
            "Pattern(pattern={:?}, flags={})",
            self.compiled.pattern(),
            self.compiled.flags()
        )
    }
}

#[pymodule]
#[pyo3(name = "_file_re")]
fn file_re(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(_search, m)?)?;
    m.add_function(wrap_pyfunction!(_match, m)?)?;
    m.add_function(wrap_pyfunction!(_findall, m)?)?;
    m.add_function(wrap_pyfunction!(_finditer, m)?)?;
    m.add_function(wrap_pyfunction!(_scan, m)?)?;
    m.add_function(wrap_pyfunction!(_set_block_size, m)?)?;
    m.add_function(wrap_pyfunction!(_set_block_adapt, m)?)?;
    m.add_function(wrap_pyfunction!(_set_worker_fault, m)?)?;
    m.add_function(wrap_pyfunction!(_effective_span_lines, m)?)?;
    m.add_class::<Match>()?;
    m.add_class::<Pattern>()?;
    m.add_class::<MatchIter>()?;
    m.add_class::<ScanIter>()?;
    Ok(())
}
