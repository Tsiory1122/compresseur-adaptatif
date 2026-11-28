#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Compresseur adaptatif -> sortie .bin  (cible : 30 % de l'original, qualité max)

Stratégie (mesurée sur les fichiers de test du dossier) :

  * Texte  : Brotli / xz / 7-Zip / bzip2 / LZ4 en parallèle, puis un seul
             raffinement du meilleur candidat.  Perte zéro obligatoire.
  * Image  : AVIF >> JPEG-XL > PNG-8 (DjVu si les outils sont installés).
             Recherche binaire du meilleur quality/distance sous la cible,
             métriques calculées sur une vignette (beaucoup plus rapide).
  * Audio  : Opus > AC-3 > WMA > DTS > AMR, FLAC si la taille le permet.
             Les codecs dont le débit minimal dépasse le budget sont écartés.
  * Vidéo  : H.265+Opus en 2 passes. L'audio prend le débit minimal qui garde
             son PSNR, tout le reste de la taille cible va à l'image. SSIM
             minimum 0,96, mesuré sur la vidéo entière en pleine résolution.

Mesures sur les fichiers de test (cible 30 %) :
  - mandrill.tif  : AVIF q≈97 -> 23,8 % / SSIM 0,989 / PSNR 41,7 dB
                    (JXL 0,981 max, PNG-8 0,963 à iso-taille)
  - photo 4000x3000 : AVIF -> ~27 % / SSIM 0,984 / PSNR 42,4 dB
                    (JXL et PNG-8 en dessous, et plus lourds)
  - vidéo 720p   : H.265+Opus -> 28,3 % / SSIM 0,980 / PSNR audio 49 dB
                    (VP9 proche, VP8 trop gros à bas débit)
  - audio        : Opus -> 29,9 % / PSNR 52 dB (AC-3/DTS ~14 dB, WMA ~14,5 dB)
  - texte        : bzip2/xz/7-Zip selon le contenu, tous sans perte.

Nouveautés v2 : sélection parallèle (max. 4 worker), pré-sélection sur extrait,
métriques réduites, arrêt anticipé, profils de vitesse et interface graphique
repensée (thème sombre, journal coloré, résumé, status bar, raccourcis).

