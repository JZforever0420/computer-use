"""Reproducible CPU timings on synthetic UI. Does not access your desktop."""

from __future__ import annotations

import sys
from statistics import median
from time import perf_counter
from types import SimpleNamespace

from examples.overlay_demo import ROWS, demo_screen
from src.edge import EdgeView, pixel_diff
from src.visual import OcrLocator


def measure(fn, count=5):
    samples = []
    for _ in range(count):
        start = perf_counter()
        fn()
        samples.append((perf_counter() - start) * 1000)
    return round(median(samples), 2)


def main():
    frames = [demo_screen(0), demo_screen(1)]
    small = [frame.crop((185, 265, 500, 313)) for frame in frames]
    print("Synthetic 1120x640 task list, 315x48 crop, milliseconds (5 warm samples)")
    print("pixel diff", measure(lambda: pixel_diff((frames[0], (0, 0)), (frames[1], (0, 0)))))
    for engine in (["windows"] if sys.platform == "win32" else []) + ["rapidocr"]:
        ocr = OcrLocator(engine=engine)
        try:
            cold = measure(lambda ocr=ocr: ocr.read(frames[0]), 1)
        except (ImportError, RuntimeError, OSError) as exc:
            print(engine, "unavailable", type(exc).__name__)
            continue
        hits = {h["text"] for h in ocr.read(frames[0])}
        matched = sum(label in hits for label in ROWS)
        cached = measure(lambda ocr=ocr: ocr.read(frames[0]))
        full = iter([frames[1], frames[0]] * 3)
        changed = measure(lambda ocr=ocr, full=full: ocr.read(next(full)))
        crop = iter(small * 3)
        roi = measure(lambda ocr=ocr, crop=crop: ocr.read(next(crop), (185, 265)))
        print(
            engine,
            f"cold={cold}, changed={changed}, cached={cached}, "
            f"crop={roi}, exact labels={matched}/{len(ROWS)}",
        )
    view = EdgeView(SimpleNamespace(capture=lambda region: (frames[0], (0, 0))))
    _, full = view.read("ocr")
    _, filtered = view.read("ocr", query=ROWS[0], limit=1)
    print(f"MCP observation size (characters): {len(full)} -> {len(filtered)}")
    print(filtered)


if __name__ == "__main__":
    main()
