"""Render an asciinema v2 cast to an animated GIF with pyte and Pillow.

usage: uvx --with pyte --with pillow python -I scripts/demo-render.py <in.cast> <out.gif> <font.ttf|ttc>
Idle gaps are capped, so waits for the cluster do not drag the demo out.
"""
import json
import sys

import pyte
from PIL import Image, ImageDraw, ImageFont

IDLE_CAP = 1.6        # longest pause kept, seconds
MIN_FRAME = 0.04      # merge output closer than this into one frame
HOLD_END = 4.0
FONT_SIZE = 15
PAD = 14

BG = (24, 25, 33)
FG = (220, 223, 228)
PALETTE = {
    "black": (40, 42, 54), "red": (255, 92, 87), "green": (90, 247, 142), "brown": (243, 249, 157),
    "yellow": (243, 249, 157), "blue": (87, 199, 255), "magenta": (255, 106, 193),
    "cyan": (154, 237, 254), "white": (241, 241, 240), "gray": (120, 124, 140),
}
BRIGHT = {"red": (255, 120, 115), "green": (120, 255, 170), "cyan": (180, 245, 255),
          "white": (255, 255, 255), "yellow": (250, 252, 190)}


def colour(name: str, default, bold: bool):
    if name == "default":
        return default
    if bold and name in BRIGHT:
        return BRIGHT[name]
    if name in PALETTE:
        return PALETTE[name]
    if len(name) == 6:
        try:
            return tuple(int(name[i:i + 2], 16) for i in (0, 2, 4))
        except ValueError:
            pass
    return default


def main(cast_path: str, out_path: str, font_path: str) -> None:
    lines = open(cast_path).read().splitlines()
    head = json.loads(lines[0])
    cols, rows = head["width"], head["height"]
    events = [json.loads(x) for x in lines[1:] if x.strip()]

    font = ImageFont.truetype(font_path, FONT_SIZE)
    bold = ImageFont.truetype(font_path, FONT_SIZE, index=1) if font_path.endswith(".ttc") else font
    l, t, r, b = font.getbbox("M")
    cw, ch = font.getlength("M"), int(FONT_SIZE * 1.35)
    width, height = int(cols * cw) + 2 * PAD, rows * ch + 2 * PAD

    screen = pyte.Screen(cols, rows)
    stream = pyte.ByteStream(screen)

    def draw() -> Image.Image:
        img = Image.new("RGB", (width, height), BG)
        d = ImageDraw.Draw(img)
        for y in range(rows):
            line = screen.buffer[y]
            for x in range(cols):
                c = line[x]
                fg = colour(c.fg, FG, c.bold)
                bg = colour(c.bg, BG, False)
                if c.reverse:
                    fg, bg = bg, fg
                px, py = PAD + x * cw, PAD + y * ch
                if bg != BG:
                    d.rectangle([px, py, px + cw, py + ch], fill=bg)
                if c.data.strip():
                    d.text((px, py + 2), c.data, font=bold if c.bold else font, fill=fg)
        # cursor
        cx, cy = screen.cursor.x, screen.cursor.y
        if not screen.cursor.hidden:
            d.rectangle([PAD + cx * cw, PAD + cy * ch + 2, PAD + (cx + 1) * cw - 1, PAD + (cy + 1) * ch - 1],
                        fill=(200, 200, 200))
        return img

    frames, durations = [], []
    last_t = 0.0
    pending = False
    for i, (t, kind, data) in enumerate(events):
        if kind != "o":
            continue
        # pyte has no dim; render it as gray so the CLI's muted text stays muted
        data = data.replace("\x1b[2m", "\x1b[90m")
        stream.feed(data.encode())
        nxt = events[i + 1][0] if i + 1 < len(events) else t + HOLD_END
        gap = nxt - t
        if gap < MIN_FRAME and i + 1 < len(events):
            pending = True
            continue
        frames.append(draw())
        durations.append(min(max(nxt - last_t if pending else gap, MIN_FRAME), IDLE_CAP))
        last_t, pending = nxt, False
    durations[-1] = HOLD_END
    frames[0].save(out_path, save_all=True, append_images=frames[1:], loop=0,
                   duration=[int(d * 1000) for d in durations], optimize=True, disposal=1)
    print(f"{len(frames)} frames, {sum(durations):.0f}s, {width}x{height}")


if __name__ == "__main__":
    main(*sys.argv[1:4])
