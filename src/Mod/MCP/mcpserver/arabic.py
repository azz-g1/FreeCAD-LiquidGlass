# SPDX-License-Identifier: LGPL-2.1-or-later

"""Arabic text for fonts that are drawn letter by letter from left to right.

Draft turns every character into its own outline. Arabic would come out with separate
letters in the wrong order. ``visual`` returns the same text with the joined forms that
Unicode has for each letter, in the order in which they are drawn.
"""

import functools
import re
import unicodedata

_LAM = "\u0644"


@functools.cache
def _tables() -> tuple[dict, dict]:
    """Return the forms of each letter and of lam with alef."""
    letters, ligatures = {}, {}
    for code in [*range(0xFB50, 0xFBFF), *range(0xFE80, 0xFEFD)]:
        kind, _, rest = unicodedata.decomposition(chr(code)).partition(" ")
        if kind not in ("<isolated>", "<final>", "<initial>", "<medial>"):
            continue
        source = "".join(chr(int(item, 16)) for item in rest.split())
        if len(source) == 1:
            letters.setdefault(source, {})[kind[1:-1]] = chr(code)
        elif len(source) == 2 and source[0] == _LAM and code >= 0xFE80:
            ligatures.setdefault(source, {})[kind[1:-1]] = chr(code)
    return letters, ligatures


def is_arabic(text: str) -> bool:
    return any(unicodedata.bidirectional(character) == "AL" for character in text)


def _joined(text: str) -> str:
    letters, ligatures = _tables()
    # Marks above and below the letters would need the tables of the font.
    text = "".join(c for c in unicodedata.normalize("NFC", text) if not unicodedata.combining(c))
    result = []
    joins = False  # the letter before reaches for this one
    index = 0
    while index < len(text):
        character = text[index]
        forms = ligatures.get(text[index : index + 2])
        size = 2 if forms else 1
        forms = forms or letters.get(character)
        if character == "\u0640":  # a line that only makes the word longer
            result.append(character)
            joins = True
        elif not forms:
            result.append(character)
            joins = False
        else:
            following = text[index + size : index + size + 1]
            reaches = "initial" in forms and (
                following == "\u0640" or "final" in letters.get(following, ())
            )
            if joins and "final" in forms:
                kind = "medial" if reaches else "final"
            else:
                kind = "initial" if reaches else "isolated"
            result.append(forms.get(kind, character))
            joins = reaches
        index += size
    return "".join(result)


def visual(text: str) -> str:
    """Return ``text`` as it is drawn from left to right."""
    if not is_arabic(text):
        return text
    # Numbers and words in other letters keep their own order.
    runs = re.split(r"([0-9A-Za-z\u00c0-\u024f\u0660-\u0669][^\u0600-\u065f\u066a-\u06ff]*)", text)
    pieces = []
    for number, run in enumerate(runs):
        if number % 2:
            kept = run.rstrip()
            pieces += [kept, run[len(kept) :]]
        else:
            mirrored = str.maketrans("()[]<>", ")(][><")
            pieces.append(_joined(run)[::-1].translate(mirrored))
    return "".join(reversed(pieces))
