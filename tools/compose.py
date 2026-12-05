#!/usr/bin/env python3
"""剪辑合成工具：切片、声音延续、中文字幕、字卡、静帧推镜、拼接。

需要项目自带的 .venv（Pillow + faster-whisper）：  ./.venv/bin/python tools/compose.py ...
本机 ffmpeg 没有 drawtext / subtitles 滤镜，所以字幕和字卡用 Pillow 画成透明 PNG，再用 overlay 叠上去。
所有片段统一成：480x854、24fps、AAC 48kHz 立体声，方便直接拼接。
"""
import subprocess
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H, FPS = 480, 854, 24
FONT = "/System/Library/Fonts/STHeiti Medium.ttc"
NORM_V = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS},format=yuv420p"


def run(cmd):
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg 失败：{' '.join(map(str, cmd))[:300]}\n{res.stderr[-800:]}")
    return res


def duration(path):
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)]).stdout
    return float(out.strip())


def has_audio(path):
    out = run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", str(path)]).stdout
    return bool(out.strip())


@lru_cache(maxsize=1)
def _whisper():
    from faster_whisper import WhisperModel
    return WhisperModel("small", device="cpu", compute_type="int8")


def words(path, language=None):
    """返回 [(词, 开始秒, 结束秒)]，用来找台词的切点。"""
    import numpy as np
    pcm = run_bytes(["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", "16000", "-f", "s16le", "-"])
    audio = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0
    segs, _ = _whisper().transcribe(audio, language=language, word_timestamps=True, beam_size=5)
    return [(w.word.strip(), round(w.start, 2), round(w.end, 2)) for s in segs for w in (s.words or [])]


def run_bytes(cmd):
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.decode()[-500:])
    return res.stdout


def clip(src, out, start, end, audio_src=None, audio_start=None, mute=False):
    """从 src 截取 [start, end) 的画面。声音默认用 src 自己的；
    audio_src 给了就换成别的素材的声音（声音延续），audio_start 是那条声音的起点；mute=True 则静音。"""
    dur = round(end - start, 3)
    if not audio_src and not mute and not has_audio(src):
        mute = True  # 素材本身没有音轨（生成时关了声音），补一段静音
    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", str(start), "-t", str(dur), "-i", str(src)]
    if mute:
        cmd += ["-f", "lavfi", "-t", str(dur), "-i", "anullsrc=r=48000:cl=stereo"]
    elif audio_src:
        cmd += ["-ss", str(audio_start or 0), "-t", str(dur), "-i", str(audio_src)]
    amap = "1:a" if (mute or audio_src) else "0:a"
    cmd += ["-map", "0:v", "-map", amap, "-vf", NORM_V, "-af", "aresample=48000,aformat=channel_layouts=stereo",
            "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-c:a", "aac", "-b:a", "192k", "-shortest", str(out)]
    run(cmd)
    return out


def _font(size):
    return ImageFont.truetype(FONT, size)


def _wrap(draw, text, font, max_w):
    lines, cur = [], ""
    for ch in text:
        if draw.textlength(cur + ch, font=font) > max_w and cur:
            lines.append(cur)
            cur = ch
        else:
            cur += ch
    return lines + ([cur] if cur else [])


def subtitle_png(text, out, size=26):
    """底部居中的中文字幕：白字黑描边，透明背景。"""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    f = _font(size)
    lines = _wrap(d, text, f, W - 60)
    y = H - 140 - (len(lines) - 1) * (size + 10)
    for line in lines:
        x = (W - d.textlength(line, font=f)) / 2
        d.text((x, y), line, font=f, fill="white", stroke_width=3, stroke_fill="black")
        y += size + 10
    img.save(out)
    return out


def card(lines, out_png, size=30, sub=None):
    """黑底字卡（样片组名、下集预告）。"""
    img = Image.new("RGB", (W, H), "black")
    d = ImageDraw.Draw(img)
    f = _font(size)
    total = len(lines) * (size + 16)
    y = (H - total) / 2
    for line in lines:
        d.text(((W - d.textlength(line, font=f)) / 2, y), line, font=f, fill="white")
        y += size + 16
    if sub:
        fs = _font(18)
        d.text(((W - d.textlength(sub, font=fs)) / 2, H - 80), sub, font=fs, fill=(170, 170, 170))
    img.save(out_png)
    return out_png


def still(png, out, seconds, zoom_to=1.0, silent=True, audio_src=None):
    """静图做成视频；zoom_to>1 时从 1.0 缓慢推近到 zoom_to（静帧推镜）。"""
    frames = int(seconds * FPS)
    vf = f"scale={W*4}:{H*4}:force_original_aspect_ratio=increase,crop={W*4}:{H*4}," \
         f"zoompan=z='1+({zoom_to}-1)*on/{frames}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={W}x{H}:fps={FPS},format=yuv420p"
    cmd = ["ffmpeg", "-y", "-v", "error", "-loop", "1", "-i", str(png)]
    cmd += (["-i", str(audio_src)] if audio_src else ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"])
    cmd += ["-t", str(seconds), "-vf", vf, "-af", "aresample=48000,aformat=channel_layouts=stereo",
            "-c:v", "libx264", "-crf", "18", "-c:a", "aac", "-b:a", "192k", "-shortest", str(out)]
    run(cmd)
    return out


def burn_subs(src, out, subs, workdir):
    """subs = [(中文, 开始秒, 结束秒)]，时间相对于 src。"""
    if not subs:
        run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-c", "copy", str(out)])
        return out
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src)]
    chain, last = [], "0:v"
    for i, (text, a, b) in enumerate(subs):
        png = subtitle_png(text, workdir / f"sub_{Path(out).stem}_{i}.png")
        cmd += ["-i", str(png)]
        tag = f"v{i}"
        chain.append(f"[{last}][{i+1}:v]overlay=0:0:enable='between(t,{a},{b})'[{tag}]")
        last = tag
    cmd += ["-filter_complex", ";".join(chain), "-map", f"[{last}]", "-map", "0:a",
            "-c:v", "libx264", "-crf", "18", "-c:a", "copy", str(out)]
    run(cmd)
    return out


def concat(parts, out, workdir):
    lst = Path(workdir) / f"{Path(out).stem}_list.txt"
    lst.write_text("".join(f"file '{Path(p).resolve()}'\n" for p in parts), encoding="utf-8")
    run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
         "-c:v", "libx264", "-crf", "18", "-c:a", "aac", "-b:a", "192k", str(out)])
    return out
