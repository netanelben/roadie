"""Audio helpers: ffprobe info, decoding, key/BPM analysis, lossy-source detection."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .camelot import Camelot, key_from_pitch_class
from .config import env

log = logging.getLogger("audio")

LOSSLESS_CODECS = ("pcm_", "flac", "alac")


def _need(binary: str) -> str:
    path = shutil.which(binary)
    if not path:
        raise SystemExit(f"{binary} not found — install it with `brew install ffmpeg`")
    return path


@dataclass
class AudioInfo:
    codec: str
    sample_rate: int
    bit_depth: int | None
    channels: int
    duration: float
    bitrate_kbps: int | None
    size: int

    @property
    def lossless(self) -> bool:
        return self.codec.startswith(LOSSLESS_CODECS)

    @property
    def summary(self) -> str:
        if self.lossless:
            return f"{self.codec} {self.sample_rate / 1000:g} kHz/{self.bit_depth or '?'}-bit"
        kbps = f" {self.bitrate_kbps} kbps" if self.bitrate_kbps else ""
        return f"{self.codec}{kbps} {self.sample_rate / 1000:g} kHz"


def probe(path: Path) -> AudioInfo:
    out = subprocess.run(
        [_need("ffprobe"), "-v", "error", "-print_format", "json", "-show_streams",
         "-show_format", "-select_streams", "a:0", str(path)],
        capture_output=True, text=True, check=True).stdout
    data = json.loads(out)
    st = data["streams"][0]
    fmt = data.get("format", {})
    bits = st.get("bits_per_raw_sample") or st.get("bits_per_sample")
    try:
        bits = int(bits) or None
    except (TypeError, ValueError):
        bits = None
    br = st.get("bit_rate") or fmt.get("bit_rate")
    return AudioInfo(
        codec=st.get("codec_name", "?"),
        sample_rate=int(st.get("sample_rate") or 0),
        bit_depth=bits,
        channels=int(st.get("channels") or 0),
        duration=float(fmt.get("duration") or st.get("duration") or 0),
        bitrate_kbps=int(int(br) / 1000) if br else None,
        size=int(fmt.get("size") or path.stat().st_size),
    )


def decode(path: Path, sr: int | None = 22050, mono: bool = True,
           start: float = 0.0, duration: float | None = None) -> tuple[np.ndarray, int]:
    """Decode any audio file to float32 numpy via ffmpeg."""
    if sr is None:
        sr = probe(path).sample_rate
    cmd = [_need("ffmpeg"), "-v", "error", "-nostdin"]
    if start:
        cmd += ["-ss", str(start)]
    cmd += ["-i", str(path)]
    if duration:
        cmd += ["-t", str(duration)]
    cmd += ["-vn", "-ac", "1" if mono else "2", "-ar", str(sr), "-f", "f32le", "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32).copy(), sr


# --- key + BPM -------------------------------------------------------------------

# Krumhansl–Kessler profiles (major / minor), tonic first
_KK_MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
_KK_MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])


@dataclass
class Analysis:
    key: Camelot | None
    key_strength: float
    bpm: float | None
    engine: str


def fold_bpm(bpm: float, lo: float, hi: float) -> float:
    while bpm < lo and bpm > 0:
        bpm *= 2
    while bpm > hi:
        bpm /= 2
    return bpm


def estimate_key(chroma_mean: np.ndarray) -> tuple[Camelot, float]:
    """Correlate a 12-bin chroma profile (C first) against all 24 key profiles."""
    c = (chroma_mean - chroma_mean.mean()) / (chroma_mean.std() + 1e-9)
    scores = []
    for minor, prof in ((False, _KK_MAJOR), (True, _KK_MINOR)):
        p = (prof - prof.mean()) / prof.std()
        for tonic in range(12):
            scores.append((float(np.dot(c, np.roll(p, tonic)) / 12), tonic, minor))
    scores.sort(reverse=True)
    best, second = scores[0], scores[1]
    return key_from_pitch_class(best[1], best[2]), round(best[0] - second[0], 3)


def _bpm_range() -> tuple[float, float]:
    raw = env("DJ_BPM_FOLD", "85-175")
    try:
        lo, hi = (float(x) for x in raw.split("-"))
        return lo, hi
    except ValueError:
        return 85.0, 175.0


def analyze(path: Path, engine: str = "auto") -> Analysis:
    if engine in ("auto", "essentia"):
        try:
            return _analyze_essentia(path)
        except ImportError:
            if engine == "essentia":
                raise SystemExit("essentia is not installed (pip install essentia)")
    return _analyze_librosa(path)


def _analyze_librosa(path: Path) -> Analysis:
    import librosa

    y, sr = decode(path, sr=22050)
    if y.size < sr * 10:
        raise ValueError("audio too short to analyse")
    # key: harmonic part only, constant-Q chroma
    harmonic = librosa.effects.harmonic(y, margin=4)
    chroma = librosa.feature.chroma_cqt(y=harmonic, sr=sr, bins_per_octave=36)
    key, strength = estimate_key(chroma.mean(axis=1))
    # tempo: median of a local tempo track is steadier than a single global estimate
    hop = 256
    oenv = librosa.onset.onset_strength(y=y, sr=sr, hop_length=hop)
    coarse = float(np.median(librosa.feature.tempo(
        onset_envelope=oenv, sr=sr, hop_length=hop, aggregate=None, start_bpm=124)))
    bpm = refine_bpm(oenv, sr, hop, coarse) or coarse
    lo, hi = _bpm_range()
    bpm = fold_bpm(bpm, lo, hi)
    return Analysis(key, strength, round(bpm, 1), "librosa")


def refine_bpm(oenv: np.ndarray, sr: int, hop: int, coarse: float) -> float | None:
    """The tempogram is quantised (~3 BPM steps); fit a line through tracked beats instead."""
    import librosa

    _, beats = librosa.beat.beat_track(onset_envelope=oenv, sr=sr, hop_length=hop,
                                       start_bpm=coarse, units="time", tightness=400)
    if len(beats) < 16:
        return None
    b = np.asarray(beats)
    cut = len(b) // 10
    b = b[cut:len(b) - cut]  # ignore intro/outro
    period = np.polyfit(np.arange(len(b)), b, 1)[0]
    if period <= 0:
        return None
    refined = 60.0 / period
    # beat tracking may lock to a multiple; keep it only if it agrees with the coarse tempo
    for mult in (1.0, 2.0, 0.5):
        if abs(refined * mult - coarse) / coarse < 0.04:
            return refined * mult
    return None


def _analyze_essentia(path: Path) -> Analysis:
    import essentia.standard as es  # type: ignore

    y, sr = decode(path, sr=44100)
    key_name, scale, strength = es.KeyExtractor(profileType="edma")(y)
    from .camelot import parse_key
    key = parse_key(f"{key_name}{'m' if scale == 'minor' else ''}")
    bpm, *_ = es.RhythmExtractor2013(method="multifeature")(y)
    lo, hi = _bpm_range()
    return Analysis(key, round(float(strength), 3), round(fold_bpm(float(bpm), lo, hi), 1), "essentia")


# --- quality ----------------------------------------------------------------------

def spectral_cutoff_hz(path: Path, seconds: float = 60.0) -> float | None:
    """Estimate the highest frequency with real content.

    MP3/AAC encoders low-pass the signal (~16 kHz at 128 kbps, ~19-20 kHz at 320),
    so a 'lossless' file with a hard wall around 16 kHz was likely transcoded.
    """
    info = probe(path)
    start = max(0.0, info.duration / 2 - seconds / 2)
    y, sr = decode(path, sr=info.sample_rate, start=start, duration=seconds)
    if y.size < 8192:
        return None
    n = 8192
    hop = n // 2
    frames = np.lib.stride_tricks.sliding_window_view(y, n)[::hop]
    window = np.hanning(n).astype(np.float32)
    spec = np.abs(np.fft.rfft(frames * window, axis=1)).mean(axis=0)
    db = 20 * np.log10(spec + 1e-12)
    freqs = np.fft.rfftfreq(n, 1 / sr)
    # look for a "brick wall": a big level drop across a narrow band. Real masters roll off
    # gradually; MP3/AAC encoders cut hard at their low-pass frequency.
    nyq = sr / 2
    best_drop, best_fc = 0.0, None
    for fc in np.arange(11000, min(21000, nyq * 0.95), 100):
        below = db[(freqs >= fc - 1000) & (freqs < fc)]
        above = db[(freqs >= fc + 100) & (freqs < min(fc + 1100, nyq * 0.98))]
        if below.size < 4 or above.size < 4:
            continue
        drop = float(np.median(below) - np.median(above))
        if drop > best_drop:
            best_drop, best_fc = drop, float(fc)
    return best_fc if best_drop >= 25 else None


def quality_flags(path: Path, info: AudioInfo | None = None, check_spectrum: bool = True) -> list[str]:
    info = info or probe(path)
    flags: list[str] = []
    if not info.lossless:
        flags.append(f"lossy file ({info.summary})")
    if info.sample_rate and info.sample_rate < 44100:
        flags.append(f"low sample rate {info.sample_rate} Hz")
    if info.lossless and info.bit_depth not in (16, 24):
        flags.append(f"unusual bit depth {info.bit_depth}")
    if info.lossless and check_spectrum:
        try:
            cut = spectral_cutoff_hz(path)
        except Exception as exc:  # pragma: no cover
            log.debug("spectrum check failed for %s: %s", path, exc)
            cut = None
        if cut is not None:
            if cut < 16500:
                flags.append(f"likely lossy-sourced: spectrum cuts off at {cut / 1000:.1f} kHz")
            elif cut < 20500:
                flags.append(f"possibly lossy-sourced: hard cutoff at {cut / 1000:.1f} kHz")
    return flags


def extract_cover(path: Path, dest: Path) -> bool:
    """Pull embedded cover art (spotDL embeds the Spotify artwork)."""
    try:
        from mutagen import File as MFile

        f = MFile(path)
        if f is None or f.tags is None:
            return False
        data = None
        if hasattr(f.tags, "get") and f.tags.get("covr"):
            data = bytes(f.tags["covr"][0])
        else:
            for k in list(f.tags.keys()):
                if str(k).startswith("APIC"):
                    data = f.tags[k].data
                    break
        if not data and hasattr(f, "pictures") and f.pictures:
            data = f.pictures[0].data
        if not data:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return True
    except Exception as exc:  # pragma: no cover
        log.debug("no cover for %s: %s", path, exc)
        return False


def read_tags(path: Path) -> tuple[str, str]:
    """Return (artist, title) from tags, or ('','')."""
    try:
        from mutagen import File as MFile

        f = MFile(path, easy=True)
        if f is None or not f.tags:
            return "", ""
        artist = (f.tags.get("artist") or [""])[0]
        title = (f.tags.get("title") or [""])[0]
        return str(artist), str(title)
    except Exception:
        return "", ""
