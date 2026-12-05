#!/usr/bin/env python3
"""按剪辑单把一集合成出来。**必须用项目自带的 .venv/bin/python 运行**（里面有 Pillow）。

用法（render.py 就是这么调的）：
    .venv/bin/python studio/render_episode.py <项目目录> <集数> <输出 mp4> <临时目录>

做的事：
- 每段 video 用 compose.clip()；字卡用 compose.card() + compose.still()（静音）；静帧用 compose.still() 推镜；
- 按转场拼接：cut 直接 concat；dissolve / black / white 用 xfade；
- 声音和画面分开拼（剪辑单里用了 audio_tail / audio_in 时）：每段自己的声音按「声音区间」放到成片时间轴，
  画面先切、话可以说完（L-cut），下一段的声音可以提前进来（J-cut），被盖住的下一段开头先让开；
  没用这些字段的旧剪辑单仍走老办法（concat / acrossfade / audio_lead 近似），结果和以前一样；
- 音乐、音效用 adelay / volume / afade 放到时间点，和原声 amix(normalize=0)，最后 loudnorm 到 -16 LUFS；
  配乐比剪辑单安排的短时：loop 就循环拼接（接缝 0.5 秒交叉淡化），否则按文件能覆盖的长度收尾、淡出提前完成；
- 字幕按 kind 画成透明 PNG，用 overlay 的 enable='between(t,a,b)' 叠上去（ai 标识整片常驻）；
- 同时写一份 <输出同名>.json（当时用的剪辑单副本）。

本机 ffmpeg 没有 drawtext / subtitles，所以文字都用 Pillow 画成 PNG。
"""
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw  # noqa: E402

import edits  # noqa: E402
from tools import compose  # noqa: E402

W, H, FPS = compose.W, compose.H, compose.FPS
XFADE = {"dissolve": "fade", "black": "fadeblack", "white": "fadewhite"}
GOLD = (231, 196, 106)
MAX_LEAD = 2.0            # 旧剪辑单里 audio_lead 最多提前 2 秒（简化做法的上限，新剪辑单按校验过的值）
DUCK_DB = -18.0           # L-cut 盖住下一段时，下一段开头先压到 -18 dB
NARRATION_DUCK_DB = -8.0  # 旁白出现时音乐再压低 8 dB
LOOP_CROSSFADE = 0.5      # 循环配乐接缝的交叉淡化
MAX_LOOP_COPIES = 200     # 循环拼接最多复制多少份（防止一个极短的碎文件拖垮合成）


# ---------- 剪辑单 → 一条条要渲染的素材 ----------

CARD_SIZE = 30  # compose.card 的默认字号


def wrap_card_lines(lines):
    """字卡每行太长会超出 480 宽的画面：按画面宽度（左右各留 40 像素）自动折行。"""
    probe = compose.ImageDraw.Draw(compose.Image.new("RGB", (compose.W, 10)))
    font = compose._font(CARD_SIZE)
    wrapped = []
    for line in lines:
        parts = compose._wrap(probe, str(line), font, compose.W - 80) or [""]
        # 标点不单独占一行：挂回上一行末尾（左右各留了 40 像素，放得下一个标点）
        merged = []
        for part in parts:
            if merged and part.strip() and all(ch in "，。、；：！？…）》」』” " for ch in part):
                merged[-1] += part
            else:
                merged.append(part)
        wrapped += merged
    return wrapped

