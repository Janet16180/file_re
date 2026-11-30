import gzip
import lzma
import subprocess
import sys
import textwrap
from pathlib import Path


def run_script(source, *args, timeout=120):
    """Run ``source`` in a fresh interpreter and return what it printed."""
    done = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(source), *map(str, args)],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=Path(__file__).parent,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return done.stdout


def read_file(path):
    if isinstance(path, str):
        path = Path(path)

    extension = path.suffix
    if extension == '.gz':
        with gzip.open(path, 'rt', encoding='utf-8', newline=None) as f:
            return f.read()
    elif extension == '.xz':
        with lzma.open(path, 'rt', encoding='utf-8', newline=None) as f:
            return f.read()
    elif extension == '.txt':
        with open(path, 'r', encoding='utf-8') as f:
            return f.read()
    else:
        raise ValueError(f"Unsupported file extension: {extension}")