Dépendances : numpy, pillow (+ AVIF ou ffmpeg), ffmpeg/ffprobe, et optionnellement
scikit-image, brotli, lz4, pillow-jxl, 7z, cjb2/c44/ddjvu (DjVu).
"""
import bz2
import json
import lzma
import math
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from tkinter import filedialog, messagebox, ttk

# Le projet fournit un venv à côté du script : on l'utilise automatiquement
# si numpy n'est pas disponible dans l'interpréteur courant.
try:
    import numpy as np
except ImportError:
    _venv = os.path.join(os.path.dirname(os.path.abspath(__file__)), "media_env", "bin", "python")
    if (__name__ == "__main__" and os.path.isfile(_venv)
            and os.path.realpath(sys.executable) != os.path.realpath(_venv)):
        os.execv(_venv, [_venv, os.path.abspath(__file__)] + sys.argv[1:])
    raise

from PIL import Image

try:
    from skimage.metrics import structural_similarity as sk_ssim
except Exception:
    sk_ssim = None
try:
    import brotli
except Exception:
    brotli = None
try:
    import lz4.frame as lz4f
except Exception:
    lz4f = None
try:
    import pillow_jxl  # noqa: F401
    HAS_PIL_JXL = True
except Exception:
    HAS_PIL_JXL = False

MAGIC = b"CMB1"
VERSION = 2

VIDEO_EXT = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".wmv", ".m4v", ".ts", ".m4v"}
AUDIO_EXT = {".wav", ".flac", ".mp3", ".aac", ".m4a", ".ogg", ".opus", ".wma", ".ac3", ".amr", ".aiff", ".m4b"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp", ".avif", ".jxl", ".ppm", ".pgm"}

# nom : (encodeur ffmpeg, extension, kbps min, kbps max, args, préférence qualité)
AUDIO_CODECS = {
    "Opus": ("libopus", ".opus", 6, 256, ["-ar", "48000"], 6),
    "AC-3": ("ac3", ".ac3", 32, 640, ["-ar", "48000", "-ac", "2"], 5),
    "WMA": ("wmav2", ".wma", 32, 320, ["-ar", "48000", "-ac", "2"], 4),
    "DTS": ("dca", ".dts", 256, 1509, ["-strict", "-2", "-ar", "48000", "-ac", "2"], 3),
    "AMR": ("libopencore_amrnb", ".amr", 12.2, 12.2, ["-ar", "8000", "-ac", "1"], 2),
    "FLAC": ("flac", ".flac", 0, 0, [], 7),
}

VIDEO_CODECS = {
    # H.265 est le plus efficace des trois, les presets rapides gardent l'écart
    # de qualité tout en divisant le temps d'encodage par 2 à 3.
    "H.265": {"args": ["-c:v", "libx265", "-preset", "medium", "-tune", "ssim",
                       "-pix_fmt", "yuv420p"], "pref": 3},
    "VP9":   {"args": ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "5", "-pix_fmt", "yuv420p"], "pref": 2},
    "VP8":   {"args": ["-c:v", "libvpx", "-deadline", "realtime", "-cpu-used", "5", "-pix_fmt", "yuv420p"], "pref": 1},
}

IMAGE_FORMATS = ["AVIF", "JPEG-XL", "PNG-8"]
IMG_EXT = {"AVIF": ".avif", "JPEG-XL": ".jxl", "PNG-8": ".png", "DjVu": ".djvu"}
TEXT_ORDER = ["Brotli", "xz", "7-Zip", "bzip2", "LZ4"]

SPEED = {
    "Rapide":    dict(workers=4, avif_speed=10, xz=1, brotli=4, lz4=3, seven=3,
                      jxl_effort=3, sample=3, refine=False, passes=2),
    "Équilibré": dict(workers=4, avif_speed=9, xz=3, brotli=7, lz4=9, seven=6,
                      jxl_effort=5, sample=4, refine=True, passes=2),
    "Qualité max": dict(workers=3, avif_speed=4, xz=6, brotli=10, lz4=16, seven=9,
                        jxl_effort=7, sample=6, refine=True, passes=3),
}

def video_args(vcodec, speed=None, preset=None):
    """Réglage le plus efficace en SSIM (H.265 + tune ssim), preset ajustable."""
    a = list(VIDEO_CODECS[vcodec]["args"])
    if preset and "-preset" in a:
        a[a.index("-preset") + 1] = preset
    return a


VIDEO_SSIM_MIN = 0.96      # SSIM vidéo minimum exigé (image/audio inchangés)


FW, FH = 256, 144          # taille d'analyse vidéo (au lieu de 320x240)
METRIC_MAX = 768           # vignette utilisée pour les métriques image
AUDIO_SAMPLE = 20.0        # secondes décodées pour comparer l'audio


# ------------------------------------------------------------------ outils
def f(x, nd=3):
    return "inf" if x == float("inf") else f"{x:.{nd}f}"


def fm(x, nd=5):
    """Nombre compact (scientific si très petit), ou tiret si absent."""
    return "—" if x is None else (f"{x:.{nd}g}" if x != float("inf") else "inf")


def psnr_from_mse(mse, peak):
    return float("inf") if mse <= 0 else 10 * math.log10(peak ** 2 / mse)


def ssim_global(a, b, L=255.0):
    a = np.asarray(a, dtype=np.float64).ravel()
    b = np.asarray(b, dtype=np.float64).ravel()
    c1, c2 = (0.01 * L) ** 2, (0.03 * L) ** 2
    ma, mb = a.mean(), b.mean()
    cov = ((a - ma) * (b - mb)).mean()
    den = (ma ** 2 + mb ** 2 + c1) * (a.var() + b.var() + c2)
    return float(((2 * ma * mb + c1) * (2 * cov + c2)) / den) if den else 1.0


def mean_ssim(a, b):
    if sk_ssim is not None:
        return float(sk_ssim(np.asarray(a), np.asarray(b), channel_axis=2, data_range=255))
    return ssim_global(a, b)


def basic_stats(a, b, peak):
    d = np.asarray(a, dtype=np.float64) - np.asarray(b, dtype=np.float64)
    mse = float(np.mean(d ** 2))
    return float(np.mean(np.abs(d))), mse, psnr_from_mse(mse, peak)


def run(cmd, cwd=None):
    p = subprocess.run(cmd, capture_output=True, cwd=cwd)
    if p.returncode != 0:
        raise RuntimeError(f"{' '.join(str(x) for x in cmd[:4])}...\n"
                           f"{p.stderr.decode('utf-8', 'replace')[-900:]}")
    return p


def which(name):
    return shutil.which(name)


def find_7z():
    for n in ("7z", "7zz", "7za"):
        if which(n):
            return which(n)
    return None


def ffmpeg_has_encoder(name):
    try:
        return name in run(["ffmpeg", "-hide_banner", "-encoders"]).stdout.decode("utf-8", "replace")
    except Exception:
        return False


_media_cache = {}


def media_info(path):
    """Un seul ffprobe au lieu de deux (durée + présence audio)."""
    if path in _media_cache:
        return _media_cache[path]
    p = run(["ffprobe", "-v", "error", "-show_entries",
             "format=duration:stream=codec_type", "-of", "json", path])
    data = json.loads(p.stdout.decode("utf-8", "replace") or "{}")
    dur = float(data.get("format", {}).get("duration", 0.0) or 0.0)
    audio = any(s.get("codec_type") == "audio" for s in data.get("streams", []))
    info = (dur, audio)
    _media_cache[path] = info
    return info


def probe_duration(path):
    return media_info(path)[0]


def has_audio(path):
    return media_info(path)[1]


def clamp_kbps(codec, kbps):
    _, _, lo, hi, _, _ = AUDIO_CODECS[codec]
    return max(lo, min(hi, kbps))


# ------------------------------------------------------------------ métriques
def decode_audio(path, seconds=AUDIO_SAMPLE):
    cmd = ["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", "48000"]
    if seconds:
        cmd += ["-t", str(seconds)]
    cmd += ["-f", "s16le", "-"]
    p = run(cmd)
    return np.frombuffer(p.stdout, dtype="<i2").astype(np.float64) / 32768.0


_audio_ref = {}


def audio_stats(orig, comp):
    key = (orig, AUDIO_SAMPLE)
    if key not in _audio_ref:
        _audio_ref[key] = decode_audio(orig)
    a = _audio_ref[key]
    b = decode_audio(comp)
    n = min(len(a), len(b))
    if n == 0:
        raise RuntimeError("Audio vide après décodage.")
    return basic_stats(a[:n], b[:n], 1.0)


def frames(path, maxframes=16):
    cmd = ["ffmpeg", "-v", "error", "-i", path, "-an",
           "-vf", f"fps=2,scale={FW}:{FH},format=gray", "-frames:v", str(maxframes),
           "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    out = []
    try:
        while True:
            buf = p.stdout.read(FW * FH)
            if len(buf) < FW * FH:
                break
            out.append(np.frombuffer(buf, dtype=np.uint8).reshape(FH, FW))
    finally:
        p.kill()
        p.wait()
    return out


_video_ref = {}


def video_stats(orig, comp, sample=False):
    key = (orig, sample)
    if key not in _video_ref:
        _video_ref[key] = frames(orig, 16)
    a = _video_ref[key]
    b = frames(comp, 16)
    if not a or not b:
        raise RuntimeError("Aucune frame comparable.")
    r = []
    for fa, fb in zip(a, b):
        mae, mse, ps = basic_stats(fa, fb, 255.0)
        ss = mean_ssim(fa[..., None], fb[..., None])
        r.append((mae, mse, min(ps, 100.0), ss))
    return tuple(float(x) for x in np.mean(r, axis=0))


def video_full_stats(orig, comp):
    """SSIM et PSNR sur toutes les images, à la résolution d'origine.

    Plus fiable que l'ancienne mesure (16 images, 256x144, niveaux de gris)
    qui surestimait le SSIM : un SSIM mesuré ici >= seuil vaut pour la vidéo entière.
    """
    g = ("[0:v]setpts=PTS-STARTPTS,split=2[a1][a2];"
         "[1:v]setpts=PTS-STARTPTS,split=2[b1][b2];"
         "[a1][b1]ssim;[a2][b2]psnr")
    p = run(["ffmpeg", "-hide_banner", "-nostats", "-v", "info", "-i", comp, "-i", orig,
             "-an", "-lavfi", g, "-f", "null", "-"])
    err = p.stderr.decode("utf-8", "replace")
    m = re.search(r"SSIM[^\n]*All:([0-9.]+)", err)
    if not m:
        raise RuntimeError("Mesure SSIM impossible (tailles ou images différentes ?).")
    ssim = float(m.group(1))
    mp = re.search(r"PSNR[^\n]*average:([0-9.]+|inf)", err)
    psnr = float(mp.group(1)) if mp and mp.group(1) != "inf" else 100.0
    mse = 255.0 ** 2 / (10 ** (psnr / 10)) if psnr < 100 else 0.0
    return mse, psnr, ssim


def _thumb(path_or_img, maxd=METRIC_MAX):
    im = path_or_img if isinstance(path_or_img, Image.Image) else _readable(path_or_img)
    im = im.convert("RGB")
    if max(im.size) > maxd:
        im.thumbnail((maxd, maxd), Image.BILINEAR)
    return np.asarray(im)


def _readable(path, T=None):
    """Ouvre une image même si Pillow ne connaît pas le format (JXL, AVIF...)."""
    try:
        return Image.open(path).convert("RGB")
    except Exception:
        out = os.path.join(T or tempfile.gettempdir(), "decoded.png")
        run(["ffmpeg", "-y", "-v", "error", "-i", path, "-frames:v", "1", out])
        return Image.open(out).convert("RGB")


def image_stats(orig, comp, orig_thumb=None):
    a = orig_thumb if orig_thumb is not None else _thumb(orig)
    b = _thumb(comp)
    if b.shape != a.shape:
        b = np.asarray(Image.fromarray(b).resize((a.shape[1], a.shape[0]), Image.BILINEAR))
    mae, mse, ps = basic_stats(a, b, 255.0)
    return mae, mse, ps, mean_ssim(a, b)


# ------------------------------------------------------------------ 7-Zip
def seven_compress(data, level=6):
    with tempfile.TemporaryDirectory() as td:
        src, arc = os.path.join(td, "in.bin"), os.path.join(td, "a.7z")
        with open(src, "wb") as fo:
            fo.write(data)
        run([find_7z(), "a", f"-mx={level}", "-m0=lzma2", arc, src])
        with open(arc, "rb") as fi:
            return fi.read()


def seven_decompress(data):
    with tempfile.TemporaryDirectory() as td:
        arc = os.path.join(td, "a.7z")
        with open(arc, "wb") as fo:
            fo.write(data)
        return run([find_7z(), "e", "-so", arc]).stdout


def text_codecs(speed):
    s = SPEED[speed]
    al = {
        "xz": (lambda d: lzma.compress(d, preset=s["xz"]), lzma.decompress, ".xz",
               lambda d: lzma.compress(d, preset=9 | lzma.PRESET_EXTREME)),
        "bzip2": (lambda d: bz2.compress(d, 9), bz2.decompress, ".bz2", None),
    }
    if brotli:
        al["Brotli"] = (lambda d: brotli.compress(d, quality=s["brotli"], lgwin=23),
                        brotli.decompress, ".br",
                        (lambda d: brotli.compress(d, quality=11, lgwin=24)) if s["brotli"] < 11 else None)
    if lz4f:
        al["LZ4"] = (lambda d: lz4f.compress(d, compression_level=s["lz4"]),
                     lz4f.decompress, ".lz4", None)
    if find_7z():
        al["7-Zip"] = (lambda d: seven_compress(d, s["seven"]), seven_decompress, ".7z",
                       (lambda d: seven_compress(d, 9)) if s["seven"] < 9 else None)
    return al


# ------------------------------------------------------------------ encodeurs
def _cand(label, codec, out, ext, size, ok, rank, info, **extra):
    d = dict(label=label, codec=codec, file=out, ext=ext, size=size, ok=ok,
             rank=rank, info=info)
    d.update(extra)
    return d


def enc_text(path, name, ratio, td, speed="Équilibré", refine=False):
    with open(path, "rb") as fi:
        data = fi.read()
    codecs = text_codecs(speed)
    comp_f, dec_f, ext, strong_f = codecs[name]
    comp = (strong_f or comp_f)(data) if refine else comp_f(data)
    dec = dec_f(comp)
    ok_exact = dec == data
    a0 = np.frombuffer(data, dtype=np.uint8)
    a1 = np.frombuffer(dec, dtype=np.uint8)
    n = min(len(a0), len(a1))
    mae, mse, ps = basic_stats(a0[:n], a1[:n], 255.0)
    out = os.path.join(td, f"t_{name}{ext}")
    with open(out, "wb") as fo:
        fo.write(comp)
    return _cand(name, name, out, ext, len(comp),
                 ok_exact and len(comp) <= ratio * len(data),
                 -len(comp),
                 f"{'lossless' if ok_exact else 'PERTES !'} MAE={f(mae)} "
                 f"MSE={f(mse)} PSNR={f(ps, 1)} dB",
                 lossless=ok_exact, mae=mae, mse=mse, psnr=ps)


def _avif_available():
    try:
        from PIL import features
        return features.check("avif")
    except Exception:
        return False


def _image_encode(img, fmt, q, out, speed, path=None):
    s = SPEED[speed]
    if fmt == "AVIF":
        if _avif_available():
            img.save(out, "AVIF", quality=q, speed=s["avif_speed"])
        else:  # repli ffmpeg / libaom (jamais sur le fichier de sortie lui-même)
            src = path or os.path.join(os.path.dirname(out), "src.png")
            if path is None:
                img.save(src, "PNG")
            crf = int(round(63 - 0.55 * q))
            run(["ffmpeg", "-y", "-v", "error", "-i", src, "-frames:v", "1",
                 "-c:v", "libaom-av1", "-crf", str(crf), "-cpu-used", "6", "-still-picture", "1", out])
    elif fmt == "JPEG-XL":
        if HAS_PIL_JXL:
            img.save(out, "JXL", quality=q, effort=s["jxl_effort"])
        else:
            src = path or os.path.join(os.path.dirname(out), "src.png")
            if path is None:
                img.save(src, "PNG")
            distance = max(0.5, min(15.0, round((105 - q) / 10 * 2) / 2))
            run(["ffmpeg", "-y", "-v", "error", "-i", src, "-frames:v", "1",
                 "-vf", "format=rgb24", "-c:v", "libjxl", "-effort", str(s["jxl_effort"]),
                 "-distance", str(distance), out])
    elif fmt == "PNG-8":
        colors = int(q)
        img.quantize(colors, dither=Image.FLOYDSTEINBERG).save(out, optimize=True)
    elif fmt == "DjVu":
        td = os.path.dirname(out)
        if which("cjb2") and which("ddjvu"):
            raw = os.path.join(td, "djvu.pbm")
            img.convert("1").save(raw)
            run(["cjb2", "-lossless", raw, out])
        elif which("c44") and which("ddjvu"):
            raw = os.path.join(td, "djvu.png")
            img.save(raw)
            run(["c44", "-quality", str(max(1, int(q / 10))), raw, out])
        else:
            raise RuntimeError("DjVu nécessite cjb2/c44 + ddjvu")
    return os.path.getsize(out)


def djvu_available():
    return bool(which("ddjvu") and (which("cjb2") or which("c44")))


def enc_image(path, fmt, ratio, td, speed="Équilibré", img=None, thumb=None):
    size0 = os.path.getsize(path)
    target = size0 * ratio
    img = img if img is not None else Image.open(path).convert("RGB")
    thumb = thumb if thumb is not None else _thumb(img)
    out = os.path.join(td, "i_" + fmt.replace("-", "").replace(" ", "") + IMG_EXT[fmt])

    lo, hi = (8, 256) if fmt == "PNG-8" else (1, 100)
    best = None            # (q, fichier, taille) : plus grand q sous la cible
    fallback = None        # plus petit q essayé, si même lui dépasse la cible
    tries = 6 if speed == "Qualité max" else 5

    # Recherche binaire : 5 essais suffisent pour approcher le meilleur réglage,
    # et on réutilise directement le fichier produit (aucun ré-encodage final).
    for i in range(tries):
        mid = (lo + hi) // 2
        cur = os.path.join(td, f"i_{fmt.replace('-', '')}_{i}{IMG_EXT[fmt]}")
        sz = _image_encode(img, fmt, mid, cur, speed, path)
        fallback = (mid, cur, sz)
        if sz <= target:
            best, lo = (mid, cur, sz), mid + 1
        else:
            hi = mid - 1
        if lo > hi:
            break
    q, src, size1 = best or fallback
    if src != out:
        shutil.copyfile(src, out)
    mae, mse, ps, ss = image_stats(path, out, thumb)
    return _cand(fmt, fmt, out, IMG_EXT[fmt], size1, size1 <= target,
                 (round(ss, 4), -size1),
                 f"q={q} MAE={f(mae)} MSE={f(mse)} PSNR={f(ps, 2)} dB SSIM={f(ss, 4)}",
                 lossless=False, ssim=ss, psnr=ps, mae=mae, mse=mse)


def enc_audio(path, codec, ratio, td, speed="Équilibré", dur=None):
    size0 = os.path.getsize(path)
    dur = dur or probe_duration(path)
    if dur <= 0:
        raise RuntimeError("Durée inconnue.")
    if codec == "FLAC":
        out = os.path.join(td, "a_FLAC.flac")
        kbps = None
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", path, "-vn", "-map", "0:a:0",
               "-c:a", "flac", "-compression_level", "5", out]
    else:
        enc, ext, _, _, extra, _ = AUDIO_CODECS[codec]
        kbps = clamp_kbps(codec, size0 * 8 * ratio / dur / 1000 * 0.95)
        out = os.path.join(td, "a_" + codec.replace("-", "") + ext)
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", path, "-vn", "-map", "0:a:0",
               "-c:a", enc, "-b:a", f"{kbps:g}k"] + extra + [out]
    run(cmd)
    size1 = os.path.getsize(out)
    mae, mse, ps = audio_stats(path, out)
    pref = AUDIO_CODECS[codec][5]
    return _cand(codec, codec, out, os.path.splitext(out)[1], size1, size1 <= size0 * ratio,
                 (round(min(ps, 100.0), 2), pref),
                 f"{f(kbps, 1) + ' kbps' if kbps else 'lossless'} MAE={f(mae, 5)} "
                 f"MSE={f(mse, 8)} PSNR={f(ps, 2)} dB",
                 lossless=(codec == "FLAC"), psnr=ps, mae=mae, mse=mse)


AUDIO_LADDER = [24, 32, 48, 64, 96, 128, 192, 256]   # kbps essayés (libopus plafonne à 256 kbps en stéréo)


def pick_video_audio(path, acodec, td, psnr_min, max_kbps):
    """Plus petit débit audio qui garde le PSNR audio >= psnr_min (+3 dB de marge).

    Tout ce qui n'est pas nécessaire à l'audio est rendu à la vidéo : c'est ce qui
    permet d'atteindre le SSIM exigé sans dépasser la taille cible.
    """
    enc, _, _, _, extra, _ = AUDIO_CODECS[acodec]
    rungs = [k for k in AUDIO_LADDER if k <= max_kbps] or [AUDIO_LADDER[0]]
    cache = {}

    def good(k):
        if k not in cache:
            out = os.path.join(td, f"a_try_{k}.opus")
            run(["ffmpeg", "-y", "-v", "error", "-i", path, "-vn", "-map", "0:a:0",
                 "-t", str(AUDIO_SAMPLE), "-c:a", enc, "-b:a", f"{clamp_kbps(acodec, k):g}k"]
                + extra + [out])
            cache[k] = audio_stats(path, out)[2] >= psnr_min + 3.0
        return cache[k]

    lo, hi = 0, len(rungs) - 1            # dichotomie sur l'échelle de débits
    if not good(rungs[hi]):
        return rungs[hi]
    while lo < hi:
        mid = (lo + hi) // 2
        if good(rungs[mid]):
            hi = mid
        else:
            lo = mid + 1
    return rungs[lo]


def pick_preset(dur):
    """Plus lent = meilleur SSIM à débit égal ; on ralentit seulement si la durée le permet."""
    return "slow" if dur <= 600 else "medium"


def enc_video(path, vcodec, acodec, ratio, td, dur, audio, psnr_min, ssim_goal, log=None):
    """H.265 en 2 passes qui utilise tout le budget de taille, puis SSIM mesuré sur la vidéo entière."""
    path = os.path.abspath(path)
    size0 = os.path.getsize(path)
    target = size0 * ratio - 4096                 # marge : en-tête .bin + conteneur
    total_bps = target * 8 / max(dur, 0.1)
    aargs, abps = [], 0
    if audio:
        akbps = pick_video_audio(path, acodec, td, psnr_min, total_bps * 0.30 / 1000)
        enc, _, _, _, extra, _ = AUDIO_CODECS[acodec]
        abps = akbps * 1000
        aargs = ["-map", "0:a:0", "-c:a", enc, "-b:a", f"{clamp_kbps(acodec, akbps):g}k"] + extra
        if log:
            log(f"  audio {acodec} {akbps} kbps (PSNR >= {psnr_min:.0f} dB), le reste va à l'image")
    vbps = max(50_000.0, (total_bps - abps) * 0.985)
    preset = pick_preset(dur)
    va = video_args(vcodec, preset=preset)

    run(["ffmpeg", "-y", "-v", "error", "-i", path, "-map", "0:v:0", "-an"] + va
        + ["-b:v", str(int(vbps)), "-x265-params", "pass=1:stats=x265_2pass.log",
           "-f", "null", "-"], cwd=td)

    best, last = None, None
    for i in range(4):
        out = os.path.join(td, f"v_{vcodec.replace('.', '')}_{acodec.replace('-', '')}_{i}.mkv")
        run(["ffmpeg", "-y", "-v", "error", "-i", path, "-map", "0:v:0"] + va
            + ["-b:v", str(int(vbps)), "-x265-params", "pass=2:stats=x265_2pass.log"]
            + aargs + [out], cwd=td)
        sz = os.path.getsize(out)
        last = (out, sz, vbps)
        if sz <= target and (best is None or sz > best[1]):
            best = last
        if sz <= target and sz >= 0.975 * target:
            break
        # correction additive : le reste (audio, conteneur) est constant
        vbps = max(50_000.0, vbps + (target * 0.99 - sz) * 8 / max(dur, 0.1))
    out, sz, vbps = best or last

    mse, ps, ss = video_full_stats(path, out)
    aps = None
    if audio:
        _, _, aps = audio_stats(path, out)
    info = f"V PSNR={f(ps, 2)} dB SSIM={f(ss, 4)} (vidéo entière) | {int(vbps / 1000)} kbps | preset {preset}"
    if aps is not None:
        info += f" | A PSNR={f(aps, 2)} dB"
    rank = (round(ss, 4), VIDEO_CODECS[vcodec]["pref"], aps or 0.0)
    return _cand(f"{vcodec}+{acodec}" + ("" if audio else " (silencieux)"),
                 f"{vcodec}+{acodec}", out, ".mkv", sz, sz <= target, rank, info,
                 lossless=False, ssim=ss, psnr=ps, mae=None, mse=mse,
                 apsnr=aps, video_bps=int(vbps))


# ------------------------------------------------------------------ conteneur
def pack_bin(out, header, payload_file):
    h = json.dumps(header, ensure_ascii=False).encode("utf-8")
    with open(out, "wb") as fo:
        fo.write(MAGIC)
        fo.write(struct.pack(">I", len(h)))
        fo.write(h)
        with open(payload_file, "rb") as p:
            shutil.copyfileobj(p, fo)


def unpack_bin(path, log):
    with open(path, "rb") as fi:
        if fi.read(4) != MAGIC:
            raise RuntimeError("Ce fichier n'est pas un .bin de ce programme.")
        n = struct.unpack(">I", fi.read(4))[0]
        h = json.loads(fi.read(n).decode("utf-8"))
        payload = fi.read()
    folder = os.path.dirname(os.path.abspath(path))
    stem, oext = os.path.splitext(h["orig_name"])
    if h["kind"] == "texte":
        dec = text_codecs("Équilibré")[h["codec"]][1](payload)
        out = os.path.join(folder, stem + "_restaure" + oext)
        with open(out, "wb") as fo:
            fo.write(dec)
        log(f"Restauré sans perte ({h['codec']}) : {out}")
    else:
        out = os.path.join(folder, stem + "_restaure" + h["payload_ext"])
        with open(out, "wb") as fo:
            fo.write(payload)
        log(f"Extrait ({h['codec']}, format avec perte, lisible directement) : {out}")


# ------------------------------------------------------------------ sélection
def detect_kind(path):
    e = os.path.splitext(path)[1].lower()
    if e in VIDEO_EXT:
        return "vidéo"
    if e in AUDIO_EXT:
        return "audio"
    if e in IMAGE_EXT:
        return "image"
    return "texte"


def _parallel(fn, items, workers):
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as ex:
        return list(ex.map(fn, items))


def _pick(cands, kind, o):
    ok = [c for c in cands if c["ok"]]
    pool = ok or cands
    if kind in ("image", "vidéo"):
        thr = max(o["ssim_min"], VIDEO_SSIM_MIN) if kind == "vidéo" else o["ssim_min"]
        good = [c for c in pool if c["ssim"] >= thr]
        if good:
            pool = good
    return max(pool, key=lambda c: c["rank"])


def process_file(path, o, log, out_path=None):
    t0 = time.time()
    # Un seul algo optimal par type : aucun choix utilisateur, détection auto.
    kind = detect_kind(path)
    ratio = o["ratio"] / 100.0
    size0 = os.path.getsize(path)
    adaptive = True
    speed = "Équilibré"
    s = SPEED[speed]
    log(f"=== {os.path.basename(path)} [{kind}] {size0 / 1024:.1f} Ko (auto) ===")

    with tempfile.TemporaryDirectory() as td:
        if kind == "texte":
            avail = [c for c in TEXT_ORDER if c in text_codecs(speed)]
            names = avail
            cands = [c for c in _parallel(lambda n: _try(log, enc_text, path, n, ratio, td, speed),
                                          names, s["workers"]) if c]
            if s["refine"] and cands:
                # Un seul raffinement, sur le meilleur candidat seulement.
                best_name = min(cands, key=lambda c: c["rank"])["codec"]
                refined = _try(log, enc_text, path, best_name, ratio, td, speed, True)
                if refined and refined["rank"] < next(c["rank"] for c in cands if c["codec"] == best_name):
                    cands = [c for c in cands if c["codec"] != best_name] + [refined]

        elif kind == "image":
            img = Image.open(path).convert("RGB")
            thumb = _thumb(img)
            formats = list(IMAGE_FORMATS)
            if djvu_available():
                formats.append("DjVu")
            # AVIF est le meilleur : on ne teste JXL/PNG-8 que s'il échoue.
            avif = (_try(log, enc_image, path, "AVIF", ratio, td, speed, img, thumb)
                    if "AVIF" in formats else None)
            if avif and avif["ok"] and avif["ssim"] >= o["ssim_min"]:
                cands = [avif]
            else:
                others = [x for x in formats if x != "AVIF"]
                cands = ([avif] if avif else []) + [c for c in _parallel(
                    lambda n: _try(log, enc_image, path, n, ratio, td, speed, img, thumb),
                    others, s["workers"]) if c]

        elif kind == "audio":
            dur = probe_duration(path)
            names = list(AUDIO_CODECS)
            budget = size0 * 8 * ratio / max(dur, 0.1) / 1000

            def audio_one(n):
                lo = AUDIO_CODECS[n][2]
                if n != "FLAC" and lo > budget:
                    return None
                return _try(log, enc_audio, path, n, ratio, td, speed, dur)

            cands = [c for c in _parallel(audio_one, names, s["workers"]) if c]

        else:  # vidéo
            dur, audio = media_info(path)
            goal = max(o["ssim_min"], VIDEO_SSIM_MIN)
            # H.265 + Opus : 2 passes, tout le budget de taille va à l'image.
            chosen = _try(log, enc_video, path, "H.265", "Opus", ratio, td, dur, audio,
                          o["psnr_min"], goal, log)
            if not chosen:
                raise RuntimeError("L'encodage H.265 a échoué.")
            cands = [chosen]

        if not cands:
            raise RuntimeError("Aucun codec n'a fonctionné (vérifiez ffmpeg et les modules).")
        for c in sorted(cands, key=lambda c: c["rank"], reverse=True):
            log(f"  {c['label']:18s} {c['size'] / size0 * 100:6.1f} % "
                f"{'OK  ' if c['ok'] else 'gros'} | {c['info']}")
        best = _pick(cands, kind, o)

        out = out_path or path + ".bin"
        parent = os.path.dirname(os.path.abspath(out))
        os.makedirs(parent, exist_ok=True)
        header = dict(v=VERSION, orig_name=os.path.basename(path), kind=kind,
                      codec=best["codec"], payload_ext=best["ext"], orig_size=size0,
                      lossless=bool(best.get("lossless")), quality=round(best["rank"][0], 4)
                      if isinstance(best["rank"], tuple) else -best["rank"],
                      target_pct=o["ratio"], tried=len(cands))
        pack_bin(out, header, best["file"])

    total = os.path.getsize(out)
    pct = total / size0 * 100
    elapsed = time.time() - t0
    log(f"-> MEILLEUR : {best['label']} | {out}")
    log(f"   .bin = {pct:.1f} % de l'original (cible {o['ratio']:.0f} % : "
        f"{'OK' if total <= ratio * size0 else 'NON ATTEINT'})")
    log(f"   MAE={fm(best.get('mae'))}  MSE={fm(best.get('mse'))}")
    if kind == "image":
        log(f"   SSIM >= {o['ssim_min']} : {'OK' if best['ssim'] >= o['ssim_min'] else 'NON'} "
            f"| PSNR {f(best['psnr'], 2)} dB")
    elif kind == "audio":
        log(f"   PSNR {f(best.get('psnr', 0), 2)} dB "
            f"(référence min {o['psnr_min']:.0f} dB : "
            f"{'OK' if best.get('psnr', 0) >= o['psnr_min'] else 'codec perceptuel'})")
    elif kind == "vidéo":
        vgoal = max(o["ssim_min"], VIDEO_SSIM_MIN)
        log(f"   SSIM vidéo >= {vgoal} : "
            f"{'OK' if best['ssim'] >= vgoal else 'NON ATTEINT à cette taille cible'} "
            f"| PSNR {f(best['psnr'], 2)} dB")
        if best.get("apsnr") is not None:
            log(f"   PSNR audio {f(best['apsnr'], 2)} dB")
    log(f"   terminé en {elapsed:.1f} s")
    return dict(path=path, kind=kind, codec=best["label"], size0=size0,
                size=total, pct=pct, target_ok=total <= ratio * size0,
                ssim=best.get("ssim"), psnr=best.get("psnr"),
                mae=best.get("mae"), mse=best.get("mse"), elapsed=elapsed,
                out=out)


def _try(log, fn, *args):
    label = str(args[1]) if len(args) > 1 else str(args[0])
    try:
        return fn(*args)
    except Exception as e:
        log(f"  {label:18s} échec : {str(e).splitlines()[0][:150]}")
        return None


def process_folder(folder, o, log):
    outdir = os.path.join(folder, "compresse_bin")
    t0 = t1 = 0
    files = []
    for root, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if d != "compresse_bin"]
        files += [os.path.join(root, n) for n in names if not n.lower().endswith(".bin")]
    log(f"=== Dossier : {len(files)} fichier(s) ===")
    for p in files:
        try:
            r = process_file(p, o, log, os.path.join(outdir, os.path.relpath(p, folder) + ".bin"))
            t0 += r["size0"]
            t1 += r["size"]
        except Exception as e:
            log(f"ERREUR {os.path.basename(p)} : {e}")
    if t0:
        log(f"##### TOTAL dossier : {t1 / t0 * 100:.1f} % de l'original "
            f"({t0 / 1e6:.2f} Mo -> {t1 / 1e6:.2f} Mo) #####")
    return dict(path=folder, kind="dossier", size0=t0, size=t1,
                pct=(t1 / t0 * 100) if t0 else 0, out=outdir)


# ------------------------------------------------------------------ interface
# Thème clair : fond doux, cartes blanches, textes sombres.
BG = "#f3f6fb"
CARD = "#ffffff"
CARD2 = "#e9f0fa"
FG = "#1e293b"
MUTED = "#5d6b80"
ACCENT = "#0284c7"
ACCENT2 = "#15803d"
STATUS_BG = "#e6edf6"
LOG_BG = "#ffffff"

DEFAULT_TEXT = next((c for c in TEXT_ORDER if c in text_codecs("Équilibré")), "xz")
DEFAULTS = dict(mode="Auto", adaptive=True, tcodec=DEFAULT_TEXT, icodec="AVIF",
                acodec="Opus", vcodec="H.265", ratio=30.0, psnr_min=35.0,
                ssim_min=0.95, speed="Équilibré")


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Compresseur adaptatif · .bin")
        self.geometry("1180x820")
        self.minsize(900, 600)
        self.configure(bg=BG)
        self.q = queue.Queue()

        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure(".", background=BG, foreground=FG, font=("Segoe UI", 10))
        st.configure("TFrame", background=BG)
        st.configure("Card.TFrame", background=CARD, relief="flat")
        st.configure("TLabelframe", background=CARD, foreground=FG, bordercolor="#cbd5e1")
        st.configure("TLabelframe.Label", background=CARD, foreground="#0369a1",
                     font=("Segoe UI", 10, "bold"))
        st.configure("TLabel", background=CARD, foreground=FG)
        st.configure("Muted.TLabel", background=CARD, foreground=MUTED)
        st.configure("Title.TLabel", background=BG, foreground="#0f172a",
                     font=("Segoe UI", 20, "bold"))
        st.configure("Sub.TLabel", background=BG, foreground=MUTED, font=("Segoe UI", 10))
        st.configure("TButton", background=CARD2, foreground=FG, bordercolor="#c7d3e3", padding=6)
        st.map("TButton", background=[("active", "#d9e6f7"), ("disabled", "#eef2f7")])
        st.configure("Accent.TButton", background=ACCENT, foreground="#ffffff",
                     font=("Segoe UI", 11, "bold"), padding=9)
        st.map("Accent.TButton", background=[("active", "#0ea5e9"), ("disabled", "#cbd5e1")])
        st.configure("TCheckbutton", background=CARD, foreground=FG)
        st.configure("TRadiobutton", background=CARD, foreground=FG,
                     indicatorcolor="#ffffff", bordercolor="#94a3b8")
        st.map("TRadiobutton", background=[("active", CARD2)])
        st.configure("TEntry", fieldbackground="#ffffff", foreground=FG,
                     insertcolor=FG, bordercolor="#cbd5e1")
        st.configure("TCombobox", fieldbackground="#ffffff", foreground=FG,
                     background=CARD2, arrowcolor=FG, bordercolor="#cbd5e1")
        st.configure("TProgressbar", background=ACCENT, troughcolor="#e2e8f0",
                     bordercolor="#cbd5e1", thickness=8)
        st.configure("Vertical.TScrollbar", background=CARD2, troughcolor=BG,
                     arrowcolor=FG, bordercolor=CARD2)

        # ---- en-tête
        head = tk.Frame(self, bg=BG)
        head.pack(fill="x", padx=22, pady=(16, 10))
        ttk.Label(head, text="Compresseur adaptatif", style="Title.TLabel").pack(anchor="w")
        ttk.Label(head, text="Le meilleur codec pour chaque fichier · cible 30 % · conteneur .bin réversible",
                  style="Sub.TLabel").pack(anchor="w", pady=(2, 0))

        # ---- barre d'actions toujours visible, juste sous l'en-tête
        actions = ttk.Frame(self, padding=(18, 0, 18, 6))
        actions.pack(fill="x")
        self.b1 = ttk.Button(actions, text="▶  Compresser en .bin", style="Accent.TButton",
                             command=self.start)
        self.b1.pack(side="left", padx=(0, 8))
        self.b2 = ttk.Button(actions, text="↺  Décompresser", command=self.start_unpack)
        self.b2.pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="↺  Valeurs par défaut",
                   command=self.reset_defaults).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="Effacer", command=self.clear).pack(side="left")
        ttk.Label(actions, text="Ctrl+Entrée", style="Muted.TLabel").pack(side="right")

        body = tk.Frame(self, bg=BG)
        body.pack(fill="both", expand=True, padx=18, pady=(0, 8))
        # Colonne gauche défilante : aucun bouton ne peut être masqué.
        left_box = ttk.Frame(body, width=352)
        left_box.pack(side="left", fill="y", padx=(0, 12))
        left_canvas = tk.Canvas(left_box, bg=BG, highlightthickness=0, width=334)
        left_sb = ttk.Scrollbar(left_box, orient="vertical", command=left_canvas.yview)
        left_canvas.configure(yscrollcommand=left_sb.set)
        left_canvas.pack(side="left", fill="y", expand=True)
        left_sb.pack(side="right", fill="y")
        left = tk.Frame(left_canvas, bg=BG, width=316)
        left_win = left_canvas.create_window((0, 0), window=left, anchor="nw")

        def _fit_left(_event=None):
            left_canvas.itemconfig(left_win, width=left_canvas.winfo_width())
            left_canvas.configure(scrollregion=left_canvas.bbox("all"))

        def _wheel(event):
            left_canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

        left.bind("<Configure>", _fit_left)
        left_canvas.bind("<Configure>", _fit_left)
        left.bind("<MouseWheel>", _wheel)
        left_canvas.bind("<MouseWheel>", _wheel)

        right = tk.Frame(body, bg=BG)
        right.pack(side="right", fill="both", expand=True)

        # ---- source
        src = ttk.LabelFrame(left, text="  Source  ", padding=12, style="TLabelframe")
        src.pack(fill="x", pady=(0, 10))
        self.path = tk.StringVar()
        ttk.Entry(src, textvariable=self.path, width=26).grid(row=0, column=0, columnspan=2,
                                                               sticky="ew", pady=(0, 8))
        ttk.Button(src, text="📁 Fichier", command=self.pick_file).grid(row=1, column=0, sticky="ew", padx=(0, 4))
        ttk.Button(src, text="📂 Dossier", command=self.pick_dir).grid(row=1, column=1, sticky="ew", padx=(4, 0))
        src.columnconfigure(0, weight=1)
        src.columnconfigure(1, weight=1)

        # ---- réglages : un seul meilleur algo par type, aucun choix à faire
        o = ttk.LabelFrame(left, text="  Réglages  ", padding=12)
        o.pack(fill="x", pady=(0, 10))
        self.speed = tk.StringVar(value="Équilibré")
        self.mode = tk.StringVar(value="Auto")
        self.adaptive = tk.BooleanVar(value=True)
        self.tcodec = tk.StringVar(value=DEFAULTS["tcodec"])
        self.icodec = tk.StringVar(value="AVIF")
        self.acodec = tk.StringVar(value="Opus")
        self.vcodec = tk.StringVar(value="H.265")
        self.ratio = tk.DoubleVar(value=DEFAULTS["ratio"])
        self.psnr_min = tk.DoubleVar(value=DEFAULTS["psnr_min"])
        self.ssim_min = tk.DoubleVar(value=DEFAULTS["ssim_min"])

        def spin(r, label, var, a, b, step):
            ttk.Label(o, text=label).grid(row=r, column=0, sticky="w", pady=3)
            ttk.Spinbox(o, textvariable=var, from_=a, to=b, increment=step,
                        width=8).grid(row=r, column=1, sticky="e", pady=3)

        spin(0, "Cible (% orig.)", self.ratio, 5, 95, 1)
        spin(1, "PSNR audio min", self.psnr_min, 10, 80, 1)
        spin(2, "SSIM min", self.ssim_min, 0.5, 1.0, 0.01)
        ttk.Label(o, text="Algos optimaux (automatique) :\n"
                          "• texte : meilleur lossless\n"
                          "• image : AVIF\n"
                          "• audio : Opus\n"
                          "• vidéo : H.265 2 passes, SSIM ≥ 0,96",
                  style="Muted.TLabel", wraplength=290, justify="left").grid(
                      row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))
        o.columnconfigure(1, weight=1)

        # ---- journal + résumé
        logframe = ttk.LabelFrame(right, text="  Journal  ", padding=8)
        logframe.pack(fill="both", expand=True)
        self.txt = tk.Text(logframe, wrap="word", font=("Consolas", 10), bg=LOG_BG,
                           fg=FG, insertbackground=FG, relief="flat", padx=8, pady=6)
        sb = ttk.Scrollbar(logframe, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=sb.set)
        self.txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        for tag, color in (("head", "#0369a1"), ("ok", ACCENT2), ("warn", "#b45309"),
                           ("err", "#b91c1c"), ("info", FG), ("muted", MUTED)):
            self.txt.tag_configure(tag, foreground=color)

        summary = ttk.LabelFrame(right, text="  Dernier résultat  ", padding=10)
        summary.pack(fill="x", pady=(10, 0))
        self.summary = tk.Label(summary, text="En attente d'un traitement…", bg=CARD, fg=MUTED,
                                justify="left", font=("Consolas", 10), anchor="w")
        self.summary.pack(fill="x")

        # ---- status bar
        status = tk.Frame(self, bg=STATUS_BG, height=30)
        status.pack(fill="x", side="bottom")
        self.status = tk.Label(status, text="Prêt", bg=STATUS_BG, fg=MUTED, anchor="w",
                               padx=12, font=("Segoe UI", 9))
        self.status.pack(side="left", fill="x", expand=True)
        self.bar = ttk.Progressbar(status, mode="indeterminate", length=180)
        self.bar.pack(side="right", padx=10, pady=4)

        self.bind("<Control-o>", lambda e: self.pick_file())
        self.bind("<Control-d>", lambda e: self.pick_dir())
        self.bind("<Control-l>", lambda e: self.clear())
        self.bind("<Control-Return>", lambda e: self.start())
        self.reset_defaults()
        self.after(80, self.poll)

    # ---------- GUI helpers
    def reset_defaults(self):
        """Remet toutes les options aux valeurs conseillées (source conservée)."""
        self.speed.set(DEFAULTS["speed"])
        self.mode.set(DEFAULTS["mode"])
        self.adaptive.set(DEFAULTS["adaptive"])
        self.tcodec.set(DEFAULTS["tcodec"])
        self.icodec.set(DEFAULTS["icodec"])
        self.acodec.set(DEFAULTS["acodec"])
        self.vcodec.set(DEFAULTS["vcodec"])
        self.ratio.set(DEFAULTS["ratio"])
        self.psnr_min.set(DEFAULTS["psnr_min"])
        self.ssim_min.set(DEFAULTS["ssim_min"])

    def on_speed(self):
        if self.speed.get() == "Rapide":
            self.ratio.set(30)
        elif self.speed.get() == "Qualité max":
            self.ssim_min.set(0.97)

    def pick_file(self):
        p = filedialog.askopenfilename()
        if p:
            self.path.set(p)

    def pick_dir(self):
        p = filedialog.askdirectory()
        if p:
            self.path.set(p)

    def clear(self):
        self.txt.delete("1.0", "end")
        self.summary.config(text="En attente d'un traitement…", fg=MUTED)

    def opts(self):
        return dict(mode=self.mode.get(), adaptive=self.adaptive.get(),
                    tcodec=self.tcodec.get(), icodec=self.icodec.get(),
                    acodec=self.acodec.get(), vcodec=self.vcodec.get(),
                    ratio=self.ratio.get(), psnr_min=self.psnr_min.get(),
                    ssim_min=self.ssim_min.get(), speed=self.speed.get())

    @staticmethod
    def guess_tag(m):
        if m.startswith("ERREUR") or "échec" in m or "NON ATTEINT" in m:
            return "err"
        if m.startswith("===") or m.startswith("#####"):
            return "head"
        if m.startswith("->") or " OK" in m or m.startswith("Restauré") or m.startswith("Extrait"):
            return "ok"
        if "Attention" in m or "gros" in m or "NON" in m or "perceptuel" in m:
            return "warn"
        return "info"

    def log(self, m, tag=None):
        self.q.put(("LOG", tag or self.guess_tag(str(m)), str(m)))

    def poll(self):
        try:
            while True:
                item = self.q.get_nowait()
                kind = item[0]
                if kind == "DONE":
                    self.bar.stop()
                    self.b1.config(state="normal")
                    self.b2.config(state="normal")
                    self.status.config(text="Prêt")
                elif kind == "RESULT":
                    r = item[1]
                    txt = (f"{r.get('kind', '?')} · {r.get('codec', '?')}\n"
                           f"  taille   : {r.get('size', 0) / 1024:.0f} Ko "
                           f"({r.get('pct', 0):.1f} % de l'original)  "
                           f"{'OK' if r.get('target_ok') else 'CIBLE NON ATTEINTE'}\n"
                           f"  qualité  : SSIM {f(r['ssim'], 4) if r.get('ssim') is not None else '—'}"
                           f"  |  PSNR {f(r['psnr'], 2) + ' dB' if r.get('psnr') is not None else '—'}\n"
                           f"  erreur   : MAE {fm(r.get('mae'))}  |  MSE {fm(r.get('mse'))}\n"
                           f"  temps    : {r.get('elapsed', 0):.1f} s")
                    self.summary.config(text=txt, fg=ACCENT2 if r.get("target_ok") else "#b45309")
                else:
                    self.txt.insert("end", item[2] + "\n", item[1])
                    self.txt.see("end")
        except queue.Empty:
            pass
        self.after(80, self.poll)

    def busy(self, target, *args):
        self.b1.config(state="disabled")
        self.b2.config(state="disabled")
        self.bar.start(10)
        self.status.config(text="Traitement en cours…")

        def w():
            try:
                r = target(*args)
                if isinstance(r, dict):
                    self.q.put(("RESULT", r))
            except Exception as e:
                self.log(f"ERREUR : {e}", "err")
            finally:
                self.q.put(("DONE",))

        threading.Thread(target=w, daemon=True).start()

    def start(self):
        p = self.path.get().strip()
        if not p or not os.path.exists(p):
            messagebox.showwarning("Chemin", "Choisissez un fichier ou un dossier valide.")
            return
        if not (which("ffmpeg") and which("ffprobe")):
            self.log("Attention : ffmpeg/ffprobe introuvables, audio et vidéo échoueront.", "warn")
        o = self.opts()
        self.clear()
        if os.path.isdir(p):
            self.busy(process_folder, p, o, self.log)
        else:
            self.busy(process_file, p, o, self.log)

    def start_unpack(self):
        p = filedialog.askopenfilename(filetypes=[("Fichiers .bin", "*.bin")])
        if p:
            self.busy(unpack_bin, p, self.log)


if __name__ == "__main__":
    App().mainloop()
