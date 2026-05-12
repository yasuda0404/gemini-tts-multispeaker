# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "google-genai",
#     "python-dotenv",
# ]
# ///
"""Gemini TTS Multispeaker

Usage:
    uv run gemini-tts-multispeaker.py <input_filename>

The input file must be located in the `_input/` folder next to this script.
The generated WAV audio is saved to the `_output/` folder using the same
base name as the input file. If a file with the same name already exists,
`_1`, `_2`, ... is appended to the base name so the existing file is not
overwritten.

Input file format (see `_input/input_sample.md`):

    # Model
    <tts model name>

    # Voice Name           (also accepts `# Voice Type`)
    For Speaker 1: <voice name>
    For Speaker 2: <voice name>

    # Prompt
    <everything from here to EOF is passed to the API as the text content>
"""

import argparse
import itertools
import mimetypes
import os
import re
import struct
import sys
import threading
import time
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types


class Spinner:
    """A minimal, thread-based terminal spinner shown during long operations."""

    FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]

    def __init__(self, message: str, interval: float = 0.1):
        self.message = message
        self.interval = interval
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._enabled = sys.stdout.isatty()

    def __enter__(self) -> "Spinner":
        if self._enabled:
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._spin, daemon=True)
            self._thread.start()
        else:
            print(self.message + " ...", flush=True)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._enabled:
            self._stop_event.set()
            if self._thread is not None:
                self._thread.join()
            # Clear the spinner line.
            sys.stdout.write("\r" + " " * (len(self.message) + 4) + "\r")
            sys.stdout.flush()

    def _spin(self) -> None:
        for frame in itertools.cycle(self.FRAMES):
            if self._stop_event.is_set():
                break
            sys.stdout.write(f"\r{frame} {self.message}")
            sys.stdout.flush()
            time.sleep(self.interval)


SCRIPT_DIR = Path(__file__).resolve().parent
INPUT_DIR = SCRIPT_DIR / "_input"
OUTPUT_DIR = SCRIPT_DIR / "_output"


def save_binary_file(file_path: Path, data: bytes) -> None:
    file_path.write_bytes(data)


def parse_input_file(input_path: Path) -> dict:
    """Parse the markdown input file and return model / voices / text."""
    content = input_path.read_text(encoding="utf-8")

    # `# Prompt` marks the boundary between metadata sections and the text
    # body. Everything after it (to EOF) is passed to the API as `text`.
    prompt_match = re.search(r"(?m)^#[ \t]+Prompt[ \t]*$", content)
    if not prompt_match:
        raise ValueError("Input file is missing the '# Prompt' section.")

    metadata_text = content[: prompt_match.start()]
    text = content[prompt_match.end():].lstrip("\r\n").rstrip()
    if not text:
        raise ValueError("'# Prompt' section is empty.")

    # Strip fenced code blocks (```...```) from the prompt text. These are
    # treated as annotations / production notes (used in the Transcript) and
    # are NOT spoken by the TTS model.
    text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    # Collapse runs of blank lines that result from the removal.
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        raise ValueError(
            "Prompt section is empty after stripping fenced code blocks."
        )

    # Collect top-level (`# ...`) sections from the metadata portion.
    # Sub-headings like `## Scene` are not matched because of the `\s+`
    # requirement after the single `#`.
    section_pattern = re.compile(r"(?m)^#[ \t]+(.+?)[ \t]*$")
    matches = list(section_pattern.finditer(metadata_text))
    sections: dict[str, str] = {}
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(metadata_text)
        sections[m.group(1).strip()] = metadata_text[start:end].strip()

    model = sections.get("Model", "").strip()
    if not model:
        raise ValueError("Input file is missing a non-empty '# Model' section.")

    voice_body = sections.get("Voice Name") or sections.get("Voice Type")
    if not voice_body:
        raise ValueError(
            "Input file is missing the '# Voice Name' (or '# Voice Type') section."
        )

    voice_re = re.compile(r"For\s+Speaker\s+([12])\s*:\s*(.+?)\s*$", re.MULTILINE)
    voices: dict[str, str] = {}
    for m in voice_re.finditer(voice_body):
        voices[m.group(1)] = m.group(2).strip()
    if "1" not in voices or "2" not in voices:
        raise ValueError(
            "Could not find voice names for both Speaker 1 and Speaker 2 "
            "(expected lines like 'For Speaker 1: <voice>')."
        )

    return {
        "model": model,
        "speaker1_voice": voices["1"],
        "speaker2_voice": voices["2"],
        "text": text,
    }


def resolve_output_path(base_name: str) -> Path:
    """Return an output path that won't overwrite an existing file.

    If `<base>.wav` already exists, append `_1`, `_2`, ... until a free
    filename is found.
    """
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    candidate = OUTPUT_DIR / f"{base_name}.wav"
    if not candidate.exists():
        return candidate
    index = 1
    while True:
        candidate = OUTPUT_DIR / f"{base_name}_{index}.wav"
        if not candidate.exists():
            return candidate
        index += 1


