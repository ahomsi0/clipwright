"""Caption helpers: read YouTube json3 captions, slice per clip, and write .ass (burn-in) / .srt files.

A transcript is a list of words: {"s": start_sec, "e": end_sec, "w": "text"}.
"""
import json
import re

# ---------------------------------------------------------------- reading


def words_from_json3(path):
    """YouTube json3 captions -> words. Auto captions carry per-word offsets; manual ones only
    per-line timing, so their words are spread evenly over the line."""
    data = json.load(open(path, encoding="utf-8"))
    words = []
    for ev in data.get("events", []):
        segs = ev.get("segs")
        if not segs or "tStartMs" not in ev:
            continue
        t0 = ev["tStartMs"] / 1000
        dur = (ev.get("dDurationMs") or 0) / 1000
        parts = [(t0 + (s.get("tOffsetMs") or 0) / 1000, s.get("utf8", "")) for s in segs]
        timed = any("tOffsetMs" in s for s in segs[1:])
        if timed:
            for i, (st, txt) in enumerate(parts):
                txt = txt.strip()
                if not txt:
                    continue
                en = parts[i + 1][0] if i + 1 < len(parts) else st + min(1.0, max(0.25, dur))
                words.append({"s": st, "e": max(en, st + 0.05), "w": txt})
        else:
            text = " ".join(t for _, t in parts).replace("\n", " ")
            toks = [t for t in text.split() if t]
            if not toks or dur <= 0:
                continue
            step = dur / len(toks)
            for i, t in enumerate(toks):
                words.append({"s": t0 + i * step, "e": t0 + (i + 1) * step, "w": t})
    words.sort(key=lambda w: w["s"])
    # auto captions: cap each word's end at the next word's start
    for a, b in zip(words, words[1:]):
        if a["e"] > b["s"]:
            a["e"] = max(a["s"] + 0.05, b["s"])
    return [w for w in words if not re.fullmatch(r"\[.*\]", w["w"])]  # drop [Music] etc.


def slice_words(words, start, end):
    """Words inside [start, end), re-timed so the clip starts at 0."""
    start = start or 0.0
    out = []
    for w in words:
        if w["e"] <= start or (end is not None and w["s"] >= end):
            continue
        s = max(0.0, w["s"] - start)
        e = (min(w["e"], end) if end is not None else w["e"]) - start
        out.append({"s": s, "e": max(e, s + 0.05), "w": w["w"]})
    return out


# ---------------------------------------------------------------- grouping


def chunk(words, max_words, max_chars, max_gap=0.8):
    """Group words into short lines, breaking on pauses and sentence ends."""
    chunks, cur = [], []
    for w in words:
        if cur:
            text_len = sum(len(x["w"]) + 1 for x in cur) + len(w["w"])
            gap = w["s"] - cur[-1]["e"]
            ends_sentence = re.search(r"[.!?]$", cur[-1]["w"]) is not None
            if len(cur) >= max_words or text_len > max_chars or gap > max_gap or ends_sentence:
                chunks.append(cur)
                cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    out = []
    for i, c in enumerate(chunks):
        nxt = chunks[i + 1][0]["s"] if i + 1 < len(chunks) else None
        e = c[-1]["e"] + 0.25
        if nxt is not None:
            e = min(e, nxt)
        out.append({"s": c[0]["s"], "e": max(e, c[0]["s"] + 0.3), "words": c})
    return out


# ---------------------------------------------------------------- writers


def _ts_ass(t):
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _ts_srt(t):
    t = max(0.0, t)
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _esc(t):
    return t.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def make_ass(words, style, aspect):
    """style: 'bold' (big centered words, current word highlighted) or 'classic' (lines at the bottom).
    aspect: output width/height."""
    vertical = aspect < 1
    play_h = 1920 if vertical else 1080
    play_w = round(play_h * aspect)
    if style == "bold":
        size = 120 if vertical else 84
        if 0.75 <= aspect <= 1.0:  # square / 4:5
            size = 104
        margin_v = round(play_h * (0.30 if vertical else 0.12))
        st = (f"Style: Main,Arial Black,{size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,"
              f"-1,0,0,0,100,100,0,0,1,{round(size * 0.07)},2,2,60,60,{margin_v},1")
        groups = chunk(words, 3, 14 if vertical else 22)
    else:
        size = 58 if vertical else 46
        margin_v = round(play_h * (0.16 if vertical else 0.06))
        st = (f"Style: Main,Helvetica Neue,{size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H90000000,"
              f"-1,0,0,0,100,100,0,0,3,10,0,2,80,80,{margin_v},1")
        groups = chunk(words, 8, 30 if vertical else 44, max_gap=1.2)

    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {play_w}", f"PlayResY: {play_h}",
        "WrapStyle: 0", "ScaledBorderAndShadow: yes", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        st, "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for g in groups:
        ws = g["words"]
        if style == "bold":
            texts = [_esc(w["w"]).upper() for w in ws]
            for i, w in enumerate(ws):
                s = g["s"] if i == 0 else w["s"]
                e = ws[i + 1]["s"] if i + 1 < len(ws) else g["e"]
                if e <= s:
                    continue
                shown = " ".join(
                    (r"{\c&H00E6FF&}" + t + r"{\c&HFFFFFF&}") if j == i else t for j, t in enumerate(texts))
                pop = r"{\fscx108\fscy108\t(0,90,\fscx100\fscy100)}" if i == 0 else ""
                lines.append(f"Dialogue: 0,{_ts_ass(s)},{_ts_ass(e)},Main,,0,0,0,,{pop}{shown}")
        else:
            text = " ".join(_esc(w["w"]) for w in ws)
            lines.append(f"Dialogue: 0,{_ts_ass(g['s'])},{_ts_ass(g['e'])},Main,,0,0,0,,{text}")
    return "\n".join(lines) + "\n"


def make_srt(words):
    out = []
    for i, g in enumerate(chunk(words, 8, 42, max_gap=1.2), 1):
        out.append(f"{i}\n{_ts_srt(g['s'])} --> {_ts_srt(g['e'])}\n{' '.join(w['w'] for w in g['words'])}\n")
    return "\n".join(out)


def sentences(words, max_gap=1.0):
    """Split words into sentences: [{"s","e","text"}]. Breaks on . ! ? and on long pauses."""
    out, cur = [], []
    for w in words:
        if cur and (w["s"] - cur[-1]["e"] > max_gap):
            out.append(cur)
            cur = []
        cur.append(w)
        if re.search(r"[.!?][\"')\]]*$", w["w"]):
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return [{"s": round(c[0]["s"], 2), "e": round(c[-1]["e"], 2), "text": " ".join(x["w"] for x in c)} for c in out]
