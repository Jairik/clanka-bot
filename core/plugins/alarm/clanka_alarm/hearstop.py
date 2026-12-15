"""Keyword spotter that alarmd runs only while an alarm rings, so "stop" works without a wake word.

This file runs in its own small venv (``sherpa-onnx``, ``sentencepiece``, ``numpy``; see
``install.sh``), never inside the stdlib-only daemon. It reads 16 kHz mono s16le audio on stdin,
normally ``parec`` on the echo-cancelled mic, and prints one JSON line per event:

    {"ready": true}
    {"heard": "stop alarm"}

The model is sherpa-onnx's open-vocabulary zipformer (GigaSpeech, ~3 MB): phrases are plain text,
tokenized at start, so no training. It is the same engine and model Hermes offers for wake words.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

RATE = 16000
CHUNK = 3200  # bytes: 0.1 s of s16le mono


def _model_file(d: Path, part: str) -> str:
    # The release ships float and int8 variants; take the float one ("*[!8].onnx").
    hits = sorted(p for p in d.glob(f"{part}-*.onnx") if not p.stem.endswith("int8"))
    if not hits:
        raise SystemExit(f"hearstop: no {part} model in {d}")
    return str(hits[0])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--model-dir", required=True)
    ap.add_argument("--phrase", action="append", required=True)
    ap.add_argument("--threshold", type=float, default=0.25, help="sherpa keywords_threshold (higher = stricter)")
    ap.add_argument("--boost", type=float, default=1.0, help="sherpa keywords_score (higher = easier to fire)")
    args = ap.parse_args(argv)

    import numpy as np
    import sentencepiece
    import sherpa_onnx

    d = Path(args.model_dir)
    phrases = list(dict.fromkeys(p.strip().lower() for p in args.phrase if p.strip()))
    # What sherpa_onnx.text2token does for an English BPE model, without its pypinyin import.
    bpe = sentencepiece.SentencePieceProcessor(model_file=str(d / "bpe.model"))
    vocab = {line.split()[0] for line in (d / "tokens.txt").read_text(encoding="utf-8").splitlines() if line.split()}
    tokens = [bpe.encode(p.upper(), out_type=str) for p in phrases]
    for phrase, toks in zip(phrases, tokens):
        if not toks or any(t not in vocab for t in toks):
            raise SystemExit(f"hearstop: can't spell {phrase!r} with this model")
    display: dict[str, str] = {}
    fd, keywords = tempfile.mkstemp(prefix="alarm-kws-", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for phrase, toks in zip(phrases, tokens):
                name = phrase.upper().replace(" ", "_")   # sherpa rejects spaces in the @name
                display[name] = phrase
                handle.write(" ".join(toks) + f" @{name}\n")
        spotter = sherpa_onnx.KeywordSpotter(
            tokens=str(d / "tokens.txt"), encoder=_model_file(d, "encoder"), decoder=_model_file(d, "decoder"),
            joiner=_model_file(d, "joiner"), keywords_file=keywords, keywords_threshold=args.threshold, keywords_score=args.boost,
            num_threads=1)
    finally:
        os.unlink(keywords)
    stream = spotter.create_stream()
    print(json.dumps({"ready": True, "phrases": phrases}), flush=True)

    pending = b""
    source = sys.stdin.buffer
    while True:
        data = source.read(CHUNK)
        if not data:
            return 0
        data, pending = pending + data, b""
        if len(data) % 2:
            data, pending = data[:-1], data[-1:]
        stream.accept_waveform(RATE, np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0)
        while spotter.is_ready(stream):
            spotter.decode_stream(stream)
            result = str(spotter.get_result(stream) or "")
            if result:
                print(json.dumps({"heard": display.get(result, result.replace("_", " ").lower())}), flush=True)
                spotter.reset_stream(stream)  # one utterance fires once


if __name__ == "__main__":
    sys.exit(main())
