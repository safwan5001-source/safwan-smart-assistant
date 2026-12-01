"""B6: Arabic query expansion for the owner's search. Pure functions: no I/O, no clock, no logging, deterministic.

The engine's search is a plain text match, so a person searching «فاتورة» should also find «الفاتورة», «وفاتورة», «بالفاتورة»: the typed
query is tried first, then at most three more VARIANTS (four in all, the original included).

  light       the query without tashkeel (U+064B..U+065F, U+0670) and tatweel (U+0640), whitespace runs collapsed. Hamza (أ إ آ) and
              alef maqsura (ى) are KEPT: this is how correctly spelled text is written, so prefix variants are built from it.
  normalise   light, plus alef variants أ إ آ ٱ -> ا and ى -> ي: the spelling of text typed without hamza. Words in STOPWORDS (على, في, من,
              إلى, عن… common words that become a different word, or a name, when normalised: على -> علي) keep their spelling.
  variants    1. the original, as typed (control characters out): the engine sees exactly what the owner wrote;
              2. the light form, when it differs (typed with tashkeel);
              3. prefix variants of the light form, one word at a time: the word without a leading prefix (longest of وبال وال بال لل ال و
                 ب ل first; at least 3 letters must remain) and then, unless it already starts with the article, with one added, in the
                 fixed order ال و وال ب بال ل لل. Several words take turns (the first alternative of every word, then the second…);
              4. the LAST slot: the normalised form, when it differs from everything above (hamza-less spelling), so it is never
                 crowded out by prefix variants.
              A word under 3 letters, a word with no Arabic letter and a STOPWORD is never prefixed or stripped. No duplicates; each
              at most 200 characters; at most 4 in all.
"""
from __future__ import annotations

import re

MAX_VARIANTS = 4          # including the original
MIN_WORD = 3              # a word shorter than this is never split or extended
MAX_QUERY = 200           # the engine's limit for q

# Prefixes removed from a word (longest first, so «والكتاب» gives «كتاب» before «الكتاب») and added to a bare word (in this order).
STRIP_PREFIXES = ("وبال", "وال", "بال", "لل", "ال", "و", "ب", "ل")
ADD_PREFIXES = ("ال", "و", "وال", "ب", "بال", "ل", "لل")
# Common function words: never given or stripped of a prefix, and never respelled (على -> علي would search for a person's name).
STOPWORDS = frozenset((
    "على", "إلى", "الى", "في", "من", "عن", "مع", "حتى", "بعد", "قبل", "عند", "بين", "منذ", "لكن", "هذا", "هذه", "ذلك", "تلك", "التي", "الذي",
    "الذين", "كان", "كانت", "ثم", "أن", "إن", "أو", "هل", "قد", "كل", "ليس", "لم", "لن", "إذا", "إذ", "أي", "هو", "هي", "نحن", "أنا",
))
ARTICLE_STARTS = ("ال", "وال", "بال", "وبال", "لل")  # a word that already carries the article is not given another prefix

_ALEF = str.maketrans({"\u0623": "\u0627", "\u0625": "\u0627", "\u0622": "\u0627", "\u0671": "\u0627", "\u0649": "\u064a"})  # أ إ آ ٱ -> ا, ى -> ي
_MARKS = re.compile("[\u064b-\u065f\u0670\u0640]")  # tashkeel U+064B..U+065F, superscript alef U+0670, tatweel U+0640
_SPACES = re.compile(r"\s+")
_ARABIC = re.compile("[\u0621-\u063f\u0641-\u064a\u0671-\u06d3]")  # letters, not the tatweel U+0640


def clean(text: str) -> str:
    """The query as the API sends it: control characters become spaces, edges trimmed (the original, not normalised)."""
    return "".join(ch if ch >= " " and ch != "\x7f" else " " for ch in text).strip()


def _is_stop(word: str) -> bool:
    """A common function word, alone or with a joining و/ف in front («وعلى» = «و» + «على»): left exactly as written."""
    return word in STOPWORDS or (len(word) > 1 and word[0] in "وف" and word[1:] in STOPWORDS)


def light(text: str) -> str:
    """Tashkeel and tatweel out, whitespace collapsed; hamza and alef maqsura untouched."""
    return _SPACES.sub(" ", _MARKS.sub("", text)).strip()


def normalize(text: str) -> str:
    """The hamza-less spelling: light + أ إ آ ٱ -> ا, ى -> ي, except in STOPWORDS (which keep their spelling)."""
    return " ".join(w if _is_stop(w) else w.translate(_ALEF) for w in light(text).split(" "))


def _is_arabic_word(word: str) -> bool:
    return len(word) >= MIN_WORD and not _is_stop(word) and _ARABIC.search(word) is not None


def word_alternatives(word: str) -> list[str]:
    """The other forms of ONE word (light spelling), in the fixed order: without a prefix first, then with one added. [] for a word that is
    too short, a stopword or not Arabic. A prefix is only stripped when at least MIN_WORD letters remain."""
    if not _is_arabic_word(word):
        return []
    out: list[str] = []
    for p in STRIP_PREFIXES:
        if word.startswith(p) and len(word) - len(p) >= MIN_WORD and word[len(p):] not in out:
            out.append(word[len(p):])
    if not word.startswith(ARTICLE_STARTS):
        for p in ADD_PREFIXES:
            if p + word not in out:
                out.append(p + word)
    return out


def variants(query: str, limit: int = MAX_VARIANTS) -> list[str]:
    """The queries to try, in order, the original first. Always at least the original (when it is not empty); never more than `limit`."""
    original = clean(query)
    if not original or limit < 1:
        return []
    out = [original[:MAX_QUERY]]
    lite = light(original)
    if lite and lite not in out and len(lite) <= MAX_QUERY and len(out) < limit:
        out.append(lite)
    fallback = normalize(original)
    reserve = 1 if fallback and fallback not in out and fallback != lite and len(fallback) <= MAX_QUERY else 0
    words = lite.split(" ") if lite else []
    alts = [word_alternatives(w) for w in words]
    for k in range(max((len(a) for a in alts), default=0)):
        for i, a in enumerate(alts):
            if len(out) >= limit - reserve:
                break
            if k < len(a):
                v = " ".join([*words[:i], a[k], *words[i + 1:]])
                if v not in out and len(v) <= MAX_QUERY:
                    out.append(v)
    if reserve and fallback not in out and len(out) < limit:
        out.append(fallback)
    return out
