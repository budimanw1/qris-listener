#!/usr/bin/env python3
"""Tiga konsep logo Listener QRIS (gambar geometris dengan PIL, 1024px)."""
import math
from PIL import Image, ImageDraw

BLUE = (29, 78, 216)       # #1d4ed8
BLUE_D = (23, 58, 168)
WHITE = (255, 255, 255)
S = 1024


def star_points(cx, cy, r_out, r_in, n=8, rot=-90):
    pts = []
    for i in range(n * 2):
        r = r_out if i % 2 == 0 else r_in
        a = math.radians(rot + i * 180 / n)
        pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def rounded(d, box, rad, **kw):
    d.rounded_rectangle(box, radius=rad, **kw)


def concept1():
    """Surya Majapahit + pola QR di tengah."""
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    c = S // 2
    d.polygon(star_points(c, c, 480, 300), fill=BLUE)
    d.ellipse([c - 230, c - 230, c + 230, c + 230], fill=WHITE)
    # pola QR sederhana: tiga kotak penanda sudut + titik data
    def finder(x, y, s=110):
        rounded(d, [x, y, x + s, y + s], 18, fill=BLUE)
        rounded(d, [x + 22, y + 22, x + s - 22, y + s - 22], 10, fill=WHITE)
        rounded(d, [x + 40, y + 40, x + s - 40, y + s - 40], 6, fill=BLUE)
    finder(c - 150, c - 150)
    finder(c + 40, c - 150)
    finder(c - 150, c + 40)
    for (x, y) in [(c + 55, c + 55), (c + 105, c + 55), (c + 55, c + 105), (c + 105, c + 105)]:
        d.rectangle([x, y, x + 30, y + 30], fill=BLUE)
    return img


def concept2():
    """Ikon aplikasi: kotak biru membulat, huruf Q + gelombang dengar."""
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    rounded(d, [40, 40, S - 40, S - 40], 220, fill=BLUE)
    c = S // 2
    # cincin Q
    d.ellipse([c - 240, c - 240, c + 240, c + 240], outline=WHITE, width=95)
    # ekor Q
    d.line([c + 120, c + 150, c + 270, c + 300], fill=WHITE, width=95)
    d.ellipse([c + 222, c + 252, c + 318, c + 348], fill=WHITE)
    # gelombang dengar di kanan atas
    for r in (90, 160):
        d.arc([c + 190 - r, 130 - r + 90, c + 190 + r, 130 + r + 90],
              start=-70, end=40, fill=WHITE, width=42)
    return img


def concept3():
    """Kotak penanda QR besar + busur radar (mendengar)."""
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # kotak penanda QR
    rounded(d, [150, 300, 620, 770], 70, fill=BLUE)
    rounded(d, [235, 385, 535, 685], 45, fill=WHITE)
    rounded(d, [310, 460, 460, 610], 30, fill=BLUE)
    # busur radar dari kanan atas kotak
    cx, cy = 620, 300
    for r in (120, 220, 320):
        d.arc([cx - r, cy - r, cx + r, cy + r], start=-80, end=10,
              fill=BLUE, width=52)
    d.ellipse([cx - 34, cy - 34, cx + 34, cy + 34], fill=BLUE)
    return img


for name, fn in [("logo-1-surya-qr", concept1), ("logo-2-q-listener", concept2),
                 ("logo-3-radar-qr", concept3)]:
    fn().save(f"{name}.png")
    print("ok", name)
