"""Normalization shared by project and document dictionaries."""

import re
import unicodedata
from collections.abc import Iterable


def dictionary_key(word: str) -> str:
    return unicodedata.normalize("NFC", word).replace("\u2019", "'").casefold()


def dictionary_entries(words: Iterable[str]) -> dict[str, str]:
    entries: dict[str, str] = {}
    for word in words:
        word = unicodedata.normalize("NFC", word.strip())
        if not word:
            continue
        if not re.fullmatch(r"[^\W\d_]+(?:['\u2019][^\W\d_]+)*", word):
            raise ValueError(f"Dictionary entry must be a single word: {word!r}")
        entries.setdefault(dictionary_key(word), word)
    return entries
