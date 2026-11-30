import tts


class _FakeGTTS:
    saved = []

    def __init__(self, text, lang):
        self.text = text
        self.lang = lang

    def save(self, path):
        _FakeGTTS.saved.append((self.text, self.lang, path))
        with open(path, "wb") as out:
            out.write(b"speech")


def test_synthesize_passes_text_and_lang_and_returns_path(monkeypatch, tmp_path):
    _FakeGTTS.saved = []
    monkeypatch.setattr(tts, "gTTS", _FakeGTTS)
    path = tmp_path / "out.mp3"

    result = tts.synthesize("hello there", lang="en", path=path)

    assert result == path
    assert _FakeGTTS.saved == [("hello there", "en", str(path))]


def test_synthesize_defaults_to_default_path(monkeypatch, tmp_path):
    _FakeGTTS.saved = []
    monkeypatch.setattr(tts, "gTTS", _FakeGTTS)
    monkeypatch.setattr(tts, "DEFAULT_PATH", tmp_path / "default.mp3")

    result = tts.synthesize("hi")

    assert result == tmp_path / "default.mp3"
    assert _FakeGTTS.saved[0][1] == "en"


def test_synthesize_pads_speech_with_trailing_silence(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "gTTS", _FakeGTTS)
    path = tmp_path / "out.mp3"

    tts.synthesize("ciao", lang="it", path=path)

    assert path.read_bytes() == b"speech" + tts.SILENCE_PATH.read_bytes()
