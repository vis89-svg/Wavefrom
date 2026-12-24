"""Local, rule-based cleanup of dictated text (no AI, no network).

Runs in well under a millisecond and only ever *removes* speech noise or
applies fixes the user listed, so it can't reword what was said:

  - word-fix list ("GOG" -> "Groq"), whole words, any capitalization
  - filler sounds: uh, um, er, hmm ...                         (level light+)
  - "you know" / "like" where they are clearly filler          (level strong)
  - tidy-up: spaces, stray commas, capitals after full stops, "i" -> "I"

`learn_fixes()` compares a dictation with the user's edited version and
proposes new word-fix entries (the "learns from your corrections" feature).
"""
from __future__ import annotations

import difflib
import re

LEVELS = ("off", "light", "strong")

# Pure hesitation sounds: never real words in dictated English.
_SOUNDS = r"(?:u+h+|u+m+|u+h+m+|e+r+m+|h+m+|m+h+m+|a+h+)"
_SOUND_RE = re.compile(rf"(?<![\w'-]),?\s*\b{_SOUNDS}\b[,.]?(?=\s|$)", re.IGNORECASE)

# "you know" is kept when it's part of a real sentence ("do you know",
# "if you know", "you know what", "you know how") and dropped otherwise.
_YK_KEEP_BEFORE = {
    "do", "does", "did", "don't", "doesn't", "didn't", "if", "whether", "as",
    "to", "let", "would", "could", "should", "will", "can", "might", "may",
    "must", "what", "how", "who", "now", "you", "i", "we", "they", "already",
    "probably", "really", "all", "when", "unless",
}
_YK_KEEP_AFTER = {
    "what", "how", "that", "who", "why", "where", "when", "if", "whether",
    "about", "it", "him", "her", "them", "me", "us", "this", "these", "those",
    "everything", "anything", "nothing", "something", "everyone", "anyone",
    "someone", "best", "better", "more", "each", "each other", "my", "his",
    "their", "our", "your", "too", "already", "exactly", "nobody", "everybody",
}
_FILLER_NEIGHBOURS = {"uh", "um", "like", "so", "okay", "well", "yeah"}


def _norm(word: str) -> str:
    return word.lower().strip(".,!?;:\"'()")


def _apply_corrections(text: str, corrections: dict[str, str] | None) -> str:
    for wrong, right in (corrections or {}).items():
        wrong = (wrong or "").strip()
        if not wrong:
            continue
        pat = re.compile(rf"(?<![\w'-]){re.escape(wrong)}(?![\w'-])", re.IGNORECASE)
        text = pat.sub(lambda _m, r=right: r, text)
    return text


