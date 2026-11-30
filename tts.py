"""Text-to-speech synthesis, no casting/serving dependency."""

import sys
import tempfile
from pathlib import Path

from gtts import gTTS

DEFAULT_PATH = Path(tempfile.gettempdir()) / "cucinacast_announce.mp3"
SILENCE_PATH = Path(__file__).resolve().parent / "assets" / "silence.mp3"


def synthesize(text, lang="en", path=None):
    """Synthesize text to speech and save it as an MP3 at path, returning path."""
    path = path or DEFAULT_PATH
    gTTS(text=text, lang=lang).save(str(path))
    # The Nest Mini fails to decode a clip under a second (error 102). MP3 frames
    # concatenate, and the asset matches gTTS's 24 kHz mono 64 kbps output.
    with open(path, "ab") as out:
        out.write(SILENCE_PATH.read_bytes())
    return path


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(f"Usage: {sys.argv[0]} <text to speak> [output path]")
        sys.exit(1)
    text = sys.argv[1]
    out_path = Path(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_PATH
    synthesize(text, path=out_path)
    print(f"Wrote {out_path}")
