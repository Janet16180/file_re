use liblzma::read::XzDecoder;
use std::fs::File;
use std::io::{self, BufRead, Read};
use std::path::Path;

/// An opened input.
pub enum Opened {
    /// A regular, uncompressed file and its size: it can be pre-sized and
    /// read at arbitrary offsets.
    Plain(File, u64),
    /// Anything that can only be read front to back.
    Stream(Box<dyn Read + Send>),
}

/// Open `file_path`, transparently decoding `.gz`, `.xz`, `.zst` and `.bz2`
/// (chosen by extension, case-insensitively).
pub fn open(file_path: &Path) -> io::Result<Opened> {
    let file = File::open(file_path)?;
    let extension = file_path
        .extension()
        .and_then(|ext| ext.to_str())
        .map(str::to_ascii_lowercase);
    let stream: Box<dyn Read + Send> = match extension.as_deref() {
        // Concatenated streams (logs that were compressed and appended)
        // are read to the end.
        Some("gz") => Box::new(Members::<Gz>::new(file)),
        Some("bz2") => Box::new(Members::<Bz>::new(file)),
        Some("xz") => Box::new(XzDecoder::new_multi_decoder(file)),
        // Reads every frame of a multi-frame file by default.
        Some("zst") => Box::new(zstd::stream::read::Decoder::new(file)?),
        _ => {
            return Ok(match file.metadata() {
                Ok(meta) if meta.is_file() => Opened::Plain(file, meta.len()),
                // Pipes, devices and the like.
                _ => Opened::Stream(Box::new(file)),
            });
        }
    };
    Ok(Opened::Stream(stream))
}

/// Bytes of compressed input read from the file at a time.
const INPUT_BUFFER: usize = 64 * 1024;

/// A buffered file that can show its next few bytes without consuming
/// them, even when they straddle two reads.
struct Input {
    file: File,
    buf: Vec<u8>,
    pos: usize,
}

impl Input {
    fn new(file: File) -> Self {
        Self {
            file,
            buf: Vec::new(),
            pos: 0,
        }
    }

    /// The next `n` bytes, or fewer at the end of the file.
    fn peek(&mut self, n: usize) -> io::Result<&[u8]> {
        if self.buf.len() - self.pos < n {
            self.buf.drain(..self.pos);
            self.pos = 0;
            let room = INPUT_BUFFER.max(n);
            self.buf.try_reserve(room).map_err(io::Error::other)?;
            while self.buf.len() < n {
                let limit = u64::try_from(room - self.buf.len()).unwrap_or(u64::MAX);
                let got = (&self.file).take(limit).read_to_end(&mut self.buf)?;
                if got == 0 {
                    break;
                }
            }
        }
        let rest = &self.buf[self.pos..];
        Ok(&rest[..n.min(rest.len())])
    }
}

impl Read for Input {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        let rest = self.fill_buf()?;
        let n = rest.len().min(out.len());
        out[..n].copy_from_slice(&rest[..n]);
        self.consume(n);
        Ok(n)
    }
}

impl BufRead for Input {
    fn fill_buf(&mut self) -> io::Result<&[u8]> {
        self.peek(1)?;
        Ok(&self.buf[self.pos..])
    }

    fn consume(&mut self, amount: usize) {
        self.pos = self.pos.saturating_add(amount).min(self.buf.len());
    }
}

/// A decoder for one stream of a format whose files may hold several
/// streams back to back.
trait Member: Read {
    /// What every stream starts with.
    const MAGIC: &'static [u8];
    fn start(input: Input) -> Self;
    /// Give the input back, positioned after the stream.
    fn finish(self) -> Input;
}

struct Gz(flate2::bufread::GzDecoder<Input>);

impl Read for Gz {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        self.0.read(out)
    }
}

impl Member for Gz {
    const MAGIC: &'static [u8] = &[0x1f, 0x8b];

    fn start(input: Input) -> Self {
        Self(flate2::bufread::GzDecoder::new(input))
    }

    fn finish(self) -> Input {
        self.0.into_inner()
    }
}

struct Bz(bzip2::bufread::BzDecoder<Input>);

impl Read for Bz {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        self.0.read(out)
    }
}

impl Member for Bz {
    const MAGIC: &'static [u8] = b"BZh";

    fn start(input: Input) -> Self {
        Self(bzip2::bufread::BzDecoder::new(input))
    }

    fn finish(self) -> Input {
        self.0.into_inner()
    }
}

/// Decodes every stream of a file, one after the other.
///
/// The first stream has to be valid. After that the file may end, continue
/// with another stream, or continue with something else: zero padding (tape
/// archives and block devices add it) or other trailing bytes are not part
/// of the data and end the input, as they do for `gzip` and `bzip2`. A
/// stream that starts properly and then turns out to be damaged or cut
/// short is still an error.
struct Members<D> {
    state: State<D>,
}

enum State<D> {
    /// Before a stream; the flag is set before the first one.
    Between(Input, bool),
    Inside(D),
    Done,
}

impl<D: Member> Members<D> {
    fn new(file: File) -> Self {
        Self {
            state: State::Between(Input::new(file), true),
        }
    }
}

/// Consume the zero bytes `input` continues with.
fn skip_zeros(input: &mut Input) -> io::Result<()> {
    loop {
        let rest = input.fill_buf()?;
        let zeros = rest.iter().take_while(|byte| **byte == 0).count();
        let all = zeros == rest.len();
        input.consume(zeros);
        if zeros == 0 || !all {
            return Ok(());
        }
    }
}

impl<D: Member> Read for Members<D> {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        if out.is_empty() {
            return Ok(0);
        }
        loop {
            match std::mem::replace(&mut self.state, State::Done) {
                State::Done => return Ok(0),
                State::Inside(mut decoder) => {
                    let n = decoder.read(out)?;
                    if n > 0 {
                        self.state = State::Inside(decoder);
                        return Ok(n);
                    }
                    self.state = State::Between(decoder.finish(), false);
                }
                State::Between(mut input, first) => {
                    if !first {
                        skip_zeros(&mut input)?;
                        if !input.peek(D::MAGIC.len())?.starts_with(D::MAGIC) {
                            return Ok(0);
                        }
                    }
                    self.state = State::Inside(D::start(input));
                }
            }
        }
    }
}
