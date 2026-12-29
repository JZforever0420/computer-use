"""Read-only overlay demo. --video FILE renders the same layers over a test UI."""

from __future__ import annotations

import argparse
import subprocess
import threading
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

from src.hotkey import HotkeyStop
from src.overlay import create_overlay
from src.overlay_art import Scene, _font

SIZE = (1120, 640)
ROWS = ("核对发布清单", "整理设计文件", "更新使用说明", "检查显示器缩放")


def demo_screen(completed: int = 0):
    """A synthetic task list. No screenshots or private window data in previews."""
    bg = Image.new("RGB", SIZE, "#edeae4")
    shadow = Image.new("RGBA", SIZE)
    ImageDraw.Draw(shadow).rounded_rectangle((167, 121, 953, 560), 20, fill="#3523122c")
    bg.paste("#352312", (0, 0, *SIZE), shadow.filter(ImageFilter.GaussianBlur(19)).getchannel("A"))
    d = ImageDraw.Draw(bg)
    d.rounded_rectangle((150, 96, 970, 553), 17, fill="#fffefb", outline="#ddd8d0")
    for i, color in enumerate(("#e38672", "#edc477", "#9cbb94")):
        d.ellipse((176 + i * 18, 117, 186 + i * 18, 127), fill=color)
    d.text((560, 121), "工作空间", font=_font(13), fill="#79736a", anchor="mm")
    d.line((151, 147, 969, 147), fill="#eae7df")
    d.text((216, 206), "今天的任务", font=_font(28, True), fill="#292720", anchor="lm")
    d.text((903, 206), f"{completed} / 4  已完成", font=_font(14), fill="#79736a", anchor="rm")
    d.rounded_rectangle((217, 241, 903, 244), 2, fill="#eeebe6")
    if completed:
        d.rounded_rectangle((217, 241, 217 + round(686 * completed / 4), 244), 2, fill="#ce7757")
    for i, title in enumerate(ROWS):
        y = 286 + i * 61
        checked = i < completed
        d.rounded_rectangle(
            (220, y - 10, 240, y + 10),
            6,
            width=2,
            outline="#c9c4bb" if not checked else "#c56947",
            fill="#c56947" if checked else None,
        )
        if checked:
            d.line((225, y, 229, y + 4, 236, y - 5), width=2, fill="white")
        d.text(
            (260, y), title, font=_font(17), fill="#a29d96" if checked else "#36322d", anchor="lm"
        )
        d.text(
            (901, y),
            ("上午", "上午", "下午", "下午")[i],
            font=_font(13),
            fill="#969188",
            anchor="rm",
        )
        if i < 3:
            d.line((218, y + 30, 902, y + 30), fill="#eeebe6")
    return bg


def render_video(path: Path):
    fps = 60
    path.parent.mkdir(exist_ok=True, parents=True)
    steps = [(0.0, ("banner", "正在使用电脑  ·  观察"))]
    for i, start in enumerate((0.95, 2.18, 3.41)):
        y = 286 + 61 * i
        steps += [
            (start, ("banner", "正在使用电脑  ·  点击")),
            (start, ("cursor", 230, y)),
            (start, ("highlight", (220, y - 10, 20, 20), "")),
            (start + 0.16, ("ripple", 230, y)),
        ]
    steps += [(4.55, ("dismiss", 0.2))]
    states = [demo_screen(i) for i in range(4)]
    scene = Scene()
    cursor = (534, 323)
    completed = 0
    with subprocess.Popen(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "rawvideo",
            "-s",
            f"{SIZE[0]}x{SIZE[1]}",
            "-pix_fmt",
            "rgb24",
            "-r",
            str(fps),
            "-i",
            "-",
            "-c:v",
            "libx264",
            "-crf",
            "16",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(path),
        ],
        stdin=subprocess.PIPE,
    ) as proc:
        for frame in range(round(fps * 5.35)):
            t = frame / fps
            while steps and steps[0][0] <= t:
                start, cmd = steps.pop(0)
                scene.update(cmd, start, cursor)
                if cmd[0] == "ripple":
                    completed += 1
                    cursor = cmd[1:]
            screen = states[completed].copy()
            for layer in scene.layers(t, (0, 0, *SIZE), 1.0, cursor):
                mask = layer.image.getchannel("A").point(
                    lambda i, a=layer.opacity: round(i * a / 255)
                )
                screen.paste(layer.image, (layer.left, layer.top), mask)
            # Represent the OS pointer in the offline demo only.
            x, y = cursor
            pointer = [
                (x + dx, y + dy)
                for dx, dy in [(0, 0), (1, 21), (6, 16), (10, 24), (14, 22), (10, 14), (17, 14)]
            ]
            ImageDraw.Draw(screen).polygon(pointer, fill="#252421", outline="white")
            proc.stdin.write(screen.tobytes())
        proc.stdin.close()
        if proc.wait():
            raise RuntimeError("ffmpeg failed")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--video", type=Path, help="create an offline MP4 using ffmpeg")
    args = parser.parse_args()
    if args.video:
        render_video(args.video)
        return
    from src.backends import create_backend

    backend = create_backend()
    stop = threading.Event()
    overlay = create_overlay()
    hotkey = HotkeyStop(on_stop=stop.set)
    overlay.start()
    hotkey.start()
    try:
        overlay.banner("正在使用电脑  ·  观察")
        elements = backend.snapshot()
        targets = [e.bounds for e in elements if 12 < e.bounds[2] < 500 and 10 < e.bounds[3] < 120]
        if not targets:
            image, (x, y) = backend.capture()
            targets = [(x + image.width // 2 - 40, y + image.height // 2 - 16, 80, 32)]
        for i in range(4):
            if stop.wait(0.95):
                break
            x, y, w, h = targets[i % len(targets)]
            point = x + w // 2, y + h // 2
            overlay.banner("正在使用电脑  ·  演示")
            overlay.cursor(*point)
            overlay.highlight((x, y, w, h))
            if stop.wait(0.16):
                break
            overlay.ripple(*point)
        stop.wait(0.75)
    finally:
        overlay.dismiss()
        time.sleep(0.26)
        hotkey.stop()
        overlay.stop()


if __name__ == "__main__":
    main()
