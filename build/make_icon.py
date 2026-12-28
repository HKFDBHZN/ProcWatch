# -*- coding: utf-8 -*-
import os
from PIL import Image, ImageDraw

def render(size):
    s = size
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    m = max(int(s * 0.04), 1)
    d.ellipse((m, m, s - m, s - m), fill=(24, 48, 120, 255))
    ring = int(s * 0.10)
    d.ellipse((ring, ring, s - ring, s - ring), outline=(90, 150, 255, 255), width=max(int(s*0.10), 2))
    box = (int(s*0.18), int(s*0.18), int(s*0.82), int(s*0.82))
    d.pieslice(box, start=-90, end=45, fill=(90, 170, 255, 255))
    d.pieslice(box, start=45, end=170, fill=(255, 165, 80, 255))
    d.pieslice(box, start=170, end=270, fill=(110, 220, 150, 255))
    cx = cy = s // 2
    r = int(s * 0.13)
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(255, 255, 255, 255))
    return img

sizes = [16, 24, 32, 48, 64, 128, 256]
imgs = [render(s) for s in sizes]
out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "procwatch.ico")
imgs[-1].save(out, format="ICO", sizes=[(s, s) for s in sizes])
print("ico OK", out)
