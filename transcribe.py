"""Transcribe an audio/video file with faster-whisper and write word timings as JSON.

Usage: python transcribe.py INPUT OUTPUT.json [--model small] [--lang en]
Prints progress lines to stdout: PROG <fraction> and LANG <code>.
"""
import argparse
import json
import os
import subprocess
import sys

import numpy as np
from faster_whisper import WhisperModel


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--model", default="small")
    ap.add_argument("--lang", default=None)
    a = ap.parse_args()

    # decode with ffmpeg (16 kHz mono float) instead of PyAV, which breaks across versions
    raw = subprocess.run([os.environ.get("CLIPWRIGHT_FFMPEG") or "ffmpeg", "-nostdin", "-v", "error", "-i", a.input, "-vn", "-ac", "1", "-ar", "16000",
                          "-f", "f32le", "-"], capture_output=True, check=True).stdout
    audio = np.frombuffer(raw, dtype=np.float32)
    if audio.size == 0:
        raise RuntimeError("no audio in this file")

    model = None
    for device, ctype in (("mps", "float16"), ("cpu", "int8")):  # Apple GPU first, CPU fallback
        try:
            model = WhisperModel(a.model, device=device, compute_type=ctype)
            segments, info = model.transcribe(audio, language=a.lang, word_timestamps=True,
                                              vad_filter=True, beam_size=1)
            break
        except Exception:  # noqa: BLE001
            if device == "cpu":
                raise
    print(f"LANG {info.language}", flush=True)
    total = info.duration or 1
    words = []
    for seg in segments:
        for w in seg.words or []:
            text = w.word.strip()
            if text:
                words.append({"s": round(w.start, 3), "e": round(w.end, 3), "w": text})
        print(f"PROG {min(1.0, seg.end / total):.4f}", flush=True)
    with open(a.output, "w", encoding="utf-8") as f:
        json.dump({"language": info.language, "words": words}, f)
    print("PROG 1.0", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR {exc}", flush=True)
        sys.exit(1)
