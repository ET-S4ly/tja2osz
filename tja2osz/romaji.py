"""Fill osu!'s romanized metadata fields from Japanese TJA text."""

from __future__ import annotations

from functools import cache
import re
from unicodedata import normalize


JAPANESE = re.compile(r"[\u3005\u3041-\u309f\u30a1-\u30ff\u3400-\u4dbf\u4e00-\u9fff]+")
KATAKANA = re.compile(r"[\u30a1-\u30ff]+")
HAN = re.compile(r"[\u3005\u3400-\u4dbf\u4e00-\u9fff]")


@cache
def dictionary():
    try:
        from pykakasi import kakasi
    except ImportError:
        return None
    return kakasi()


@cache
def romanize(text: str) -> tuple[str, str | None]:
    normalized = normalize("NFKC", text)
    if not JAPANESE.search(normalized):
        return text, None
    engine = dictionary()
    if engine is None:
        return text, "缺少日文罗马化词典 pykakasi，使用原文"

    def convert_run(match: re.Match[str]) -> str:
        pieces = []
        previous = ""
        converted = engine.convert(match[0])
        if "".join(part["orig"] for part in converted) != match[0] or any(
            not part["hepburn"] for part in converted
        ):
            return match[0]
        for part in converted:
            written = part["orig"]
            latin = part["hepburn"]
            word_boundary = previous and (
                (KATAKANA.fullmatch(written) and not KATAKANA.fullmatch(previous))
                or (KATAKANA.fullmatch(previous) and HAN.search(written))
                or written in ("の", "に", "を", "へ", "と", "で", "が", "は")
                or previous in ("の", "に", "を", "へ", "と", "で", "が", "は")
            )
            if word_boundary:
                pieces.append(" ")
            # Separate words when the dictionary exposes a clear boundary.
            pieces.append(latin.capitalize() if not pieces or word_boundary else latin)
            previous = written
        result = "".join(pieces)
        if match.start() and normalized[match.start() - 1].isascii() and normalized[match.start() - 1].isalnum():
            result = " " + result
        if match.end() < len(normalized) and normalized[match.end()].isascii() and normalized[match.end()].isalnum():
            result += " "
        return result

    result = JAPANESE.sub(convert_run, normalized)
    if JAPANESE.search(result):
        return text, "部分汉字缺少词典读音，可用 TITLEEN 或 ARTISTEN 指定，使用原文"
    return result, None
