"""Audio alignment + remux engine for dubgraft.

Lines a donor release up against your file using the shared original-language
audio, rebuilds the donor's dub track on your file's timeline, and remuxes it
into your file (video and existing tracks copied untouched).
"""
import json
import os
import subprocess

import numpy as np
from scipy.signal import fftconvolve

ENV_RATE = 100          # envelope samples per second
SR = 48000              # output audio sample rate
WIN = 20.0              # seconds per alignment window
SEARCH = 8.0            # +/- seconds searched around the running offset
MIN_CONF = 0.35         # min normalised correlation to trust a window
MERGE_TOL = 0.06        # seconds: windows within this share a segment

LANG_ALIASES = {
    "eng": ["eng", "en", "english"], "jpn": ["jpn", "ja", "jap", "japanese"],
    "spa": ["spa", "es", "spanish", "español", "castellano", "latino"],
    "por": ["por", "pt", "portuguese", "português"], "fra": ["fra", "fre", "fr", "french", "français"],
    "deu": ["deu", "ger", "de", "german", "deutsch"], "ita": ["ita", "it", "italian", "italiano"],
    "kor": ["kor", "ko", "korean"], "zho": ["zho", "chi", "zh", "chinese", "mandarin", "cantonese"],
    "hin": ["hin", "hi", "hindi"], "ara": ["ara", "ar", "arabic"], "rus": ["rus", "ru", "russian"],
}


class GraftError(Exception):
    pass


def _run(cmd, **kw):
    try:
        return subprocess.run(cmd, check=True, **kw)
    except subprocess.CalledProcessError as e:
        err = (e.stderr or b"")[-500:].decode(errors="replace") if isinstance(e.stderr, bytes) else ""
        raise GraftError(f"{cmd[0]} failed: {err.strip()}") from e


def probe(path):
    out = _run(["ffprobe", "-v", "error", "-show_entries",
                "stream=index,codec_type,codec_name:stream_tags=language,title:format=duration",
                "-of", "json", path], capture_output=True).stdout
    return json.loads(out)


def audio_streams(info):
    return [s for s in info["streams"] if s.get("codec_type") == "audio"]


def stream_lang(s):
    tags = s.get("tags", {})
    lang = (tags.get("language") or "").lower()
    title = (tags.get("title") or "").lower()
    for code, names in LANG_ALIASES.items():
        if lang in names:
            return code
    for code, names in LANG_ALIASES.items():
        if any(n in title.split() or n == title for n in names if len(n) > 2):
            return code
    return None


def has_language(path, lang):
    return any(stream_lang(s) == lang for s in audio_streams(probe(path)))


def _decode(path, stream_index, rate, channels):
    raw = _run(["ffmpeg", "-v", "error", "-i", path, "-map", f"0:{stream_index}",
                "-ac", str(channels), "-ar", str(rate), "-f", "f32le", "-"],
               capture_output=True).stdout
    a = np.frombuffer(raw, dtype=np.float32)
    return a.reshape(-1, channels) if channels > 1 else a


def envelope(path, stream_index):
    a = _decode(path, stream_index, 8000, 1)
    hop = 8000 // ENV_RATE
    n = len(a) // hop
    if n < ENV_RATE * 30:
        raise GraftError("audio too short to align")
    e = np.log1p(1000 * np.sqrt((a[: n * hop].reshape(n, hop) ** 2).mean(axis=1)))
    e = np.maximum(np.diff(e, prepend=e[0]), 0)
    return (e - e.mean()) / (e.std() + 1e-9)


def _best_lag(ref, seg, lo, hi):
    lo, hi = max(lo, 0), min(hi, len(ref))
    if hi - lo < len(seg) + 1:
        return None, 0.0
    region = ref[lo:hi]
    c = fftconvolve(region, seg[::-1], mode="valid")
    cs = np.concatenate([[0.0], np.cumsum(region ** 2)])
    sq = cs[len(seg):] - cs[: len(cs) - len(seg)]       # sliding window energy, O(n)
    c = c / (np.sqrt(sq * (seg ** 2).sum()) + 1e-9)
    i = int(np.argmax(c))
    return lo + i, float(c[i])