def _drop_you_know(words: list[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(words):
        if (i + 1 < len(words) and _norm(words[i]) == "you"
                and _norm(words[i + 1]) == "know"):
            prev = _norm(out[-1]) if out else ""
            nxt = _norm(words[i + 2]) if i + 2 < len(words) else ""
            prev_breaks = not out or out[-1][-1] in ",.!?;:"
            keep = (prev in _YK_KEEP_BEFORE and not prev_breaks) or nxt in _YK_KEEP_AFTER
            if prev in _FILLER_NEIGHBOURS or words[i + 1].endswith(","):
                keep = keep and nxt in _YK_KEEP_AFTER and prev not in _FILLER_NEIGHBOURS
            if not keep and not words[i + 1].rstrip(",").endswith(("?", "!")):
                tail = words[i + 1][len(words[i + 1].rstrip(".!?;:")):]
                if tail and out:          # "..., you know." keeps the full stop
                    out[-1] = out[-1].rstrip(",") + tail
                i += 2
                continue
        out.append(words[i])
        i += 1
    return out


def _drop_filler_like(words: list[str]) -> list[str]:
    """'like' only when it is glued to other filler: "like uh", "so like",
    "like, you know", ", like," -- never "I like it" or "looks like rain"."""
    out: list[str] = []
    for i, w in enumerate(words):
        if _norm(w) == "like":
            prev = _norm(out[-1]) if out else ""
            nxt = _norm(words[i + 1]) if i + 1 < len(words) else ""
            comma_wrapped = (out and out[-1].endswith(",")) and w.endswith(",")
            if (prev in _FILLER_NEIGHBOURS or nxt in {"uh", "um", "you"} and (
                    nxt != "you" or (i + 2 < len(words) and _norm(words[i + 2]) == "know"))
                    or comma_wrapped):
                if w.endswith((".", "?", "!")) and out:
                    out[-1] = out[-1].rstrip(",") + w[-1]
                continue
        out.append(w)
    return out


# Words that are legitimately doubled in normal English ("that that",
# "had had", "what it is is"); every other back-to-back repeat is a stutter.
_DOUBLE_OK = {"that", "had", "is", "do", "very", "really", "no", "bye", "ha",
              "yeah", "so-so", "knock", "tick", "well"}


def _drop_stutters(words: list[str]) -> list[str]:
    out: list[str] = []
    for w in words:
        if (out and _norm(w) == _norm(out[-1]) and _norm(w)
                and _norm(w) not in _DOUBLE_OK and not out[-1][-1] in ".!?"):
            out[-1] = w if out[-1][0].islower() or not w[0].islower() else w[0].upper() + w[1:]
            continue
        out.append(w)
    return out


def _tidy(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s+([,.!?;:])", r"\1", text)          # "word ," -> "word,"
    text = re.sub(r",(\s*,)+", ",", text)                   # ", ," -> ","
    text = re.sub(r",\s*([.!?])", r"\1", text)             # ",." -> "."
    text = re.sub(r"([.!?])\s*,", r"\1", text)             # ". ," -> "."
    text = re.sub(r"^[,;:\s]+", "", text)
    text = re.sub(r"(?<![\w'-])i(?=(?:'[a-z]+)?(?![\w-]))", "I", text)
    # Capital at the start and after sentence ends.
    text = re.sub(r"(^|[.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), text)
    return text


def clean(text: str, level: str = "light",
          corrections: dict[str, str] | None = None) -> str:
    """Rule-based cleanup. Never adds words; only removes filler sounds or
    applies the user's own word-fix list."""
    if not text or not text.strip():
        return text
    out = _apply_corrections(text, corrections)
    if level == "strong":
        # Before the sounds go: "like uh" / "like, you know" are recognised
        # by their neighbours.
        out = " ".join(_drop_you_know(_drop_filler_like(out.split())))
    if level in ("light", "strong"):
        out = _SOUND_RE.sub(" ", out)
        out = " ".join(_drop_stutters(out.split()))
    out = _tidy(out)
    # Safety net: if the rules somehow ate most of a real sentence, keep the
    # original -- an unclean sentence beats a lost one.
    n = len(text.split())
    if n >= 3 and len(out.split()) < n // 3:
        return _tidy(_apply_corrections(text, corrections))
    return out


# ── learning from the user's own corrections ────────────────────────────
_COMMON = {
    "a", "an", "the", "and", "or", "but", "of", "to", "in", "on", "at", "for",
    "is", "it", "be", "was", "are", "i", "you", "we", "they", "he", "she",
    "this", "that", "with", "as", "so", "not", "no", "yes", "do", "did",
    "have", "has", "my", "your", "me", "if", "then", "there", "their",
    "its", "it's", "from", "by", "up", "out", "can", "will", "just",
}


def _words(text: str) -> list[str]:
    return re.findall(r"[\w'+#.-]+", text)


def learn_fixes(before: str, after: str, max_words: int = 3) -> list[tuple[str, str]]:
    """Word swaps the user made when editing `before` into `after`, worth
    remembering: short (<= max_words), not just capitalization/punctuation,
    and not everyday words (learning "the" -> "a" would wreck later text)."""
    a = [w.strip(".") for w in _words(before)]
    b = [w.strip(".") for w in _words(after)]
    fixes: list[tuple[str, str]] = []
    sm = difflib.SequenceMatcher(a=[w.lower() for w in a], b=[w.lower() for w in b],
                                 autojunk=False)
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op != "replace":
            continue
        wrong, right = a[i1:i2], b[j1:j2]
        if not (1 <= len(wrong) <= max_words and 1 <= len(right) <= max_words):
            continue
        w, r = " ".join(wrong), " ".join(right)
        if w.lower() == r.lower():
            continue
        if all(x.lower() in _COMMON for x in wrong):
            continue
        if (w, r) not in fixes:
            fixes.append((w, r))
    return fixes


def clean_fragment(text: str, level: str = "light",
                   corrections: dict[str, str] | None = None) -> str:
    """Rules for a piece typed mid-sentence (live typing): same removals as
    clean(), but no capitalisation, so a piece never gets a capital letter
    in the middle of a sentence. Keeps a leading/trailing space as given."""
    if not text or not text.strip():
        return text
    lead = text[: len(text) - len(text.lstrip())]
    out = _apply_corrections(text, corrections)
    if level == "strong":
        out = " ".join(_drop_you_know(_drop_filler_like(out.split())))
    if level in ("light", "strong"):
        out = _SOUND_RE.sub(" ", out)
        out = " ".join(_drop_stutters(out.split()))
    out = re.sub(r"\s+", " ", out).strip()
    out = re.sub(r"\s+([,.!?;:])", r"\1", out)
    out = re.sub(r",(\s*,)+", ",", out)
    out = re.sub(r"^[,;:\s]+", "", out)
    out = re.sub(r"(?<![\w'-])i(?=(?:'[a-z]+)?(?![\w-]))", "I", out)
    return (lead + out) if out else ""


def format_fixes(corrections: dict[str, str] | None) -> str:
    """Word-fix list as editable text: one "wrong -> right" per line."""
    return "\n".join(f"{w} -> {r}" for w, r in (corrections or {}).items())


def parse_fixes(text: str) -> dict[str, str]:
    """Inverse of format_fixes; accepts "->", "=>", "→" or "=" and skips
    blank/malformed lines."""
    out: dict[str, str] = {}
    for line in (text or "").splitlines():
        parts = re.split(r"\s*(?:->|=>|→|=)\s*", line.strip(), maxsplit=1)
        if len(parts) == 2 and parts[0].strip() and parts[1].strip():
            out[parts[0].strip()] = parts[1].strip()
    return out
