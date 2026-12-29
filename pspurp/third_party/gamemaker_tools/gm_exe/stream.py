"""Length-checked reader over the untrusted bytes of a game file."""
import io
import struct
import time
import zlib


class FormatError(Exception):
    """The file is not what the format says; the message goes to the user."""


MAX_INFLATED = 256 << 20  # one block
STEP = 1 << 22
RECORD = 16  # what a record weighs against MAX_WEIGHT; a bare number or text weighs 1
MAX_WEIGHT = RECORD << 20
PAUSE = 0.05


class Budget:
    """What one game file may use up in all: bytes unpacked, records read. step() is called every now and then in every
    loop over numbers from the file; what it raises stops the work."""

    def __init__(self, file_size, step=None):
        self.file_size, self.step = file_size, step or (lambda: None)
        self.bytes = min(MAX_INFLATED + 100 * file_size, 1 << 30)  # pictures of one colour pack 1000 to 1, a whole game does not
        self.weight, self.next = MAX_WEIGHT, 0.0

    def tick(self):
        now = time.monotonic()
        if now >= self.next:
            self.next = now + PAUSE
            self.step()

    def unpacked(self, n, what):
        self.bytes -= n
        if self.bytes < 0:
            raise FormatError(f"{what}: the game unpacks to more than such a game can hold")
        self.tick()

    def records(self, n, what, weight=RECORD):
        self.weight -= n * weight
        if self.weight < 0:
            raise FormatError(f"{what}: more of them than a game can hold")
        self.tick()


def inflate(data, limit=MAX_INFLATED, what="block", budget=None, method=zlib):
    """One complete zlib (method=bz2: bzip2) stream of at most `limit` bytes. The only place that unpacks anything."""
    z = zlib.decompressobj() if method is zlib else method.BZ2Decompressor()
    out, size, left = io.BytesIO(), 0, data
    try:
        while not z.eof:
            part = z.decompress(left, min(STEP, limit - size + 1))
            left = z.unconsumed_tail if method is zlib else b""
            size += len(part)
            if size > limit:
                raise FormatError(f"{what}: inflates to more than {limit} bytes")
            if budget:
                budget.unpacked(len(part), what)
            out.write(part)
            if not part and not left and not z.eof:
                raise FormatError(f"{what}: packed data ends too early")
    except (zlib.error, OSError, ValueError) as e:
        raise FormatError(f"{what}: damaged packed data ({e})") from None
    return out.getvalue()


def places(pattern, data, tick=lambda: None, window=1 << 24):
    """Where a pattern of at most 64 bytes begins in the data, looked for in pieces so that it can be stopped."""
    for at in range(0, len(data), window):
        tick()
        for m in pattern.finditer(data, at, min(at + window + 64, len(data))):
            tick()
            if m.start() < at + window:
                yield m.start()


class Reader:
    def __init__(self, data, pos=0, encoding="cp1252", budget=None):
        self.data, self.pos, self.encoding = data, pos, encoding
        self.budget = budget or Budget(len(data))
        self.where = "header"

    def fail(self, message):
        raise FormatError(f"{self.where}: {message} (at byte {self.pos})")

    def take(self, n):
        if n < 0 or n > len(self.data) - self.pos:
            self.fail(f"length {n} runs past the end of the data")
        out = self.data[self.pos:self.pos + n]
        self.pos += n
        return out

    def i32(self):
        return struct.unpack("<i", self.take(4))[0]

    def u32(self):
        return struct.unpack("<I", self.take(4))[0]

    def f64(self):
        return struct.unpack("<d", self.take(8))[0]

    def flag(self):
        return self.i32() != 0

    def ints(self, n):
        return list(struct.unpack(f"<{n}i", self.take(4 * n)))

    def text(self):
        return self.take(self.i32()).decode(self.encoding, "replace")

    def count(self, what, smallest=4, weight=None):
        """A number of records; each needs at least `smallest` bytes of the rest. weight: 1 for bare numbers and texts."""
        n = self.i32()
        if n < 0 or n * smallest > len(self.data) - self.pos:
            self.fail(f"{n} {what} cannot fit in the rest of the data")
        self.budget.records(n, f"{self.where}, {what}", weight or RECORD)
        return n

    def version(self, what, *known):
        v = self.i32()
        if v not in known:
            self.fail(f"{what} has version {v}, expected {' or '.join(map(str, known))}")
        return v

    def blob(self, what, limit=MAX_INFLATED):
        return inflate(self.take(self.i32()), limit, f"{self.where}, {what}", self.budget)

    def inside(self, data):
        """A Reader over a block that was packed in this one: same text, same budget."""
        r = Reader(data, 0, self.encoding, self.budget)
        r.where = self.where
        return r
