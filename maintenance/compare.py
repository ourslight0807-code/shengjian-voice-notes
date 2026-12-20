"""Character error rate for one confirmed reference and one independently heard reading.

Count Unicode code points after NFKC, case folding and light punctuation cleanup.
Ignore whitespace and ellipses (three or more adjacent periods after NFKC).
Keep a single period, comma, ideographic comma or colon between digits even when spaced out.
The trial marker 〔听不清〕 disqualifies either input, including partial readings.
Never convert words to numbers, remove repeated words or infer meaning from the score.
"""

import json
import re
from typing import BinaryIO
import unicodedata

MAX_BYTES = 65536
MAX_CHARS = 2048
_PROSE = frozenset("。,、;!?:.\"'“”‘’「」『』《》")


def _unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def read_pair(stream: BinaryIO) -> dict[str, str]:
    """Read a bounded UTF-8 JSON object from stdin. Use compare(**read_pair(stream))."""
    raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("输入超过 64 KiB，请分段比较。")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise ValueError("需要一份有效的 UTF-8 JSON 对象，字段不能重复。") from None
    if (
        not isinstance(data, dict)
        or set(data) != {"reference", "hypothesis"}
        or not all(isinstance(s, str) for s in data.values())
    ):
        raise ValueError("只接受 reference 和 hypothesis 两个文本字段。")
    return data


def _technical(mark, left, right):
    # Keep .env, v1.2, 12:30, 1,000, URLs, != and contractions.
    if mark in ".,、:" and left.isdecimal() and right.isdecimal():
        return True
    if mark == ".":
        return right.isascii() and (right.isalnum() or right in "_/\\")
    if mark in "'’":
        return left.isascii() and right.isascii() and left.isalpha() and right.isalpha()
    if mark == "!":
        prefix = left.isspace() or left in "=(,[!"
        return right == "=" or (prefix and right.isascii() and (right.isalnum() or right in "_("))
    if mark == "?":
        return left.isascii() and left.isalnum() and right.isascii() and right.isalnum()
    return mark == ":" and right in "/\\"


def _normalize(text):
    if not isinstance(text, str) or len(text) > 2 * MAX_CHARS:
        raise ValueError("每段须为不超过 4096 个字符的文本。")
    value = unicodedata.normalize("NFKC", text).casefold()
    value = value.replace("\u200b", "").replace("\ufeff", "")
    value = re.sub(r"\.{3,}", " ", value)
    value = re.sub(r"(?<=\d)\s*([.,、:])\s*(?=\d)", r"\1", value)
    # Spaces at both ends make separator lookups safe even for a single character.
    padded = " " + value + " "
    result = []
    for i, ch in enumerate(value):
        if ch.isspace():
            continue
        if unicodedata.category(ch) in ("Cc", "Cs"):
            raise ValueError("文本含无效的控制字符或代理码位。")
        if ch in _PROSE and not _technical(ch, padded[i], padded[i + 2]):
            continue
        result.append("'" if ch == "’" else ch)
    if len(result) > MAX_CHARS:
        raise ValueError("归一化后每段最多 2048 个字符，请拆成短句。")
    normalized = "".join(result)
    if "〔听不清〕" in normalized:
        raise ValueError("存在听不清的部分，无法可靠计算字错率。请先确认完整原文和听写。")
    return normalized


def compare(reference: str, hypothesis: str) -> dict:
    """Return counts only. CER is edits / reference length and can exceed one."""
    ref = _normalize(reference)
    heard = _normalize(hypothesis)
    if not ref:
        raise ValueError("需要用户确认的非空参考文本，无法仅凭录音计算字错率。")

    # Two rolling rows of (distance, deletions, insertions). Prefer diagonal,
    # then deletion, then insertion on ties to keep the breakdown reproducible.
    prev = [(j, 0, j) for j in range(len(heard) + 1)]
    for i, a in enumerate(ref, 1):
        row = [(i, i, 0)]
        for j, b in enumerate(heard, 1):
            diag, up, left = prev[j - 1], prev[j], row[-1]
            if a == b:
                row.append(diag)
            elif diag[0] <= up[0] and diag[0] <= left[0]:
                row.append((diag[0] + 1, diag[1], diag[2]))
            elif up[0] <= left[0]:
                row.append((up[0] + 1, up[1] + 1, up[2]))
            else:
                row.append((left[0] + 1, left[1], left[2] + 1))
        prev = row
    edits, deletions, insertions = prev[-1]
    return {
        "ok": True,
        "identical": reference == hypothesis,
        "reference_chars": len(ref),
        "hypothesis_chars": len(heard),
        "substitutions": edits - deletions - insertions,
        "deletions": deletions,
        "insertions": insertions,
        "edits": edits,
        "cer": edits / len(ref),
    }
