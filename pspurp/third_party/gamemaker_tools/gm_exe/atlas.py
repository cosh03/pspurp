"""Pictures on 512x512 pages with at most 256 colours each: a quarter of the memory of true colour on the PSP."""
import hashlib
import os
from itertools import islice

from PIL import Image

from .stream import FormatError

PAGE, GAP = 512, 1
MAX_PIXELS = 1 << 28  # different pictures in all; four bytes each
MAX_AREA = 1 << 30  # their pages, which are written one by one


class Page:
    def __init__(self, size=PAGE):
        self.size, self.sky, self.colors, self.items = size, [(0, 0, size)], {(0, 0, 0, 0)}, []

    def place(self, w, h):
        """Skyline packing: lowest, then leftmost spot."""
        best = None
        for i, (x, _, _) in enumerate(self.sky):
            if x + w > self.size:
                break
            y, left, k = 0, w, i
            while left > 0:
                y, left, k = max(y, self.sky[k][1]), left - self.sky[k][2], k + 1
            if y + h <= self.size and (best is None or (y, x) < best[:2]):
                best = (y, x, i)
        if best is None:
            return None
        y, x, i = best
        sky, end = self.sky[:i] + [(x, y + h, w)], x + w
        for sx, sy, sw in self.sky[i:]:
            if sx + sw > end:
                cut = max(sx, end)
                sky.append((cut, sy, sx + sw - cut))
        self.sky = [sky[0]]
        for part in sky[1:]:
            px, py, pw = self.sky[-1]
            if part[1] == py:
                self.sky[-1] = (px, py, pw + part[2])
            else:
                self.sky.append(part)
        return x, y


def power_of_two(n):
    size = 16
    while size < n:
        size *= 2
    return size


class Atlas:
    """add() gives a region [page, x, y, w, h, offset x, offset y, drawn w, drawn h] (compiler: Region).
    largest: longer pictures are stored smaller. PAGE when the player gets these very pages; more when a later step cuts
    them into pieces (a page per such picture then)."""
    OPEN = 6

    def __init__(self, largest=PAGE):
        self.pages, self.known, self.scaled, self.largest = [], {}, [], largest
        self.pixels = self.area = 0

    def add(self, picture, name=""):
        """An RGBA picture; empty borders are cut, equal pictures share their place."""
        box = picture.getchannel("A").getbbox()
        if not box:
            box = (0, 0, 1, 1)
        cut = picture.crop(box)
        full = cut.size
        if max(cut.size) > self.largest - GAP:  # no page takes it: stored smaller, drawn at its size
            k = (self.largest - GAP) / max(cut.size)
            cut = cut.resize((max(1, int(cut.width * k)), max(1, int(cut.height * k))), Image.NEAREST)
            self.scaled.append(f"{name} {full[0]}x{full[1]}")
        # invisible pixels have no colour
        black = Image.new("RGBA", cut.size)
        black.paste(cut, mask=cut.getchannel("A").point(lambda a: 255 if a else 0))
        key = (cut.size, hashlib.sha256(black.tobytes()).digest())
        if key not in self.known:
            self.pixels += (cut.width + GAP) * (cut.height + GAP)
            if self.pixels > MAX_PIXELS:
                raise FormatError("its pictures are larger than such a game can hold")
            self.known[key] = self.put(black)
        page, x, y = self.known[key]
        return [page, x, y, *cut.size, box[0], box[1], *full]

    def put(self, picture):
        w, h = picture.width + GAP, picture.height + GAP
        found = picture.getcolors(255)
        if found is None:  # too many colours for a palette: a true colour page of its own
            self.new_page(power_of_two(max(w, h))).colors = None
            spot = self.pages[-1].place(w, h)
        else:
            colors = {c for _, c in found}
            still_open = list(islice((i for i in reversed(range(len(self.pages))) if self.pages[i].colors is not None), self.OPEN))[::-1]
            for i in sorted(still_open, key=lambda i: len(colors - self.pages[i].colors)):
                if len(self.pages[i].colors | colors) <= 256 and (spot := self.pages[i].place(w, h)):
                    break
            else:
                self.new_page(max(PAGE, power_of_two(max(w, h))))
                i, spot = len(self.pages) - 1, self.pages[-1].place(w, h)
            self.pages[i].colors |= colors
            self.pages[i].items.append((picture, spot))
            return i, *spot
        self.pages[-1].items.append((picture, spot))
        return len(self.pages) - 1, *spot

    def new_page(self, size):
        self.area += size * size
        if self.area > MAX_AREA:
            raise FormatError("its pictures need more texture pages than such a game can hold")
        self.pages.append(Page(size))
        return self.pages[-1]

    def save(self, directory, tick=lambda: None):
        names = []
        for i, page in enumerate(self.pages):
            tick()
            image = Image.new("RGBA", (page.size, page.size))
            for picture, spot in page.items:
                image.paste(picture, spot)
            name = f"page{i:03}.png"
            save_palette(image, page.colors, os.path.join(directory, name))
            names.append(name)
        return names


def save_palette(image, colors, path):
    """8-bit PNG with an exact palette (colors None: true colour)."""
    if colors is None:
        image.save(path)
        return
    order = sorted(colors, key=lambda c: (c != (0, 0, 0, 0), c))
    index = {c: i for i, c in enumerate(order)}
    indexed = Image.new("P", image.size)
    indexed.putdata([index[c] for c in image.getdata()])
    indexed.putpalette([v for c in order for v in c[:3]])
    indexed.save(path, transparency=bytes(c[3] for c in order), optimize=False, bits=8)
