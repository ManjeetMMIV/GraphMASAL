import os

import edge_tts

DEFAULT_VOICE = "en-IN-NeerjaNeural"


class TTSError(RuntimeError):
    """The speech service did not return audio."""


async def generate_audio_file(text: str, output_path: str, voice: str = DEFAULT_VOICE) -> str:
    """
    Generates an MP3 file using edge-tts asynchronously.

    edge-tts talks to Microsoft's online Edge read-aloud service, which periodically rejects old client
    versions with HTTP 403: if audio starts failing, upgrade edge-tts first. On failure no partial file
    is left behind.
    """
    if not text or not text.strip():
        raise TTSError("No text to speak.")
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)

    try:
        await edge_tts.Communicate(text, voice).save(output_path)
    except Exception as exc:
        _remove_quietly(output_path)
        raise TTSError(f"Text-to-speech failed ({type(exc).__name__}: {exc}). "
                       "The speech service may have rejected this edge-tts version; try upgrading it.") from exc

    if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
        _remove_quietly(output_path)
        raise TTSError("Text-to-speech returned no audio.")
    return output_path


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass
