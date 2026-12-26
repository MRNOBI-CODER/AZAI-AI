"""
Selective Premium Unicode Font Engine for AZAI.
Applies Mathematical Bold Serif uppercase (A-Z) + Unicode small-caps lowercase (a-z)
ONLY to headings, section titles, inline buttons, and brand credits.
Preserves commands, URLs, numbers, emojis, and punctuation cleanly.
"""

_UPPER_MAP = {
    chr(ord("A") + i): chr(0x1D400 + i) for i in range(26)
}
_LOWER_MAP = {
    "a": "ᴀ", "b": "ʙ", "c": "ᴄ", "d": "ᴅ", "e": "ᴇ", "f": "ғ",
    "g": "ɢ", "h": "ʜ", "i": "ɪ", "j": "ᴊ", "k": "ᴋ", "l": "ʟ",
    "m": "ᴍ", "n": "ɴ", "o": "ᴏ", "p": "ᴘ", "q": "ǫ", "r": "ʀ",
    "s": "s", "t": "ᴛ", "u": "ᴜ", "v": "ᴠ", "w": "ᴡ", "x": "x",
    "y": "ʏ", "z": "ᴢ",
}


def stylize(text: str) -> str:
    """Stylize a short heading, title, or button label."""
    out = []
    for ch in text:
        if ch in _UPPER_MAP:
            out.append(_UPPER_MAP[ch])
        elif ch in _LOWER_MAP:
            out.append(_LOWER_MAP[ch])
        else:
            out.append(ch)
    return "".join(out)


DIV = "━━━━━━━━━━━━━━━━━━━━━━"
BRAND = stylize("AZAI")
