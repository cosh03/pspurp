"""OptimizedTranslation (4.x) / PHashTranslation (3.x): Godot's compiled CSV translation. It holds hashes of the keys, not the
keys, so a project recovered from an export has "<!MissingKey:..>" rows in its CSV. The runtime looks such messages up by hash
(translation.lua, gdn.tr_hash). Format: core/string/optimized_translation.{h,cpp}, thirdparty/misc/smaz.c."""
from . import binres

MISSING = "<!MissingKey:"      # GDRE's CSV key for a message whose key it could not guess

# smaz's code book (BSD, Salvatore Sanfilippo): code 0..253 -> text
_BOOK = [
    ' ', 'the', 'e', 't', 'a', 'of', 'o', 'and', 'i', 'n', 's', 'e ', 'r', ' th', ' t', 'in', 'he', 'th', 'h', 'he ',
    'to', '\r\n', 'l', 's ', 'd', ' a', 'an', 'er', 'c', ' o', 'd ', 'on', ' of', 're', 'of ', 't ', ', ', 'is', 'u',
    'at', '   ', 'n ', 'or', 'which', 'f', 'm', 'as', 'it', 'that', '\n', 'was', 'en', '  ', ' w', 'es', ' an', ' i',
    '\r', 'f ', 'g', 'p', 'nd', ' s', 'nd ', 'ed ', 'w', 'ed', 'http://', 'for', 'te', 'ing', 'y ', 'The', ' c', 'ti',
    'r ', 'his', 'st', ' in', 'ar', 'nt', ',', ' to', 'y', 'ng', ' h', 'with', 'le', 'al', 'to ', 'b', 'ou', 'be',
    'were', ' b', 'se', 'o ', 'ent', 'ha', 'ng ', 'their', '"', 'hi', 'from', ' f', 'in ', 'de', 'ion', 'me', 'v',
    '.', 've', 'all', 're ', 'ri', 'ro', 'is ', 'co', 'f t', 'are', 'ea', '. ', 'her', ' m', 'er ', ' p', 'es ', 'by',
    'they', 'di', 'ra', 'ic', 'not', 's, ', 'd t', 'at ', 'ce', 'la', 'h ', 'ne', 'as ', 'tio', 'on ', 'n t', 'io',
    'we', ' a ', 'om', ', a', 's o', 'ur', 'li', 'll', 'ch', 'had', 'this', 'e t', 'g ', 'e\r\n', ' wh', 'ere', ' co',
    'e o', 'a ', 'us', ' d', 'ss', '\n\r\n', '\r\n\r', '="', ' be', ' e', 's a', 'ma', 'one', 't t', 'or ', 'but',
    'el', 'so', 'l ', 'e s', 's,', 'no', 'ter', ' wa', 'iv', 'ho', 'e a', ' r', 'hat', 's t', 'ns', 'ch ', 'wh', 'tr',
    'ut', '/', 'have', 'ly ', 'ta', ' ha', ' on', 'tha', '-', ' l', 'ati', 'en ', 'pe', ' re', 'there', 'ass', 'si',
    ' fo', 'wa', 'ec', 'our', 'who', 'its', 'z', 'fo', 'rs', '>', 'ot', 'un', '<', 'im', 'th ', 'nc', 'ate', '><',
    'ver', 'ad', ' we', 'ly', 'ee', ' n', 'id', ' cl', 'ac', 'il', '</', 'rt', ' wi', 'div', 'e, ', ' it', 'whi',
    ' ma', 'ge', 'x', 'e c', 'men', '.com',
]


def _smaz(b):
    out, i = bytearray(), 0
    while i < len(b):
        c = b[i]
        if c == 254:
            out += b[i + 1:i + 2]
            i += 2
        elif c == 255:
            n = b[i + 1] + 1
            out += b[i + 2:i + 2 + n]
            i += 2 + n
        else:
            out += _BOOK[c].encode("latin-1")
            i += 1
    return bytes(out)


def key_hash(d, key):
    d = d or 0x1000193
    for c in key.encode("utf-8"):
        d = (d * 0x1000193 & 0xFFFFFFFF) ^ (c if c < 128 else c | 0xFFFFFF00)      # char is signed
    return d


def read(raw):
    """-> (locale, hash table size, {slot: (func, {key hash: text})})"""
    sec = [s for s in binres.read(raw) if s.tag == "resource"][-1]
    p = dict(sec.props)
    ht, bt, st = (list(getattr(p.get(k), "values", p.get(k)) or []) for k in ("hash_table", "bucket_table", "strings"))
    st = bytes(x & 255 for x in st)
    out = {}
    for slot, at in enumerate(ht):
        if at & 0xFFFFFFFF == 0xFFFFFFFF:
            continue
        size, func = bt[at], bt[at + 1] & 0xFFFFFFFF
        m = {}
        for k in range(size):
            key, off, comp, full = (x & 0xFFFFFFFF for x in bt[at + 2 + k * 4:at + 6 + k * 4])
            s = st[off:off + comp]
            m[key] = (s if comp == full else _smaz(s)).split(b"\0", 1)[0].decode("utf-8", "replace")
        out[slot] = (func, m)
    return str(p.get("locale") or "en"), len(ht), out


def without(table, keys):
    """The entries of read() that none of the known keys reaches, as the runtime's "hashed" table; None when there are none."""
    _loc, size, slots = table
    known = set()
    for k in keys:
        s = key_hash(0, k) % size if size else 0
        if s in slots:
            known.add((s, key_hash(slots[s][0], k)))
    out = {}
    for s, (func, m) in slots.items():
        left = {"%08x" % h: t for h, t in m.items() if (s, h) not in known and t}
        if left:
            out[s] = {"f": "%08x" % func, "m": left}
    return {"size": size, "b": out} if out else None