def render_parts(project_dir, edit, work):
    """把每条素材渲染成统一格式的小片段（排布用 edits.timeline_layout，和字幕对齐同一套）。"""

    parts = []
    for i, entry in enumerate(edits.timeline_layout(edit)):
        kind, item = entry["kind"], entry["item"]
        out = work / f"part{i:03d}.mp4"
        if kind == "video":
            compose.clip(Path(project_dir) / item["file"], out, float(item["in"]), float(item["out"]))
        elif kind == "card":
            png = compose.card(wrap_card_lines(item.get("lines") or []), work / f"card{i}.png", sub=item.get("sub"))
            compose.still(png, out, float(item["seconds"]), silent=True)
        else:
            compose.still(Path(project_dir) / item["image"], out, float(item["seconds"]),
                          zoom_to=float(item.get("zoom_to") or 1.0))
        start = float(item.get("in", 0)) if kind == "video" else 0.0
        end = float(item.get("out", 0)) if kind == "video" else 0.0
        raw_audio_in = item.get("audio_in")
        parts.append({
            "kind": kind,
            "file": str(Path(project_dir) / item["file"]) if kind == "video" else None,
            "in": start, "out": end,
            "audio_in": float(raw_audio_in) if (kind == "video" and raw_audio_in is not None) else start,
            "tail": float(item.get("audio_tail") or 0) if kind == "video" else 0.0,
            "path": out, "transition": entry["transition"], "length": entry["length"],
            "start": entry["start"], "overlap": entry["overlap"],
            "lead": float(item.get("audio_lead") or 0) if kind == "video" else 0.0,
            "gain": float(item.get("gain_db") or 0) if kind == "video" else 0.0,
        })
    return parts


def uses_audio_engine(parts):
    """这一段剪辑单有没有用「声音跨镜」的新字段（audio_tail / audio_in）。

    没有就仍然走旧办法，保证老剪辑单的合成结果和以前一样。
    """
    return any(p["kind"] == "video" and (p["tail"] > 0.0005 or abs(p["audio_in"] - p["in"]) > 0.0005)
               for p in parts)


# ---------- 第一步：按转场拼视频和原声 ----------
def build_base(parts, out_path):
    """有 audio_tail / audio_in（声音跨镜）时，声音和画面分开拼；否则走原来的老办法。"""
    if uses_audio_engine(parts):
        return build_base_split(parts, out_path)
    return build_base_simple(parts, out_path)


