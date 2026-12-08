"""Text helpers: make LLM output speakable and split it into TTS chunks."""

from __future__ import annotations

import re
import unicodedata

# ---------------------------------------------------------------- cleaning

_EMOJI = re.compile(
    "["
    "\U0001f000-\U0001faff"  # pictographs, emoticons, transport, symbols
    "\U00002600-\U000027bf"  # misc symbols, dingbats
    "\U0001f1e6-\U0001f1ff"  # flags
    "‍️"
    "]+"
)
_URL = re.compile(r"https?://\S+|www\.\S+")
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_LIST_MARK = re.compile(r"(?m)^\s*(?:[-*•]|\d+[.)])\s+")
_HEADING = re.compile(r"(?m)^\s*#{1,6}\s*")


def clean_for_speech(text: str) -> str:
    """Strip formatting a TTS engine would read out loud or stumble on."""
    text = _MD_LINK.sub(r"\1", text)
    text = _URL.sub("", text)
    text = _HEADING.sub("", text)
    text = _LIST_MARK.sub("", text)
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = re.sub(r"(?<!\w)[*_](?=\S)|(?<=\S)[*_](?!\w)", "", text)
    text = _EMOJI.sub("", text)
    text = text.replace("&", " dan ").replace("->", ", ").replace("=>", ", ")
    text = re.sub(r"\s*\n+\s*", " ", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


# ---------------------------------------------------------------- chunking

_ABBREV = {"dll", "dsb", "dst", "dr", "drs", "ir", "prof", "no", "tgl", "jl", "kab", "kec", "sdr", "bpk", "ibu", "pt", "cv", "mr", "mrs", "ms", "vs", "etc"}
_SENTENCE_END = re.compile(r"[.!?…]+[\"')\]]*(?=\s|$)")
_CLAUSE_END = re.compile(r"[,;:—–]+(?=\s)")


class SpeechChunker:
    """Accumulate streamed LLM text and emit chunks that sound good spoken alone.

    The first chunk is cut early (first clause/sentence of >= first_min chars)
    so audio starts quickly; later chunks are whole sentences of >= min_chars,
    which keeps intonation natural.
    """

    def __init__(self, first_min: int = 24, min_chars: int = 60, max_chars: int = 220):
        self.buf = ""
        self.first_min = first_min
        self.min_chars = min_chars
        self.max_chars = max_chars
        self.emitted = 0

    def _cut_point(self) -> int | None:
        need = self.first_min if self.emitted == 0 else self.min_chars
        last_ok = None
        for m in _SENTENCE_END.finditer(self.buf):
            end = m.end()
            word = re.findall(r"(\w+)\W*$", self.buf[: m.start() + 1])
            if word and word[-1].lower() in _ABBREV:
                continue
            if end >= need:
                return end
            last_ok = end
        if self.emitted == 0:
            for m in _CLAUSE_END.finditer(self.buf):
                if m.end() >= self.first_min:
                    return m.end()
        if len(self.buf) > self.max_chars:
            # Run-on text: cut at the last clause boundary or space.
            window = self.buf[: self.max_chars]
            marks = list(_CLAUSE_END.finditer(window))
            if marks:
                return marks[-1].end()
            if last_ok:
                return last_ok
            space = window.rfind(" ")
            return space if space > 0 else self.max_chars
        return None

    def feed(self, delta: str) -> list[str]:
        self.buf += delta
        out: list[str] = []
        while (cut := self._cut_point()) is not None:
            chunk, self.buf = self.buf[:cut], self.buf[cut:]
            chunk = clean_for_speech(chunk)
            if chunk and re.search(r"\w", chunk):
                out.append(chunk)
                self.emitted += 1
        return out

    def flush(self) -> list[str]:
        chunk, self.buf = clean_for_speech(self.buf), ""
        if chunk and re.search(r"\w", chunk):
            self.emitted += 1
            return [chunk]
        return []


# ---------------------------------------------------------------- comparing

def words(text: str) -> list[str]:
    text = unicodedata.normalize("NFKC", text).lower()
    return re.findall(r"\w+", text)


def same_word(a: str, b: str) -> bool:
    if a == b:
        return True
    if a.isdigit() or b.isdigit():
        return True  # "7" vs "tujuh": don't judge numbers
    # tolerate spelling variants: nggak/enggak/gak, aja/saja
    return len(a) > 3 and len(b) > 3 and (a.startswith(b[:4]) or b.startswith(a[:4]) or a[-4:] == b[-4:])


# ---------------------------------------------------------------- STT output

_HALLUCINATIONS = {
    "kosong",
    "terima kasih",
    "terima kasih telah menonton",
    "terima kasih sudah menonton",
    "sampai jumpa",
    "thank you",
    "thanks for watching",
    "thank you for watching",
    "you",
    "subtitle",
    "music",
    "musik",
}


def clean_transcript(text: str | None) -> str:
    text = (text or "").strip().strip('"').strip()
    if not text or "<kosong>" in text.lower():
        return ""
    if " ".join(words(text)) in _HALLUCINATIONS:
        return ""
    return text