def generate(input_filename: str) -> None:
    # Load GEMINI_API_KEY from .env (next to this script).
    load_dotenv(dotenv_path=SCRIPT_DIR / ".env")
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is not set. Define it in the .env file."
        )

    input_path = INPUT_DIR / input_filename
    if not input_path.exists():
        raise FileNotFoundError(f"Input file not found: {input_path}")

    cfg = parse_input_file(input_path)
    base_name = input_path.stem
    print(f"[1/5] 入力データの読み込みが完了しました: {input_path.name}")
    print(
        f"      model={cfg['model']}, "
        f"Speaker 1={cfg['speaker1_voice']}, "
        f"Speaker 2={cfg['speaker2_voice']}"
    )

    client = genai.Client(api_key=api_key)

    contents = [
        types.Content(
            role="user",
            parts=[types.Part.from_text(text=cfg["text"])],
        ),
    ]
    generate_content_config = types.GenerateContentConfig(
        temperature=1,
        response_modalities=["audio"],
        speech_config=types.SpeechConfig(
            multi_speaker_voice_config=types.MultiSpeakerVoiceConfig(
                speaker_voice_configs=[
                    types.SpeakerVoiceConfig(
                        speaker="Speaker 1",
                        voice_config=types.VoiceConfig(
                            prebuilt_voice_config=types.PrebuiltVoiceConfig(
                                voice_name=cfg["speaker1_voice"],
                            )
                        ),
                    ),
                    types.SpeakerVoiceConfig(
                        speaker="Speaker 2",
                        voice_config=types.VoiceConfig(
                            prebuilt_voice_config=types.PrebuiltVoiceConfig(
                                voice_name=cfg["speaker2_voice"],
                            )
                        ),
                    ),
                ]
            ),
        ),
    )

    print("[2/5] Gemini TTS APIを呼び出しました")

    # Stream and concatenate audio chunks so we produce one WAV per run.
    audio_chunks: list[bytes] = []
    mime_type: str | None = None

    with Spinner("[3/5] TTS処理中"):
        for chunk in client.models.generate_content_stream(
            model=cfg["model"],
            contents=contents,
            config=generate_content_config,
        ):
            if chunk.parts is None:
                continue
            part = chunk.parts[0]
            if part.inline_data and part.inline_data.data:
                audio_chunks.append(part.inline_data.data)
                if mime_type is None:
                    mime_type = part.inline_data.mime_type
            else:
                if text := chunk.text:
                    # Print on a fresh line so the spinner is not mangled.
                    sys.stdout.write("\r" + " " * 40 + "\r")
                    print(text)

    if not audio_chunks:
        raise RuntimeError("No audio data was returned from the API.")

    total_bytes = sum(len(c) for c in audio_chunks)
    print(
        f"[4/5] APIからのデータ受信が正常に完了しました "
        f"({len(audio_chunks)} chunks / {total_bytes:,} bytes)"
    )

    data_buffer = b"".join(audio_chunks)
    file_extension = mimetypes.guess_extension(mime_type or "")
    if file_extension is None:
        # Wrap the raw PCM bytes in a WAV container.
        data_buffer = convert_to_wav(data_buffer, mime_type or "")

    output_path = resolve_output_path(base_name)
    save_binary_file(output_path, data_buffer)
    print(f"[5/5] WAVファイルの作成が正常に完了しました: {output_path}")


def convert_to_wav(audio_data: bytes, mime_type: str) -> bytes:
    """Build a WAV file (header + data) from raw PCM bytes."""
    parameters = parse_audio_mime_type(mime_type)
    bits_per_sample = parameters["bits_per_sample"]
    sample_rate = parameters["rate"]
    num_channels = 1
    data_size = len(audio_data)
    bytes_per_sample = bits_per_sample // 8
    block_align = num_channels * bytes_per_sample
    byte_rate = sample_rate * block_align
    chunk_size = 36 + data_size  # 36 bytes for header fields before data chunk size

    # http://soundfile.sapp.org/doc/WaveFormat/
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",          # ChunkID
        chunk_size,       # ChunkSize (total file size - 8 bytes)
        b"WAVE",          # Format
        b"fmt ",          # Subchunk1ID
        16,               # Subchunk1Size (16 for PCM)
        1,                # AudioFormat (1 for PCM)
        num_channels,     # NumChannels
        sample_rate,      # SampleRate
        byte_rate,        # ByteRate
        block_align,      # BlockAlign
        bits_per_sample,  # BitsPerSample
        b"data",          # Subchunk2ID
        data_size,        # Subchunk2Size (size of audio data)
    )
    return header + audio_data


def parse_audio_mime_type(mime_type: str) -> dict[str, int]:
    """Parse bits-per-sample and sample rate from an audio MIME type."""
    bits_per_sample = 16
    rate = 24000

    parts = mime_type.split(";")
    for param in parts:
        param = param.strip()
        if param.lower().startswith("rate="):
            try:
                rate = int(param.split("=", 1)[1])
            except (ValueError, IndexError):
                pass
        elif param.startswith("audio/L"):
            try:
                bits_per_sample = int(param.split("L", 1)[1])
            except (ValueError, IndexError):
                pass

    return {"bits_per_sample": bits_per_sample, "rate": rate}


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate multi-speaker TTS audio using Gemini.",
    )
    parser.add_argument(
        "input_file",
        help="Filename of the input markdown file inside the _input/ folder.",
    )
    args = parser.parse_args()

    try:
        generate(args.input_file)
    except (FileNotFoundError, ValueError, RuntimeError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