def _global(tgt, don):
    mid = len(tgt) // 2
    start = max(0, mid - 60 * ENV_RATE)
    pos, conf = _best_lag(don, tgt[start: mid + 60 * ENV_RATE], 0, len(don))
    return (None, 0.0) if pos is None else (pos - start, conf)


def _windows(tgt, don, run_off):
    w, s, n = int(WIN * ENV_RATE), int(SEARCH * ENV_RATE), len(tgt)
    wins = []
    for t0 in range(0, n - w // 2, w):
        seg = tgt[t0: t0 + w]
        if seg.std() < 0.2:
            wins.append((t0, None, 0.0))
            continue
        pos, conf = _best_lag(don, seg, t0 + run_off - s, t0 + run_off + s + len(seg))
        if pos is None or conf < MIN_CONF:
            pos, conf = _best_lag(don, seg, 0, len(don))
        if pos is not None and conf >= MIN_CONF:
            run_off = pos - t0
            wins.append((t0, run_off, conf))
        else:
            wins.append((t0, None, conf))
    return wins


def _segments(wins, n):
    known = [(t, o) for t, o, _ in wins if o is not None]
    if not known:
        raise GraftError("could not align any part of the episode")
    segs = []
    for t, o, _ in wins:
        if o is None:
            o = min(known, key=lambda k: abs(k[0] - t))[1]
        if segs and abs(segs[-1][2] - o) <= MERGE_TOL * ENV_RATE:
            continue
        if segs:
            segs[-1][1] = t
        segs.append([t, None, o])
    segs[-1][1] = n
    return segs


def _refine(tgt, don, segs):
    w = int(WIN * ENV_RATE)

    def prod(lo, hi, off):
        x = np.arange(lo, hi)
        d = x + off
        ok = (d >= 0) & (d < len(don))
        p = np.zeros(hi - lo)
        p[ok] = tgt[x[ok]] * don[d[ok]]
        return p

    for i in range(len(segs) - 1):
        a, b = segs[i], segs[i + 1]
        lo, hi = max(a[0], b[0] - w), min(b[1], b[0] + w)
        if hi - lo < 2:
            continue
        cs0 = np.concatenate([[0], np.cumsum(prod(lo, hi, a[2]))])
        cs1 = np.concatenate([[0], np.cumsum(prod(lo, hi, b[2]))])
        a[1] = b[0] = lo + int(np.argmax(cs0 + (cs1[-1] - cs1)))
    return [(a / ENV_RATE, b / ENV_RATE, off / ENV_RATE) for a, b, off in segs]


def _build(dub, segs, total_s):
    out = np.zeros((int(total_s * SR), dub.shape[1]), dtype=np.float32)
    for a, b, off in segs:
        ta, tb = int(a * SR), min(int(b * SR), len(out))
        da, db = ta + int(off * SR), tb + int(off * SR)
        if da < 0:
            ta -= da; da = 0
        if db > len(dub):
            tb -= db - len(dub); db = len(dub)
        if tb > ta:
            out[ta:tb] = dub[da:db]
    return out


def _sync_check(path, new_idx, ref_idx):
    """Re-measure the finished file: dub vs original should agree at lag 0."""
    eng, ref = envelope(path, new_idx), envelope(path, ref_idx)
    w, s = int(WIN * ENV_RATE), ENV_RATE
    lags = []
    for t0 in range(0, min(len(ref), len(eng)) - w, w):
        seg = ref[t0: t0 + w]
        if seg.std() < 0.2:
            continue
        pos, c = _best_lag(eng, seg, t0 - s, t0 + s + w)
        if pos is not None and c > 0.3:
            lags.append((pos - t0) * 1000 / ENV_RATE)
    if not lags:
        return {"checked": 0, "in_sync": None, "median_ms": None}
    lags = np.array(lags)
    return {"checked": len(lags), "in_sync": float((abs(lags) <= 40).mean()),
            "median_ms": float(np.median(lags))}


def graft(target, donor, output, dub_lang, progress=lambda msg: None):
    """Build OUTPUT = TARGET + dub track from DONOR. Returns a report dict."""
    t_info, d_info = probe(target), probe(donor)
    t_aud, d_aud = audio_streams(t_info), audio_streams(d_info)
    if not t_aud:
        raise GraftError("your file has no audio track to align against")
    d_dub = next((s for s in d_aud if stream_lang(s) == dub_lang), None)
    if d_dub is None:
        raise GraftError(f"donor has no {dub_lang} audio "
                         f"({', '.join(stream_lang(s) or '?' for s in d_aud)})")
    t_ref = t_aud[0]
    ref_lang = stream_lang(t_ref)

    progress("analysing audio")
    tgt = envelope(target, t_ref["index"])
    candidates = [s for s in d_aud if s is not d_dub]
    if ref_lang:
        same = [s for s in candidates if stream_lang(s) == ref_lang]
        candidates = same or candidates
    if not candidates:
        candidates = [d_dub]   # donor only has the dub; align on music/effects
    best = None
    for s in candidates:
        don = envelope(donor, s["index"])
        off, conf = _global(tgt, don)
        if off is not None and (best is None or conf > best[2]):
            best = (s, don, conf, off)
    if best is None:
        raise GraftError("could not line the donor up with your file")
    d_ref, don, gconf, off = best

    progress("aligning")
    wins = _windows(tgt, don, off)
    segs = _refine(tgt, don, _segments(wins, len(tgt)))
    good = [c for _, o, c in wins if o is not None]
    report = {
        "coverage": len(good) / max(1, len(wins)),
        "median_conf": float(np.median(good)) if good else 0.0,
        "global_conf": gconf,
        "segments": [{"start": a, "end": b, "offset": o} for a, b, o in segs],
    }
    if report["coverage"] < 0.6 or report["median_conf"] < 0.4:
        raise GraftError(f"donor doesn't match this episode (aligned {report['coverage']:.0%}, "
                         f"confidence {report['median_conf']:.2f})")

    progress("building dub track")
    total = len(tgt) / ENV_RATE
    track = _build(_decode(donor, d_dub["index"], SR, 2), segs, total)
    wav = output + ".dub.wav"
    _run(["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "2",
          "-i", "-", "-c:a", "pcm_s16le", wav], input=track.tobytes(), capture_output=True)
    del track

    progress("muxing")
    n_t_audio = len(t_aud)
    name = {"eng": "English", "jpn": "Japanese", "spa": "Spanish", "por": "Portuguese",
            "fra": "French", "deu": "German", "ita": "Italian", "kor": "Korean",
            "zho": "Chinese", "hin": "Hindi", "ara": "Arabic", "rus": "Russian"}.get(dub_lang, dub_lang)
    cmd = ["ffmpeg", "-v", "error", "-y", "-fflags", "+genpts", "-i", target, "-i", wav,
           "-map", "0:v?", "-map", "0:a", "-map", "0:s?", "-map", "0:t?", "-map", "1:a:0",
           "-c", "copy", f"-c:a:{n_t_audio}", "aac", f"-b:a:{n_t_audio}", "160k",
           f"-metadata:s:a:{n_t_audio}", f"language={dub_lang}",
           f"-metadata:s:a:{n_t_audio}", f"title={name} (dubgraft)",
           "-disposition:a", "0", f"-disposition:a:{n_t_audio}", "default"]
    if ref_lang is None:
        guess = stream_lang(d_ref)
        if guess:
            cmd += ["-metadata:s:a:0", f"language={guess}"]
    _run(cmd + [output], capture_output=True)
    os.remove(wav)

    progress("checking sync")
    out_aud = audio_streams(probe(output))
    report["sync"] = _sync_check(output, out_aud[n_t_audio]["index"], out_aud[0]["index"])
    sync = report["sync"]
    if sync["checked"] >= 5 and sync["in_sync"] < 0.7:
        raise GraftError(f"finished file failed the sync check ({sync['in_sync']:.0%} in sync)")
    return report
