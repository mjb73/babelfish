"""Audio helpers: measure, convert, read, write, join and split.

Dependencies: stdlib ``wave`` plus the system ``ffmpeg``/``ffprobe`` binaries.
No numpy, no pydub, no soundfile — eleven of the fourteen audio apps in the
corpus already worked this way, and the three that used heavy libraries keep
their own copies.

Why not ``audioop``: it was removed in Python 3.13 (PEP 594), as was ``sndhdr``.
Anything doing per-sample maths here works on ``bytes`` slices so it runs at C
speed, and anything needing resampling shells out to ffmpeg.

The one deliberate strictness: :func:`concat_wavs` raises when the inputs differ
in rate/channels/width instead of guessing. Auto-converting would silently
re-encode everything and burn minutes on what should be a file copy — convert
first, then concatenate.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import wave
from pathlib import Path
from typing import Iterable, Sequence

__all__ = ["duration", "probe", "convert", "read_wav", "write_wav", "wav_bytes",
           "concat_wavs", "chunk_wav", "ffmpeg_available"]


# --------------------------------------------------------------------------- #
# binaries
# --------------------------------------------------------------------------- #
def _binary(name: str) -> str:
    path = shutil.which(name)
    if path:
        return path
    for candidate in (f"/usr/bin/{name}", f"/usr/local/bin/{name}"):
        if os.path.isfile(candidate):
            return candidate
    raise RuntimeError(f"{name} not found on PATH — install ffmpeg to use applib.audio")


def ffmpeg_available() -> bool:
    """True if both ffmpeg and ffprobe can be found (checks, never raises)."""
    try:
        _binary("ffmpeg")
        _binary("ffprobe")
        return True
    except RuntimeError:
        return False


# --------------------------------------------------------------------------- #
# measure
# --------------------------------------------------------------------------- #
def _open_wav(source: str | os.PathLike | bytes | bytearray):
    """Open a WAV as a wave.Wave_read — accepts a path or in-memory bytes."""
    if isinstance(source, (bytes, bytearray)):
        return wave.open(io.BytesIO(bytes(source)), "rb")
    return wave.open(str(source), "rb")


def duration(source: str | os.PathLike | bytes) -> float | None:
    """Length in seconds, or ``None`` if it cannot be determined.

    WAV is measured from the header with no subprocess (~microseconds); anything
    else (mp3/m4b/flac/ogg/video) goes through ffprobe.  Accepts bytes for WAV,
    which is the TTS case where audio exists only in memory.

    >>> duration("clip.wav")   # doctest: +SKIP
    12.4
    """
    try:
        with _open_wav(source) as handle:
            rate = handle.getframerate()
            if rate:
                return round(handle.getnframes() / float(rate), 3)
    except (wave.Error, EOFError, OSError, TypeError):
        pass
    if isinstance(source, (bytes, bytearray)):
        return None                       # in-memory non-WAV: nothing to probe
    if not Path(source).is_file():
        return None
    try:
        info = probe(source)
    except (RuntimeError, ValueError, OSError):
        return None
    return info.get("duration")


def probe(path: str | os.PathLike, *, timeout: float = 15.0) -> dict:
    """Metadata for one media file via ffprobe.

    Returns ``{path, format, duration, codec, sample_rate, channels, bitrate,
    size_bytes}``.  ``duration`` is seconds (float, 0.0 if absent), ``bitrate``
    is bits/second (int, 0 if absent).  Raises ``RuntimeError`` if ffprobe
    cannot read the file — with its stderr tail, which is the part that tells
    you *why*.

    >>> probe("clip.mp3")["sample_rate"]   # doctest: +SKIP
    44100
    """
    source = Path(path).expanduser()
    if not source.is_file():
        raise FileNotFoundError(str(source))
    result = subprocess.run(
        [_binary("ffprobe"), "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", str(source)],
        capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {source.name}: "
                           f"{(result.stderr or '').strip()[:300]}")
    try:
        data = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ffprobe returned invalid JSON for {source.name}") from exc
    stream = next((s for s in data.get("streams", [])
                   if s.get("codec_type") == "audio"), {})
    fmt = data.get("format", {})
    try:
        seconds = float(fmt.get("duration") or stream.get("duration") or 0.0)
    except (TypeError, ValueError):
        seconds = 0.0
    try:
        bitrate = int(float(fmt.get("bit_rate") or stream.get("bit_rate") or 0))
    except (TypeError, ValueError):
        bitrate = 0
    return {
        "path": str(source),
        "format": fmt.get("format_name", ""),
        "duration": round(seconds, 3),
        "codec": stream.get("codec_name", ""),
        "sample_rate": int(stream.get("sample_rate") or 0),
        "channels": int(stream.get("channels") or 0),
        "bitrate": bitrate,
        "size_bytes": int(fmt.get("size") or source.stat().st_size or 0),
    }


# --------------------------------------------------------------------------- #
# convert
# --------------------------------------------------------------------------- #
def convert(src: str | os.PathLike, dest: str | os.PathLike, *,
            sample_rate: int | None = None, channels: int | None = None,
            bitrate: str | int | None = None, codec: str | None = None,
            extra_args: Sequence[str] = (), timeout: float = 600.0) -> Path:
    """Transcode/reformat ``src`` to ``dest`` with ffmpeg; returns ``dest``.

    Overwrites the destination.  ``bitrate`` accepts ``"192k"`` or ``192000``.
    ``codec`` is an ffmpeg audio codec name (``"libmp3lame"``, ``"aac"``,
    ``"pcm_s16le"``).  Raises ``RuntimeError`` carrying ffmpeg's stderr tail, so
    a bad filter or unsupported codec is diagnosable instead of silent.

    The common ASR prep — anything to 16 kHz mono WAV:

    >>> convert("ref.mp3", "ref16k.wav", sample_rate=16000, channels=1)  # doctest: +SKIP
    PosixPath('ref16k.wav')
    """
    source = Path(src).expanduser()
    target = Path(dest).expanduser()
    if not source.is_file():
        raise FileNotFoundError(str(source))
    target.parent.mkdir(parents=True, exist_ok=True)
    cmd: list[str] = [_binary("ffmpeg"), "-y", "-loglevel", "error", "-i", str(source)]
    if sample_rate:
        cmd += ["-ar", str(int(sample_rate))]
    if channels:
        cmd += ["-ac", str(int(channels))]
    if bitrate:
        text = str(bitrate).strip().lower()
        if text.endswith(("k", "m")) and text[:-1].isdigit():
            cmd += ["-b:a", text]                    # "192k" / "3m": already a rate
        elif text.isdigit():
            # A bare number is bits per second (ffmpeg's own unit), so 192000
            # means 192 kb/s.  The corpus version dropped the last digit here and
            # sent "-b:a 19200k" for 192000.
            cmd += ["-b:a", f"{max(1, round(int(text) / 1000))}k"]
        else:
            cmd += ["-b:a", text]                   # let ffmpeg validate anything else
    if codec:
        cmd += ["-c:a", str(codec)]
    cmd += [str(a) for a in extra_args]
    cmd.append(str(target))
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0 or not target.is_file():
        raise RuntimeError(f"ffmpeg failed ({source.name} -> {target.name}): "
                           f"{(result.stderr or '').strip()[:300]}")
    return target


# --------------------------------------------------------------------------- #
# read / write
# --------------------------------------------------------------------------- #
def read_wav(path: str | os.PathLike) -> tuple[bytes, int, int, int]:
    """Read a WAV file as ``(pcm_bytes, sample_rate, channels, sample_width)``."""
    with _open_wav(path) as handle:
        return (handle.readframes(handle.getnframes()),
                handle.getframerate(), handle.getnchannels(), handle.getsampwidth())


def wav_bytes(pcm: bytes, *, rate: int = 16000, channels: int = 1,
              sampwidth: int = 2) -> bytes:
    """Wrap raw PCM in a WAV container, in memory.

    For serving audio to a browser without touching the disk — the voice-blend
    case, where the clip exists only as a numpy buffer or a blob.
    """
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(sampwidth)
        out.setframerate(rate)
        out.writeframes(pcm)
    return buffer.getvalue()


def write_wav(path: str | os.PathLike, pcm: bytes, *, rate: int = 16000,
              channels: int = 1, sampwidth: int = 2) -> Path:
    """Write raw PCM to a WAV file (parents created); returns the path."""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(target), "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(sampwidth)
        out.setframerate(rate)
        out.writeframes(pcm)
    return target


def _wav_parts(source: str | os.PathLike | bytes) -> tuple[bytes, int, int, int]:
    if isinstance(source, (bytes, bytearray)):
        with _open_wav(source) as handle:
            return (handle.readframes(handle.getnframes()), handle.getframerate(),
                    handle.getnchannels(), handle.getsampwidth())
    return read_wav(source)


# --------------------------------------------------------------------------- #
# join / split
# --------------------------------------------------------------------------- #
def concat_wavs(sources: Iterable[str | os.PathLike | bytes], dest: str | os.PathLike | None = None,
                *, gap_seconds: float = 0.0) -> Path | bytes:
    """Join WAV segments end to end, optionally with silence between them.

    Accepts paths or in-memory WAV bytes (mixed is fine).  With ``dest`` given it
    writes a file and returns the path; without, it returns WAV bytes.

    Raises ``ValueError`` if the inputs differ in sample rate, channel count or
    sample width — convert them to a common format first.  The corpus versions
    assumed identical inputs and silently produced pitched garbage when they
    were not.
    """
    parts = list(sources)
    if not parts:
        raise ValueError("concat_wavs needs at least one input")
    pcm_chunks: list[bytes] = []
    reference: tuple[int, int, int] | None = None
    for index, source in enumerate(parts):
        try:
            pcm, rate, channels, width = _wav_parts(source)
        except wave.Error as exc:
            name = os.path.basename(str(source)) if not isinstance(source, (bytes, bytearray)) else "<bytes>"
            raise ValueError(
                f"concat_wavs: input {index} ({name}) is not a readable WAV "
                f"({exc}). Only WAV can be concatenated here — convert it first, "
                "e.g. convert(src, tmp, sample_rate=16000, channels=1)") from exc
        except OSError as exc:
            raise ValueError(f"concat_wavs: cannot read input {index}: {exc}") from exc
        signature = (rate, channels, width)
        if reference is None:
            reference = signature
        elif signature != reference:
            raise ValueError(
                "concat_wavs: format mismatch at input "
                f"{index}: {(rate, channels, width)} vs {reference} "
                "(rate, channels, sample width) — convert them to a common "
                "format first, e.g. convert(src, tmp, sample_rate=16000, channels=1)")
        pcm_chunks.append(pcm)
    assert reference is not None          # guaranteed: parts is non-empty
    rate, channels, width = reference
    gap = b""
    if gap_seconds > 0:
        gap = b"\x00" * (int(rate * gap_seconds) * width * channels)
    joined: list[bytes] = []
    for index, chunk in enumerate(pcm_chunks):
        if index and gap:
            joined.append(gap)
        joined.append(chunk)
    payload = b"".join(joined)
    if dest is None:
        return wav_bytes(payload, rate=rate, channels=channels, sampwidth=width)
    return write_wav(dest, payload, rate=rate, channels=channels, sampwidth=width)


def chunk_wav(source: str | os.PathLike, seconds: float, *,
              dest_dir: str | os.PathLike | None = None,
              prefix: str | None = None) -> list[Path] | list[bytes]:
    """Split a WAV into consecutive pieces of at most ``seconds`` each.

    Returns file paths when ``dest_dir`` is given, otherwise WAV bytes.  Chunks
    are frame-exact, so no sample is dropped or duplicated; the final piece may
    be shorter.  Names are ``<prefix>_001.wav`` (prefix defaults to the source
    stem).

    >>> len(chunk_wav("book.wav", 60, dest_dir="/tmp/parts"))   # doctest: +SKIP
    24
    """
    if seconds <= 0:
        raise ValueError("chunk_wav: seconds must be > 0")
    pcm, rate, channels, width = read_wav(source)
    frame_bytes = width * channels
    chunk_frames = max(1, int(rate * seconds))
    chunk_bytes = chunk_frames * frame_bytes
    pieces = [pcm[offset:offset + chunk_bytes]
              for offset in range(0, len(pcm), chunk_bytes)] or [b""]
    if dest_dir is None:
        return [wav_bytes(piece, rate=rate, channels=channels, sampwidth=width)
                for piece in pieces]
    target_dir = Path(dest_dir).expanduser()
    target_dir.mkdir(parents=True, exist_ok=True)
    stem = prefix or Path(source).stem
    written: list[Path] = []
    for number, piece in enumerate(pieces, start=1):
        written.append(write_wav(target_dir / f"{stem}_{number:03d}.wav", piece,
                                 rate=rate, channels=channels, sampwidth=width))
    return written