def build_base_simple(parts, out_path):
    """一条 filter_complex 走完：cut 用 concat，其余用 xfade；音频默认用 acrossfade。

    有 audio_lead（J-cut）时换成“每段原声各自 adelay 到成片时间轴再 amix”的近似做法，
    见 apply_audio_lead 的说明。这是没有新字段时的老办法，保证向后兼容。
    """
    fc = []
    for i, part in enumerate(parts):
        fc.append(f"[{i}:v]fps={FPS},scale={W}:{H}:force_original_aspect_ratio=increase,"
                  f"crop={W}:{H},format=yuv420p,settb=AVTB,setpts=PTS-STARTPTS[v{i}]")
        fc.append(f"[{i}:a]aresample=48000,aformat=sample_fmts=fltp:sample_rates=48000:"
                  f"channel_layouts=stereo,atrim=0:{part['length']:.3f},asetpts=PTS-STARTPTS,"
                  f"volume={part['gain']:.2f}dB[a{i}]")
    vprev = "v0"
    for i in range(1, len(parts)):
        start, overlap = parts[i]["start"], parts[i]["overlap"]
        if overlap >= 0.05:
            fc.append(f"[{vprev}][v{i}]xfade=transition={XFADE[parts[i]['transition'].get('type') or 'cut']}:"
                      f"duration={overlap:.3f}:offset={start:.3f}[vx{i}]")
        else:
            fc.append(f"[{vprev}][v{i}]concat=n=2:v=1:a=0[vx{i}]")
        vprev = f"vx{i}"

    if any(part["lead"] > 0 and i > 0 for i, part in enumerate(parts)):
        # J-cut 的近似做法：每段原声按「成片起点 - audio_lead」adelay，再 amix。
        # 简化之处：转场重叠的那一小段里，两条原声会叠在一起，没有做 acrossfade 交叉淡化。
        labels = []
        for i, part in enumerate(parts):
            ms = max(0, int(round((part["start"] - (part["lead"] if i > 0 else 0)) * 1000)))
            fc.append(f"[a{i}]adelay={ms}|{ms}[ad{i}]")
            labels.append(f"[ad{i}]")
        fc.append("".join(labels) + f"amix=inputs={len(labels)}:normalize=0:"
                  "dropout_transition=0[aout]")
        aprev = "aout"
    else:
        aprev = "a0"
        for i in range(1, len(parts)):
            overlap = parts[i]["overlap"]
            if overlap >= 0.05:
                fc.append(f"[{aprev}][a{i}]acrossfade=d={overlap:.3f}:c1=tri:c2=tri[ax{i}]")
            else:
                fc.append(f"[{aprev}][a{i}]concat=n=2:v=0:a=1[ax{i}]")
            aprev = f"ax{i}"

    cmd = ["ffmpeg", "-y", "-v", "error"]
    for part in parts:
        cmd += ["-i", str(part["path"])]
    cmd += ["-filter_complex", ";".join(fc), "-map", f"[{vprev}]", "-map", f"[{aprev}]",
            "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out_path)]
    compose.run(cmd)
    return out_path


# ---------- 声音跨镜：画面照旧按 in/out 拼，声音按每段自己的「声音区间」放到时间轴 ----------
def _lcut_boundary(parts, b, audible):
    """第 b 段交界有没有声音跨镜（L-cut / J-cut）。有的话这里的交叉淡化让位给跨镜。"""
    prev, cur = parts[b - 1], parts[b]
    if prev["kind"] == "video" and prev["tail"] > 0.0005 and audible.get(b - 1, False):
        return True   # 上一段真有声音延续下来，才不用交叉淡化
    if cur["kind"] == "video" and cur["lead"] + max(0.0, cur["in"] - cur["audio_in"]) > 0.0005:
        return True
    return False


def audio_plan(parts):
    """每段视频的声音在成片时间轴上的位置。

    声音取自素材 [audio_in, out + audio_tail]；画面起点是 part["start"]，
    所以声音起点 = 画面起点 - audio_lead - max(0, in - audio_in)（两种提前量都算 J-cut）。
    返回的每一项：start（成片秒）、content（素材内起点）、dur（声音长度）、
    fade_in / fade_out（转场交叉淡化，L-cut 优先时不加）、duck（下一段开头让开的秒数）。
    """
    total = max((p["start"] + p["length"] for p in parts), default=0.0)
    entries, audible = [], {}
    for i, part in enumerate(parts):
        if part["kind"] != "video":
            continue
        audible[i] = compose.has_audio(Path(part["file"]))
        lead = part["lead"] + max(0.0, part["in"] - part["audio_in"])
        start = part["start"] - lead
        content = part["audio_in"]
        dur = (part["out"] + part["tail"]) - part["audio_in"]
        if dur <= 0.02 or start >= total:
            continue
        if start < 0:   # 片头前面没有画面可盖：只保留落在片内的那截声音
            drop = min(-start, dur)
            content += drop
            dur -= drop
            start = 0.0
        dur = min(dur, total - start)   # 片尾后面不留声音
        if dur <= 0.02:
            continue
        entries.append({"index": i, "part": part, "start": start, "content": content,
                        "dur": dur, "fade_in": 0.0, "fade_out": 0.0, "duck": 0.0,
                        "has_audio": audible[i]})
    for e in entries:
        i = e["index"]
        if i > 0 and parts[i]["overlap"] >= 0.05 and not _lcut_boundary(parts, i, audible):
            e["fade_in"] = min(parts[i]["overlap"], e["dur"])
        if (i + 1 < len(parts) and parts[i + 1]["kind"] == "video"
                and parts[i + 1]["overlap"] >= 0.05 and not _lcut_boundary(parts, i + 1, audible)):
            e["fade_out"] = min(parts[i + 1]["overlap"], e["dur"])
    # 上一段的声音尾巴还盖着下一段开头：下一段先淡到 -18 dB 让开，别两段人声叠在一起
    ordered = sorted(entries, key=lambda e: e["start"])
    for i, a in enumerate(ordered):
        if a["part"]["tail"] <= 0.0005 or not a["has_audio"]:
            continue   # 素材本身没有声音，尾巴是静音，不用让下一段躲开
        end = a["start"] + a["dur"]
        for b in ordered[i + 1:]:
            overlap = end - b["start"]
            if overlap <= 0.05:
                break
            b["duck"] = max(b["duck"], min(overlap, b["dur"]))
    return entries


def _duck_expr(dur):
    """让开的音量曲线：0.25 秒内淡到 -18 dB，盖住的那段保持，结束前再淡回原音量。"""
    gain = 10 ** (DUCK_DB / 20.0)
    ramp = min(0.25, dur / 2.0)
    return (f"'if(lt(t,{ramp:.3f}),1-(1-{gain:.4f})*t/{ramp:.3f},"
            f"if(lt(t,{dur - ramp:.3f}),{gain:.4f},"
            f"if(lt(t,{dur:.3f}),{gain:.4f}+(1-{gain:.4f})*(t-{dur - ramp:.3f})/{ramp:.3f},1)))'")


def build_base_split(parts, out_path):
    """用了一条滤镜图：画面 xfade/concat；声音每段各自取 audio_in 起的区间、adelay 后 amix。"""
    total = max((p["start"] + p["length"] for p in parts), default=0.0)
    audio = audio_plan(parts)
    fc = []
    for i, part in enumerate(parts):
        fc.append(f"[{i}:v]fps={FPS},scale={W}:{H}:force_original_aspect_ratio=increase,"
                  f"crop={W}:{H},format=yuv420p,settb=AVTB,setpts=PTS-STARTPTS[v{i}]")
    vprev = "v0"
    for i in range(1, len(parts)):
        start, overlap = parts[i]["start"], parts[i]["overlap"]
        if overlap >= 0.05:
            fc.append(f"[{vprev}][v{i}]xfade=transition={XFADE[parts[i]['transition'].get('type') or 'cut']}:"
                      f"duration={overlap:.3f}:offset={start:.3f}[vx{i}]")
        else:
            fc.append(f"[{vprev}][v{i}]concat=n=2:v=1:a=0[vx{i}]")
        vprev = f"vx{i}"

    cmd = ["ffmpeg", "-y", "-v", "error"]
    for part in parts:
        cmd += ["-i", str(part["path"])]
    index = len(parts)
    specs = []
    for e in audio:
        src = Path(e["part"]["file"])
        if e["has_audio"]:
            cmd += ["-ss", f"{e['content']:.3f}", "-i", str(src)]
        else:   # 素材生成时关了声音：补一段等长静音，保证时间轴对得上
            cmd += ["-f", "lavfi", "-i", "anullsrc=sample_rate=48000:channel_layout=stereo"]
        specs.append((e, index))
        index += 1
    cmd += ["-f", "lavfi", "-i", "anullsrc=sample_rate=48000:channel_layout=stereo"]
    silence = index
    labels = []
    for k, (e, idx) in enumerate(specs):
        ms = max(0, int(round(e["start"] * 1000)))
        chain = (f"[{idx}:a]aresample=48000,aformat=sample_fmts=fltp:sample_rates=48000:"
                 f"channel_layouts=stereo,asetpts=PTS-STARTPTS,atrim=0:{e['dur']:.3f},"
                 f"asetpts=PTS-STARTPTS,")
        if e["fade_in"] > 0.01:
            chain += f"afade=t=in:st=0:d={e['fade_in']:.3f},"
        if e["fade_out"] > 0.01:
            chain += (f"afade=t=out:st={max(0.0, e['dur'] - e['fade_out']):.3f}:"
                      f"d={e['fade_out']:.3f},")
        if e["duck"] > 0.05:
            chain += f"volume={_duck_expr(e['duck'])}:eval=frame,"
        if abs(e["part"]["gain"]) > 0.001:
            chain += f"volume={e['part']['gain']:.2f}dB,"
        fc.append(chain + f"adelay={ms}|{ms}[au{k}]")
        labels.append(f"[au{k}]")
    # 垫一条和成片等长的静音，保证音乐 / 音效还能在后面叠进来
    fc.append(f"[{silence}:a]aresample=48000,aformat=sample_fmts=fltp:sample_rates=48000:"
              f"channel_layouts=stereo,atrim=0:{total:.3f},asetpts=PTS-STARTPTS[asil]")
    labels.append("[asil]")
    fc.append("".join(labels) + f"amix=inputs={len(labels)}:normalize=0:dropout_transition=0,"
              f"atrim=0:{total:.3f},asetpts=PTS-STARTPTS[aout]")
    cmd += ["-filter_complex", ";".join(fc), "-map", f"[{vprev}]", "-map", "[aout]",
            "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out_path)]
    compose.run(cmd)
    return out_path


# ---------- 字幕 PNG（复用 compose 的字体和自动换行） ----------
def _text_png(text, out, size, color, stroke=3, stroke_fill="black", max_width=W - 60):
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = compose._font(size)
    lines = compose._wrap(draw, text, font, max_width)
    return img, draw, font, lines


def _centered(draw, lines, font, y, color, stroke=3, stroke_fill="black", width=W):
    for line in lines:
        x = (width - draw.textlength(line, font=font)) / 2
        draw.text((x, y), line, font=font, fill=color, stroke_width=stroke, stroke_fill=stroke_fill)
        y += font.size + 10


def subtitle_png(sub, out):
    """按 kind 画字幕：dialogue 底部白字、place 上部地点卡、name 金色姓名牌、title 剧名卡、ai 右上角小字。"""
    kind = sub.get("kind") or "dialogue"
    text = sub.get("text") or ""
    if kind == "dialogue":
        return compose.subtitle_png(text, out, size=26)
    img, draw, font, lines = _text_png(text, out, 26, "white")
    if kind == "place":
        font = compose._font(30)
        lines = compose._wrap(draw, text, font, W - 100)
        box_w = min(W - 40, max(draw.textlength(line, font=font) for line in lines) + 36)
        box_h = len(lines) * (font.size + 10) + 16
        draw.rounded_rectangle(((W - box_w) / 2, 74, (W + box_w) / 2, 74 + box_h),
                               radius=12, fill=(0, 0, 0, 140))
        _centered(draw, lines, font, 82, "white", stroke=2)
    elif kind == "name":
        font = compose._font(26)
        lines = compose._wrap(draw, text, font, int(W * 0.6))
        box_w = max(draw.textlength(line, font=font) for line in lines) + 24
        box_h = len(lines) * (font.size + 8) + 12
        y = H - 200 - box_h
        draw.rounded_rectangle((36, y, 36 + box_w, y + box_h), radius=8, fill=(0, 0, 0, 130))
        draw.line((36, y, 36, y + box_h), fill=GOLD, width=4)
        yy = y + 7
        for line in lines:
            draw.text((50, yy), line, font=font, fill=GOLD, stroke_width=2, stroke_fill="black")
            yy += font.size + 8
    elif kind == "title":
        font = compose._font(44)
        lines = compose._wrap(draw, text, font, W - 100)
        # 放在画面上部：剧名常和字卡（声明文字在正中间）同时出现，放中间会叠在一起
        _centered(draw, lines, font, H * 0.2, "white", stroke=4)
    else:  # ai：右上角小字，整片常驻（合成时不加 enable）
        font = compose._font(16)
        lines = compose._wrap(draw, text or "本片由 AI 生成", font, W - 40)
        box_w = max(draw.textlength(line, font=font) for line in lines) + 16
        box_h = len(lines) * (font.size + 4) + 10
        x = W - box_w - 14
        draw.rounded_rectangle((x, 20, x + box_w, 20 + box_h), radius=6, fill=(0, 0, 0, 120))
        yy = 25
        for line in lines:
            draw.text((x + 8, yy), line, font=font, fill=(255, 255, 255), stroke_width=1,
                      stroke_fill="black")
            yy += font.size + 4
    img.save(out)
    return out


# ---------- 旧剪辑单里 audio_lead 的简化实现（只在没有声音跨镜新字段时用） ----------
def edit_uses_audio_engine(edit):
    """剪辑单有没有用 audio_tail / audio_in 这两个新字段。"""
    for item in edit.get("video") or []:
        if not isinstance(item, dict):
            continue
        try:
            if float(item.get("audio_tail") or 0) > 0.0005:
                return True
            if item.get("audio_in") is not None and \
                    abs(float(item["audio_in"]) - float(item.get("in") or 0)) > 0.0005:
                return True
        except (TypeError, ValueError):
            continue
    return False


def apply_audio_lead(edit):
    """把 audio_lead 夹到 0–MAX_LEAD 秒，真正的声音提前在 build_base 里做。

    只给没有 audio_tail / audio_in 的旧剪辑单用（走 build_base_simple），保证结果和以前一样；
    用了声音跨镜的剪辑单不夹，提前量由 edits.py 校验（两段同时说话不超过 4 秒）。

    做法（近似）：有 audio_lead 时，不用 acrossfade 串音频，而是把每段原声按
    「它在成片里的起点 - audio_lead」各自 adelay，再 amix 起来——所以下一段的声音会真的提前
    叠进上一段末尾（J-cut）。简化之处是转场重叠的那一小段里两条原声会叠着响，没有交叉淡化；
    对白段之间影响很小。上限 MAX_LEAD 秒，免得提前太多盖住上一段。
    """
    for i, item in enumerate(edit.get("video") or []):
        lead = float(item.get("audio_lead") or 0)
        if i == 0 or lead <= 0:
            continue
        item["audio_lead"] = min(lead, MAX_LEAD)
    return edit


# ---------- 第二步：字幕 + 音乐 / 音效 + loudnorm ----------
def _note(edit, notes):
    """把「配乐比文件短」这类提示写进剪辑单报告（同时打到合成日志里）。"""
    if not notes:
        return
    report = (edit.get("report") or "").strip()
    edit["report"] = (report + "\n" if report else "") + "\n".join(notes)
    for text in notes:
        print(f"提示：{text}")


def music_plan(project_dir, entry, notes):
    """一块音乐实际能播多久。

    文件从 src_start 起剩下的音频比 duration 短：loop 就循环补足（接缝 0.5 秒交叉淡化），
    否则截到文件能覆盖的长度，淡出按实际长度算——免得淡出落在文件结束之后、音乐提前断掉。
    """
    path = Path(project_dir) / entry["file"]
    need = float(entry.get("duration") or 0.0)
    src_start = max(0.0, float(entry.get("src_start") or 0.0))
    name = entry.get("label") or path.name
    plan = {"src_start": src_start, "dur": need, "need": need, "avail": None,
            "mode": "plain", "loop": bool(entry.get("loop"))}
    file_dur = edits.probe_duration(path)
    if file_dur is None:
        return plan   # 读不出文件时长：照老办法按安排的长度截
    if src_start >= file_dur - 0.02:
        notes.append(f"{name} 只有 {file_dur:.1f} 秒，从第 {src_start:.1f} 秒开始取就没有声音了，这块跳过")
        return None
    avail = file_dur - src_start
    plan["avail"] = avail
    if need <= avail + 0.02:
        return plan
    if plan["loop"] and avail >= 0.2:   # 太短的文件循环起来没有意义，按截短处理
        plan["mode"] = "loop"
        return plan
    if avail < 0.1:
        notes.append(f"{name} 只有 {file_dur:.1f} 秒，从第 {src_start:.1f} 秒开始取只剩 {avail:.1f} 秒，这块跳过")
        return None
    plan["mode"] = "truncate"
    plan["dur"] = avail
    notes.append(f"{name} 只有 {avail:.1f} 秒，块安排了 {need:.1f} 秒，"
                 f"按 {avail:.1f} 秒收尾、淡出在声音结束前完成")
    return plan


def _format_audio(label):
    return (f"{label}aresample=48000,aformat=sample_fmts=fltp:sample_rates=48000:"
            "channel_layouts=stereo")


def _music_chain(n, idx, entry, plan, voice_windows, fc):
    """一条音乐的滤镜链（到 adelay 之前）。loop 时先把文件循环拼成够长的再处理。"""
    dur = plan["dur"]
    if plan["mode"] == "loop" and plan["avail"]:
        avail = plan["avail"]
        xf = min(LOOP_CROSSFADE, avail / 2.0)
        copies = 1
        while copies * avail - (copies - 1) * xf < dur - 0.01 and copies < MAX_LOOP_COPIES:
            copies += 1
        names = [f"lpc{n}_{i}" for i in range(copies)]
        fc.append(_format_audio(f"[{idx}:a]")
                  + f",asetpts=PTS-STARTPTS,atrim=0:{avail:.3f},asetpts=PTS-STARTPTS,"
                    f"asplit={copies}" + "".join(f"[{x}]" for x in names))
        prev = names[0]
        for i in range(1, copies):
            out = f"lpx{n}_{i}"
            fc.append(f"[{prev}][{names[i]}]acrossfade=d={xf:.3f}:c1=tri:c2=tri[{out}]")
            prev = out
        chain = f"[{prev}]atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
    else:
        chain = _format_audio(f"[{idx}:a]") + f",asetpts=PTS-STARTPTS,atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
    chain += f"volume={float(entry.get('gain_db') or 0):.2f}dB,"
    # 旁白出现时音乐再压低 8 dB（旁白本身在 sfx 里，不受影响）
    start = float(entry.get("start") or 0)
    narration_gain = 10 ** (NARRATION_DUCK_DB / 20.0)
    for a, b in voice_windows:
        lo, hi = max(0.0, a - start), min(dur, b - start)
        if hi - lo <= 0.05:
            continue
        chain += f"volume='if(between(t,{lo:.3f},{hi:.3f}),{narration_gain:.4f},1)':eval=frame,"
    fade_in = min(float(entry.get("fade_in") or 0), dur)
    fade_out = min(float(entry.get("fade_out") or 0), dur)
    if fade_in > 0:
        chain += f"afade=t=in:st=0:d={fade_in:.3f},"
    if fade_out > 0:
        chain += f"afade=t=out:st={max(0.0, dur - fade_out):.3f}:d={fade_out:.3f},"
    return chain


def _sfx_chain(idx, entry, project_dir):
    """音效 / 旁白：可选 duration 截短、淡入淡出；旁白不做任何压缩。"""
    chain = _format_audio(f"[{idx}:a]") + ",asetpts=PTS-STARTPTS,"
    dur = entry.get("duration")
    if dur is None:
        dur = edits.probe_duration(Path(project_dir) / entry["file"])
    dur = float(dur) if dur else None
    if dur:
        chain += f"atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
    chain += f"volume={float(entry.get('gain_db') or 0):.2f}dB,"
    fade_in = float(entry.get("fade_in") or 0)
    fade_out = float(entry.get("fade_out") or 0)
    if fade_in > 0:
        chain += f"afade=t=in:st=0:d={fade_in:.3f},"
    if fade_out > 0 and dur:
        chain += (f"afade=t=out:st={max(0.0, dur - min(fade_out, dur)):.3f}:"
                  f"d={min(fade_out, dur):.3f},")
    return chain


def final_mix(project_dir, edit, base_path, work, out_path):
    subs = edit.get("subs") or []
    notes = []
    music = []
    for entry in edit.get("music") or []:
        if not entry.get("file"):
            continue
        plan = music_plan(project_dir, entry, notes)
        if plan:
            music.append((entry, plan))
    sfx = [s for s in (edit.get("sfx") or []) if s.get("file")]
    if not subs and not music and not sfx:
        _note(edit, notes)
        shutil.copyfile(base_path, out_path)
        return out_path

    # 旁白（sfx kind=voice）出现的时间段
    voice_windows = []
    for entry in sfx:
        if entry.get("kind") != "voice":
            continue
        dur = entry.get("duration") or edits.probe_duration(Path(project_dir) / entry["file"])
        if dur:
            start = float(entry.get("start") or 0)
            voice_windows.append((start, start + float(dur)))

    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(base_path)]
    index = 1
    sub_inputs = []
    for i, sub in enumerate(subs):
        png = subtitle_png(sub, work / f"sub{i}.png")
        cmd += ["-i", str(png)]
        sub_inputs.append((sub, index))
        index += 1
    audio_inputs = []
    for entry, plan in music:
        cmd += ["-ss", f"{plan['src_start']:.3f}", "-i", str(Path(project_dir) / entry["file"])]
        audio_inputs.append(("music", entry, index, plan))
        index += 1
    for entry in sfx:
        cmd += ["-i", str(Path(project_dir) / entry["file"])]
        audio_inputs.append(("sfx", entry, index, None))
        index += 1

    fc = []
    vprev = "0:v"
    for i, (sub, idx) in enumerate(sub_inputs):
        enable = "" if (sub.get("kind") == "ai") else f":enable='between(t,{sub['start']:.3f},{sub['end']:.3f})'"
        fc.append(f"[{vprev}][{idx}:v]overlay=0:0{enable}[vs{i}]")
        vprev = f"vs{i}"

    dialogue = any(s.get("kind") == "dialogue" for s in subs)
    music_count = len(music)
    use_sidechain = music_count > 0 and dialogue
    if audio_inputs:
        sc_labels = []
        if use_sidechain:
            # 原声既当主音轨，又给每条音乐当侧链：先 asplit 成 1 + N 路
            sc_labels = [f"[sc{i}]" for i in range(music_count)]
            fc.append(_format_audio("[0:a]") + "," + f"asplit={music_count + 1}[voice]" + "".join(sc_labels))
        else:
            fc.append(_format_audio("[0:a]") + "[voice]")
        labels = ["[voice]"]
        sc_index = 0
        for n, (kind, entry, idx, plan) in enumerate(audio_inputs):
            if kind == "music":
                chain = _music_chain(n, idx, entry, plan, voice_windows, fc)
            else:
                chain = _sfx_chain(idx, entry, project_dir)
            ms = max(0, int(round(float(entry.get("start") or 0) * 1000)))
            chain += f"adelay={ms}|{ms}[m{n}]"
            fc.append(chain)
            if kind == "music" and use_sidechain:
                # 有对白时用原声当侧链把音乐压下去（侧链压缩）
                fc.append(f"[m{n}]{sc_labels[sc_index]}sidechaincompress=threshold=0.05:ratio=6:"
                          f"attack=20:release=400[md{n}]")
                sc_index += 1
                labels.append(f"[md{n}]")
            else:
                labels.append(f"[m{n}]")
        fc.append("".join(labels) + f"amix=inputs={len(labels)}:normalize=0:"
                  "dropout_transition=0[amix]")
        fc.append("[amix]loudnorm=I=-16:TP=-1.5:LRA=11[aout]")
    else:
        fc.append("[0:a]loudnorm=I=-16:TP=-1.5:LRA=11[aout]")

    vmap = f"[{vprev}]" if sub_inputs else "0:v"   # 没有字幕时画面不用过滤镜图
    cmd += ["-filter_complex", ";".join(fc), "-map", vmap, "-map", "[aout]",
            "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out_path)]
    compose.run(cmd)
    _note(edit, notes)
    return out_path


# ---------- 入口 ----------
def render(project_dir, episode, out_path, tmp_dir):
    project_dir = Path(project_dir)
    edit_file = project_dir / "edits" / f"第{episode}集.json"
    if not edit_file.is_file():
        raise RuntimeError(f"第 {episode} 集还没有剪辑单：{edit_file}")
    edit = json.loads(edit_file.read_text(encoding="utf-8"))
    if not edit_uses_audio_engine(edit):
        apply_audio_lead(edit)   # 旧剪辑单沿用 2 秒上限的近似做法
    work = Path(tmp_dir) / "work"
    work.mkdir(parents=True, exist_ok=True)
    parts = render_parts(project_dir, edit, work)
    if not parts:
        raise RuntimeError("剪辑单里没有可以合成的素材")
    base = work / "base.mp4"
    build_base(parts, base)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    final_mix(project_dir, edit, base, work, out_path)
    # 当时用的剪辑单副本
    out_path.with_suffix(".json").write_text(
        json.dumps(edit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out_path


def main(argv):
    if len(argv) != 5:
        print("用法：render_episode.py <项目目录> <集数> <输出 mp4> <临时目录>", file=sys.stderr)
        return 2
    project_dir, episode, out_path, tmp_dir = argv[1], int(argv[2]), argv[3], argv[4]
    try:
        out = render(project_dir, episode, out_path, tmp_dir)
    except Exception as exc:  # 给上层留一小段可读的错误
        print(f"合成失败：{exc}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(Path(tmp_dir) / "work", ignore_errors=True)
    print(f"完成：{out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

