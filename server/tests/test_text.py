from app.text import SpeechChunker, clean_for_speech, clean_transcript, same_word, words


def run_chunker(stream: list[str], **kw) -> list[str]:
    c = SpeechChunker(**kw)
    out = []
    for delta in stream:
        out += c.feed(delta)
    return out + c.flush()


def tokens(text: str, size: int = 3) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)]


def test_first_chunk_is_cut_early_at_clause():
    text = "Lubang hitam itu daerah di luar angkasa, gravitasinya kuat banget sampai cahaya pun nggak bisa kabur. Terbentuk dari bintang besar yang runtuh."
    chunks = run_chunker(tokens(text))
    assert chunks[0] == "Lubang hitam itu daerah di luar angkasa,"
    assert "".join(chunks).replace(" ", "") == text.replace(" ", "")


def test_later_chunks_are_whole_sentences():
    text = "Oke. Pertama siapkan nasi dingin. Lalu tumis bawang. Setelah itu masukkan telur dan aduk. Terakhir tambahkan kecap."
    chunks = run_chunker(tokens(text), first_min=4)
    assert chunks[0] == "Oke."
    for chunk in chunks[1:-1]:
        assert chunk.endswith(".")
        assert len(chunk) >= 20


def test_abbreviation_does_not_split():
    chunks = run_chunker(tokens("Bawa air, payung, jaket, dll. supaya aman di jalan nanti ya."), first_min=200)
    assert chunks == ["Bawa air, payung, jaket, dll. supaya aman di jalan nanti ya."]


def test_run_on_text_is_forced_to_split():
    text = "kata " * 80
    chunks = run_chunker([text])
    assert all(len(c) <= 220 for c in chunks)
    assert sum(len(words(c)) for c in chunks) == 80


def test_clean_for_speech_strips_formatting():
    raw = "## Langkah\n- **Satu**: buka https://example.com 😀\n- Dua & tiga -> selesai"
    assert clean_for_speech(raw) == "Langkah Satu: buka Dua dan tiga , selesai"


def test_clean_transcript_filters_silence_and_hallucinations():
    assert clean_transcript("<kosong>") == ""
    assert clean_transcript("Terima kasih telah menonton.") == ""
    assert clean_transcript("  Halo Jarvis  ") == "Halo Jarvis"


def test_same_word_tolerance():
    assert same_word("nggak", "enggak")
    assert same_word("7", "tujuh")
    assert not same_word("tentu", "lubang")
