"""Read the pictures of a client without any image library: PNG in, dots of a colour out."""
import struct
import zlib

SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_SIDE = 4096
COLOURS = {
    "white": lambda r, g, b: r > 185 and g > 185 and b > 185,
    "pale": lambda r, g, b: r > 120 and g > 120 and b > 120,
    "gold": lambda r, g, b: r > 165 and g > 130 and r - b > 80,
    "red": lambda r, g, b: r > 150 and g < 110 and b < 115 and r - g > 75,
    "rose": lambda r, g, b: r > 170 and g < 110 and r - g > 95 and r - b > 75,
    "green": lambda r, g, b: g > 120 and g - r > 50 and g - b > 40,
    "blue": lambda r, g, b: b > 170 and b - r > 90 and 100 < g < b - 40,
    "purple": lambda r, g, b: b > 170 and r > 95 and r - g > 20 and b - r > 45,
    "grey": lambda r, g, b: 70 < r < 125 and 65 < g < 115 and 90 < b < 150 and b > r,
    "navy": lambda r, g, b: 28 <= r <= 80 and g <= 60 and 60 <= b <= 125 and b > r + 15,
    "ember": lambda r, g, b: r > 150 and r - b > 70 and g < 150 and r - g > 45,
    "lilac": lambda r, g, b: b > 120 and r > 100 and abs(r - b) < 70,
}


class Picture:
    def __init__(self, width, height, rows, step):
        self.width, self.height, self.rows, self.step = width, height, rows, step

    def is_a(self, colour, x, y):
        at = x * self.step
        return COLOURS[colour](*self.rows[y][at:at + 3])

    def share(self, colour, left, top, right, bottom):
        """How much of an area has a colour, between 0 and 1. Every second pixel is enough."""
        spots = [(x, y) for y in range(top, bottom, 2) for x in range(left, right, 2)]
        return sum(self.is_a(colour, x, y) for x, y in spots) / len(spots)

    def thumbnail(self, left, top, right, bottom, across, down):
        """The mean colour of each part of an area, one list of red, green and blue after the other."""
        step, found = self.step, []
        for row in range(down):
            lines = self.rows[top + (bottom - top) * row // down:top + (bottom - top) * (row + 1) // down:3]
            for column in range(across):
                start, end = (left + (right - left) * at // across for at in (column, column + 1))
                for part in range(3):
                    values = [value for line in lines for value in line[start * step + part:end * step:3 * step]]
                    found.append(round(sum(values) / len(values)))
        return found

    def dots(self, colour, left, top, width, height):
        """Which pixels have a colour, one number per row. Its highest bit is the leftmost pixel."""
        wanted, step, found = COLOURS[colour], self.step, []
        for row in self.rows[top:top + height]:
            line = row[left * step:(left + width) * step]
            bits = 0
            for r, g, b in zip(line[::step], line[1::step], line[2::step]):
                bits = bits << 1 | wanted(r, g, b)
            found.append(bits)
        return found


def add(row, above):
    """Add two rows byte by byte. As one large number each, because a loop over the bytes is slow."""
    size = len(row)
    low = int.from_bytes(b"\x7f" * size, "big")
    a, b = int.from_bytes(row, "big"), int.from_bytes(above, "big")
    return ((a & low) + (b & low) ^ (a ^ b) & ~low).to_bytes(size, "big")


def decode(data):
    """A PNG as the client writes it: 8 bits per colour with transparency, rows plain or relative to the row above."""
    if not data.startswith(SIGNATURE):
        raise ValueError("Not a PNG")
    at, packed, size = len(SIGNATURE), [], None
    while at + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[at:at + 8])
        body = data[at + 8:at + 8 + length]
        at += length + 12
        if kind == b"IHDR":
            size = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            packed.append(body)
    if size is None or size[2:] != (8, 6, 0, 0, 0) or not 0 < size[0] <= MAX_SIDE or not 0 < size[1] <= MAX_SIDE:
        raise ValueError("Unknown kind of PNG")
    width, height = size[:2]
    line = width * 4
    whole = (line + 1) * height
    unpacker = zlib.decompressobj()
    try:
        flat = unpacker.decompress(b"".join(packed), whole)
    except zlib.error:
        raise ValueError("Damaged PNG") from None
    if len(flat) != whole:
        raise ValueError("Damaged PNG")
    rows, above = [], bytes(line)
    for start in range(0, whole, line + 1):
        how, row = flat[start], flat[start + 1:start + 1 + line]
        if how not in (0, 2):
            raise ValueError("Unknown kind of PNG row")
        above = add(row, above) if how == 2 else row
        rows.append(above)
    return Picture(width, height, rows, 4)
