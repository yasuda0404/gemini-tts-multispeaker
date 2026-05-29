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
from google.genai.errors import APIError


# --- HTTP / retry tuning ---------------------------------------------------
# Long TTS generations can stream for many seconds. Use a generous client
# timeout and automatically retry transient server-side errors.
HTTP_TIMEOUT_MS = 600_000           # 10 minutes
RETRY_STATUS_CODES = {429, 500, 502, 503, 504}
MAX_RETRIES = 3                     # extra attempts after the first failure
RETRY_BASE_DELAY = 5.0              # seconds; backoff: 5, 10, 20, ...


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

# --- Cross-batch consistency defaults --------------------------------------
# `temperature` is fixed at 1.0 (the value used by Google AI Studio's
# generated reference code). Lowering it has been empirically observed to
# cause 504 DEADLINE_EXCEEDED on long generations because near-greedy
# sampling can fail to converge, so it is intentionally NOT overridable
# from the input file.
#
# `seed` is still configurable from the input file via `# Seed`. Fixing the
# seed makes the same input deterministically produce the same audio
# (subject to server-side determinism guarantees), which is the main lever
# for keeping voice timbre / prosody consistent across batches.
FIXED_TEMPERATURE = 1.0
DEFAULT_SEED = 42

# Prepended to the prompt text on every request.
# Each speaker turn is sent as a separate API call; this directive instructs
# the model to match the voice characteristics of all other turns.
CONSISTENCY_DIRECTIVE = (
    "# Production Continuity\n"
    "This audio segment is one turn in a continuous multi-turn production. "
    "Keep each speaker's voice timbre, pitch range, pace, accent, and energy level "
    "identical across all turns — as if recorded in a single uninterrupted session.\n\n"
)

def save_binary_file(file_path: Path, data: bytes) -> None:
    file_path.write_bytes(data)


def parse_input_file(input_path: Path) -> dict:
    """Parse the markdown input file and return model / voices / text."""
    content = input_path.read_text(encoding="utf-8")

    # --- Extract the # Model section (required, both formats) -------------
    model_match = re.search(r"(?m)^#[ \t]+Model[ \t]*$", content)
    if not model_match:
        raise ValueError("Input file is missing the '# Model' section.")

    # Body of `# Model` = text until the next H1 heading (or EOF).
    next_h1 = re.search(r"(?m)^#[ \t]+\S", content[model_match.end():])
    model_body_end = (
        model_match.end() + next_h1.start() if next_h1 else len(content)
    )
    model = content[model_match.end():model_body_end].strip()
    if not model:
        raise ValueError("'# Model' section has no value.")

    # --- Detect input format ----------------------------------------------
    # Format B: one or more `# AUDIO PROFILE: <speaker name>` H1 blocks.
    # Format A (legacy): `# Voice Name` / `# Voice Type` + `# Prompt`.
    audio_profile_re = re.compile(
        r"(?im)^#[ \t]+AUDIO\s+PROFILE[ \t]*:[ \t]*(.+?)[ \t]*$"
    )
    audio_profile_matches = list(audio_profile_re.finditer(content))

    if audio_profile_matches:
        speakers, raw_sections, seed = _parse_format_b(
            content, model_body_end, audio_profile_matches
        )
    else:
        speakers, text, seed = _parse_format_a(content)
        raw_sections = [("", text)]

    speaker_names = [sp["name"] for sp in speakers]
    sections: list[dict] = []
    for label, text in raw_sections:
        # Strip fenced code blocks (```...```) — annotations/production notes
        # not spoken by the TTS model. Format B already strips them from the
        # transcript before rebuilding; this catches stray blocks elsewhere.
        text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        if not text:
            continue
        # Normalize transcript turns so each `<name>: <speech>` is on one line.
        # Format B normalizes per-section inside _parse_format_b; applying again
        # is idempotent. Format A relies on this pass.
        text = _normalize_transcript_turns(text, speaker_names)
        # Prepend a consistency directive so the model treats every batch as
        # part of one continuous production.
        text = CONSISTENCY_DIRECTIVE + text
        sections.append({"label": label, "text": text})

    if not sections:
        raise ValueError(
            "Prompt text is empty after stripping fenced code blocks."
        )

    return {
        "model": model,
        "speakers": speakers,  # list[{"name": str, "voice_name": str}]
        "sections": sections,  # list[{"label": str, "text": str}]
        "seed": seed,
    }


def _parse_format_b(
    content: str,
    model_body_end: int,
    audio_profile_matches: list[re.Match],
) -> tuple[list[dict], list[tuple[str, str]], int]:
    """Parse the AUDIO PROFILE-based format (e.g. input_kasen_ja.md) and
    REBUILD the prompt in the AI Studio reference style that the Gemini TTS
    model is trained on.

    From the input file we extract:
      - per speaker (from each `# AUDIO PROFILE: <name>` H1 block):
          * voice name      (from `## Voice Type` body)
          * description     (first other H2 — typically a quoted role line)
          * director's note (from `## Director's note` body)
      - shared (top-level H1 blocks):
          * scene           (from `# THE SCENE` / `# Scene`)
          * sample context  (from `# SAMPLE CONTEXT` / `# Sample Context`)
          * transcript      (from `## Transcript:` to EOF)

    The transcript is then *normalized* so each speaker turn fits on one
    line — i.e. `Kasumi:\\n化繊...\\n紡糸...` becomes `Kasumi: 化繊... 紡糸...`
    — and the whole thing is reassembled into:

        Read the following transcript based on the audio profile and director's note.

        # Audio Profile
        For Kasumi: <description>
        For Taro:   <description>

        # Director's note
        For Kasumi: <directors note>
        For Taro:   <directors note>

        ## Scene:        ## Sample Context:
        <scene>          <sample context>

        ## Transcript:
        Kasumi: <line>
        Taro:   <line>
        ...

    Why rebuild? When the input keeps `# AUDIO PROFILE: <name>` per-speaker
    blocks with the voice text on a new line, Gemini occasionally fails to
    register secondary speaker switches (e.g. "Taro:") and reads the entire
    transcript as a monologue by the first speaker. Reassembling into the
    proven AI Studio shape eliminates that failure mode.
    """
    speakers: list[dict] = []
    for i, m in enumerate(audio_profile_matches):
        name = m.group(1).strip()
        section_start = m.end()
        section_end = (
            audio_profile_matches[i + 1].start()
            if i + 1 < len(audio_profile_matches)
            else len(content)
        )
        section_text = content[section_start:section_end]

        vt_body = _extract_h2_body(section_text, r"Voice\s+Type")
        if vt_body is None:
            raise ValueError(
                f"'# AUDIO PROFILE: {name}' is missing a '## Voice Type' "
                f"sub-section."
            )
        voice_name = next(
            (ln.strip() for ln in vt_body.splitlines() if ln.strip()),
            "",
        )
        if not voice_name:
            raise ValueError(
                f"'# AUDIO PROFILE: {name}' has an empty '## Voice Type'."
            )

        dn_body = _extract_h2_body(section_text, r"Director.{1,3}s\s+note") or ""
        # Collapse any newlines/extra whitespace so we can put the note on
        # a single "For <name>: ..." line in the reassembled prompt.
        directors_note = " ".join(dn_body.split())

        description = _extract_first_other_h2(
            section_text,
            exclude=("voice type", "director's note", "director s note"),
        ) or ""

        if not any(sp["name"] == name for sp in speakers):
            speakers.append({
                "name": name,
                "voice_name": voice_name,
                "description": description,
                "directors_note": directors_note,
            })

    if len(speakers) < 1:
        raise ValueError(
            "Format B input requires at least one '# AUDIO PROFILE:' section."
        )

    # Shared blocks live in the metadata portion (between `# Model` and the
    # `## Transcript:` heading). Splitting on the transcript boundary first
    # avoids `_extract_h1_body` accidentally swallowing the transcript when
    # there is no H1 between SAMPLE CONTEXT and the transcript.
    after_model = content[model_body_end:]
    transcript_match = re.search(
        r"(?m)^#{1,2}[ \t]+Transcript[ \t]*:?[ \t]*$", after_model
    )
    if not transcript_match:
        raise ValueError(
            "Format B input is missing the '# Transcript:' or '## Transcript:' section."
        )
    metadata_portion = after_model[: transcript_match.start()]
    transcript_raw = after_model[transcript_match.end():].strip()

    scene = (_extract_h1_body(metadata_portion, r"(?:THE\s+)?SCENE") or "").strip()
    sample_context = (
        _extract_h1_body(metadata_portion, r"SAMPLE\s+CONTEXT") or ""
    ).strip()
    # Strip fenced code blocks (annotation/notes) from the transcript only.
    transcript_raw = re.sub(r"```.*?```", "", transcript_raw, flags=re.DOTALL)

    speaker_names = [sp["name"] for sp in speakers]

    # Split transcript into ## sections; ### or deeper are skipped.
    raw_sections = split_transcript_into_sections(transcript_raw)

    # Optional `# Seed` — found in the metadata portion only.
    seed = _extract_optional_seed(content[:audio_profile_matches[0].start()])

    # --- Build per-section prompts (preamble is shared across all sections) --
    preamble_parts: list[str] = [
        "Read the following transcript based on the audio profile and "
        "director's note.\n"
    ]
    profile_lines = [
        f"For {sp['name']}: {sp['description']}"
        for sp in speakers if sp["description"]
    ]
    if profile_lines:
        preamble_parts.append("\n# Audio Profile\n" + "\n".join(profile_lines) + "\n")

    dn_lines = [
        f"For {sp['name']}: {sp['directors_note']}"
        for sp in speakers if sp["directors_note"]
    ]
    if dn_lines:
        preamble_parts.append("\n# Director's note\n" + "\n".join(dn_lines) + "\n")

    if scene:
        preamble_parts.append(f"\n## Scene:\n{scene}\n")
    if sample_context:
        preamble_parts.append(f"\n## Sample Context:\n{sample_context}\n")
    preamble = "".join(preamble_parts)

    # Split the transcript into individual speaker turns — one turn per API
    # call.  Short generations maintain consistent audio quality; cross-turn
    # voice consistency is preserved by the fixed seed, detailed audio
    # profile, and the CONSISTENCY_DIRECTIVE prepended to every request.
    all_turns: list[str] = []
    for _, sec_text in raw_sections:
        normalized = _normalize_transcript_turns(sec_text, speaker_names)
        for line in normalized.splitlines():
            if line.strip():
                all_turns.append(line)

    sections = [
        ("", preamble + f"\n## Transcript:\n{turn}")
        for turn in all_turns
    ]

    return speakers, sections, seed


def _extract_h2_body(section_text: str, name_pattern: str) -> str | None:
    """Find a `## <name_pattern>` H2 heading (case-insensitive, with any
    `: trailing text`) and return the body — everything from the next line
    until the next `#` heading at any depth.

    `[^\\n]*` is used instead of `.*` only as belt-and-braces; `[: \\t]`
    is used (NOT `[:\\s]`) so the heading match cannot accidentally cross
    a newline into the body."""
    m = re.search(
        r"(?im)^##[ \t]+" + name_pattern + r"(?:[: \t][^\n]*)?[ \t]*$",
        section_text,
    )
    if not m:
        return None
    body_start = m.end()
    next_heading = re.search(r"(?m)^#{1,}[ \t]", section_text[body_start:])
    body_end = (
        body_start + next_heading.start()
        if next_heading
        else len(section_text)
    )
    return section_text[body_start:body_end].strip()


def _extract_h1_body(content: str, name_pattern: str) -> str | None:
    """Find a `# <name_pattern>` H1 heading (case-insensitive, with any
    `: trailing text`) and return the body until the next H1 heading."""
    m = re.search(
        r"(?im)^#[ \t]+" + name_pattern + r"(?:[: \t][^\n]*)?[ \t]*$",
        content,
    )
    if not m:
        return None
    body_start = m.end()
    next_h1 = re.search(r"(?m)^#[ \t]+\S", content[body_start:])
    body_end = (
        body_start + next_h1.start() if next_h1 else len(content)
    )
    return content[body_start:body_end].strip()


def _extract_first_other_h2(
    section_text: str, exclude: tuple[str, ...]
) -> str | None:
    """Find the first H2 heading whose title (case-insensitive, with
    punctuation removed) is not in `exclude`. Return the title with any
    surrounding quotes stripped. Used to find a speaker's role description
    like `## "Experienced narrator..."`."""
    def _norm(s: str) -> str:
        return re.sub(r"[^a-z ]", "", s.lower()).strip()

    excluded_norm = {_norm(e) for e in exclude}
    for m in re.finditer(r"(?m)^##[ \t]+(.+?)[ \t]*$", section_text):
        title = m.group(1).strip()
        if _norm(title) in excluded_norm:
            continue
        # Strip surrounding quotes (straight or curly) if any.
        for left, right in (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’")):
            if title.startswith(left) and title.endswith(right) and len(title) >= 2:
                title = title[1:-1].strip()
                break
        return title
    return None


def split_transcript_into_sections(transcript_raw: str) -> list[tuple[str, str]]:
    """Split transcript text by ## (H2) headings into labelled sections.

    Sections headed by ### or deeper (3+ hash signs) are skipped entirely.
    The heading line itself is not included in the section content.

    Returns [(label, content), ...] for ## sections only.
    If no ## sections are found, returns [("", transcript_raw)] so that the
    entire transcript is treated as one unnamed section (backward compatible).
    """
    sections: list[tuple[str, str]] = []
    current_label: str | None = None
    current_lines: list[str] = []
    current_skip = False

    for line in transcript_raw.splitlines():
        m = re.match(r"^(#{2,})[ \t]+(.+?)[ \t]*$", line)
        if m:
            if current_label is not None and not current_skip:
                text = "\n".join(current_lines).strip()
                if text:
                    sections.append((current_label, text))
            hashes = m.group(1)
            current_label = m.group(2).strip()
            current_lines = []
            current_skip = len(hashes) > 2  # ### or deeper → skip
        elif not current_skip:
            current_lines.append(line)

    # Flush last section
    if current_label is not None and not current_skip:
        text = "\n".join(current_lines).strip()
        if text:
            sections.append((current_label, text))

    if not sections:
        stripped = transcript_raw.strip()
        if stripped:
            return [("", stripped)]

    return sections


def _normalize_transcript_turns(text: str, speaker_names: list[str]) -> str:
    """Collapse each speaker's consecutive lines into a single line prefixed
    by `<name>: `. Gemini TTS is trained on the AI Studio reference format
    where each turn is exactly one line — letting the speaker name sit on
    its own line (with the speech beginning on the next line) has been
    observed to cause Gemini to miss secondary speaker switches.

    Before::

        Kasumi:
        line A.
        line B.
        Taro:
        line C.

    After::

        Kasumi: line A. line B.
        Taro: line C.
    """
    if not speaker_names:
        return text
    names_pat = "|".join(re.escape(n) for n in speaker_names)
    speaker_re = re.compile(r"^(" + names_pat + r"):[ \t]*(.*)$")

    out_lines: list[str] = []
    current_speaker: str | None = None
    current_parts: list[str] = []

    def _flush() -> None:
        nonlocal current_speaker, current_parts
        if current_speaker is not None:
            joined = " ".join(p for p in current_parts if p)
            out_lines.append(f"{current_speaker}: {joined}".rstrip())
            current_speaker = None
            current_parts = []

    for line in text.splitlines():
        m = speaker_re.match(line)
        if m:
            _flush()
            current_speaker = m.group(1)
            initial = m.group(2).strip()
            current_parts = [initial] if initial else []
        elif current_speaker is not None:
            stripped = line.strip()
            if stripped:
                current_parts.append(stripped)
            # Blank lines within a turn are absorbed.
        else:
            # Anything before the first speaker turn — preserve verbatim.
            out_lines.append(line)

    _flush()
    return "\n".join(out_lines)


def _parse_format_a(content: str) -> tuple[list[dict], str, int]:
    """Parse the legacy format (input_sample.md style).

    Layout:
        # Model
        # Voice Name (or # Voice Type)
        For Speaker 1: <voice>
        For Speaker 2: <voice>
        # Prompt
        <text...>
    """
    prompt_match = re.search(r"(?m)^#[ \t]+Prompt[ \t]*$", content)
    if not prompt_match:
        raise ValueError(
            "Input file is missing the '# Prompt' section (legacy format) "
            "and has no '# AUDIO PROFILE:' sections either."
        )

    metadata_text = content[: prompt_match.start()]
    text = content[prompt_match.end():].lstrip("\r\n").rstrip()
    if not text:
        raise ValueError("'# Prompt' section is empty.")

    section_pattern = re.compile(r"(?m)^#[ \t]+(.+?)[ \t]*$")
    matches = list(section_pattern.finditer(metadata_text))
    sections: dict[str, str] = {}
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(metadata_text)
        sections[m.group(1).strip()] = metadata_text[start:end].strip()

    voice_body = sections.get("Voice Name") or sections.get("Voice Type")
    if not voice_body:
        raise ValueError(
            "Input file is missing the '# Voice Name' (or '# Voice Type') "
            "section."
        )
    voice_re = re.compile(
        r"For\s+Speaker\s+([12])\s*:\s*(.+?)\s*$", re.MULTILINE
    )
    voices: dict[str, str] = {}
    for m in voice_re.finditer(voice_body):
        voices[m.group(1)] = m.group(2).strip()
    if "1" not in voices or "2" not in voices:
        raise ValueError(
            "Could not find voice names for both Speaker 1 and Speaker 2 "
            "(expected lines like 'For Speaker 1: <voice>')."
        )
    speakers = [
        {"name": "Speaker 1", "voice_name": voices["1"]},
        {"name": "Speaker 2", "voice_name": voices["2"]},
    ]

    seed = _extract_optional_seed_from_sections(sections)
    return speakers, text, seed


def _extract_optional_seed(metadata_text: str) -> int:
    """Look for a `# Seed` H1 section in `metadata_text` and return its
    integer value, or DEFAULT_SEED if missing."""
    seed_match = re.search(r"(?m)^#[ \t]+Seed[ \t]*$", metadata_text)
    if not seed_match:
        return DEFAULT_SEED
    body_start = seed_match.end()
    next_h1 = re.search(r"(?m)^#[ \t]+\S", metadata_text[body_start:])
    body_end = body_start + next_h1.start() if next_h1 else len(metadata_text)
    body = metadata_text[body_start:body_end].strip()
    try:
        return int(body.splitlines()[0])
    except (ValueError, IndexError):
        raise ValueError(f"Invalid '# Seed' value: {body!r}")


def _extract_optional_seed_from_sections(sections: dict[str, str]) -> int:
    """Same as `_extract_optional_seed` but works on the parsed sections
    dict used by the legacy format A parser."""
    body = sections.get("Seed")
    if not body:
        return DEFAULT_SEED
    try:
        return int(body.strip().splitlines()[0])
    except (ValueError, IndexError):
        raise ValueError(f"Invalid '# Seed' value: {body!r}")


def resolve_output_path(stem: str) -> Path:
    """Return an output path that won't overwrite an existing file.

    If `<stem>.wav` already exists, append `_1`, `_2`, ... until a free
    filename is found.
    """
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    candidate = OUTPUT_DIR / f"{stem}.wav"
    if not candidate.exists():
        return candidate
    index = 1
    while True:
        candidate = OUTPUT_DIR / f"{stem}_{index}.wav"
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
    sections = cfg["sections"]
    total_sections = len(sections)

    is_single_speaker = len(cfg["speakers"]) == 1
    api_mode = "Single-Speaker" if is_single_speaker else "Multi-Speakers"

    print(f"[1/5] 入力データの読み込みが完了しました: {input_path.name}")
    print(f"      model={cfg['model']}, ターン数={total_sections}")
    for sp in cfg["speakers"]:
        print(f"      speaker {sp['name']!r} → voice={sp['voice_name']}")
    print(
        f"      consistency: temperature={FIXED_TEMPERATURE} (fixed), "
        f"seed={cfg['seed']}"
    )
    print(f"      API mode: {api_mode}")

    # Use a generous HTTP timeout (TTS generations can stream for many
    # seconds) but still bounded so the script never hangs indefinitely.
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=HTTP_TIMEOUT_MS),
    )

    # Speech config is the same for all sections (depends only on speakers).
    if is_single_speaker:
        sp = cfg["speakers"][0]
        speech_config = types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(
                    voice_name=sp["voice_name"],
                )
            ),
        )
    else:
        speech_config = types.SpeechConfig(
            multi_speaker_voice_config=types.MultiSpeakerVoiceConfig(
                speaker_voice_configs=[
                    types.SpeakerVoiceConfig(
                        speaker=sp["name"],
                        voice_config=types.VoiceConfig(
                            prebuilt_voice_config=types.PrebuiltVoiceConfig(
                                voice_name=sp["voice_name"],
                            )
                        ),
                    )
                    for sp in cfg["speakers"]
                ]
            ),
        )

    generate_content_config = types.GenerateContentConfig(
        # `temperature` is fixed at 1.0 (see FIXED_TEMPERATURE comment).
        # Cross-batch consistency relies on the fixed `seed` and the
        # prepended consistency directive instead.
        temperature=FIXED_TEMPERATURE,
        seed=cfg["seed"],
        response_modalities=["audio"],
        speech_config=speech_config,
    )

    # Per-turn PCM is collected here and concatenated into a single WAV after
    # all turns are processed.
    all_raw_pcm: list[bytes] = []
    common_rate: int | None = None
    common_bits: int | None = None

    for sec_idx, section in enumerate(sections, 1):
        label = section["label"]
        text = section["text"]

        if total_sections > 1:
            print(f"\n--- ターン {sec_idx}/{total_sections} ---")

        contents = [
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=text)],
            ),
        ]

        print(f"[2/5] Gemini TTS APIを呼び出しました [{api_mode}]")
        print(f"      model={cfg['model']}, temperature={FIXED_TEMPERATURE}, seed={cfg['seed']}")
        if is_single_speaker:
            sp = cfg["speakers"][0]
            print(f"      speech_config: voice_config.prebuilt_voice_config.voice_name={sp['voice_name']!r}")
        else:
            for sp in cfg["speakers"]:
                print(f"      speech_config: multi_speaker_voice_config speaker={sp['name']!r}, voice_name={sp['voice_name']!r}")
        print("------ 送信テキスト (ここから) ------")
        print(text)
        print("------ 送信テキスト (ここまで) ------")

        # Stream and concatenate audio chunks so we produce one WAV per section.
        # Wrapped in a retry loop because transient server-side errors (504
        # DEADLINE_EXCEEDED in particular) can happen mid-stream on long
        # generations and are usually resolved by simply trying again.
        audio_chunks: list[bytes] = []
        mime_type: str | None = None
        chunk_count = 0
        text_responses: list[str] = []
        finish_reasons: list[str] = []
        prompt_feedback = None
        last_response = None

        print("[3/5] TTS処理中 (応答待ち)...", flush=True)
        for attempt in range(MAX_RETRIES + 1):
            # Reset accumulators on each attempt — a failed stream may have
            # delivered partial audio that we don't want to mix with the retry.
            audio_chunks = []
            mime_type = None
            chunk_count = 0
            text_responses = []
            finish_reasons = []
            prompt_feedback = None
            last_response = None

            try:
                for chunk in client.models.generate_content_stream(
                    model=cfg["model"],
                    contents=contents,
                    config=generate_content_config,
                ):
                    chunk_count += 1
                    last_response = chunk

                    # Capture prompt feedback (e.g. safety blocks) when present.
                    if getattr(chunk, "prompt_feedback", None) is not None:
                        prompt_feedback = chunk.prompt_feedback

                    # Capture finish_reason for diagnostic purposes.
                    candidates = getattr(chunk, "candidates", None) or []
                    for candidate in candidates:
                        finish_reason = getattr(candidate, "finish_reason", None)
                        if finish_reason is not None:
                            finish_reasons.append(str(finish_reason))

                    if chunk.parts is None:
                        print(f"      chunk {chunk_count}: (no parts)", flush=True)
                        continue

                    part = chunk.parts[0]
                    chunk_audio_bytes = 0
                    if part.inline_data and part.inline_data.data:
                        audio_chunks.append(part.inline_data.data)
                        chunk_audio_bytes = len(part.inline_data.data)
                        if mime_type is None:
                            mime_type = part.inline_data.mime_type
                    else:
                        if text := chunk.text:
                            text_responses.append(text)
                            print(text)

                    print(
                        f"      chunk {chunk_count}: audio={chunk_audio_bytes:,} bytes"
                        + (f", finish_reason={finish_reasons[-1]}" if finish_reasons else ""),
                        flush=True,
                    )
                # Streaming completed without exception → break out of retry loop.
                break

            except APIError as e:
                is_retryable = (
                    getattr(e, "code", None) in RETRY_STATUS_CODES
                    and attempt < MAX_RETRIES
                )
                if is_retryable:
                    wait = RETRY_BASE_DELAY * (2 ** attempt)
                    print(
                        f"      ! APIエラー (code={e.code}) — "
                        f"{wait:.0f}秒後に再試行します "
                        f"(試行 {attempt + 1}/{MAX_RETRIES + 1})",
                        flush=True,
                    )
                    time.sleep(wait)
                    continue
                raise RuntimeError(
                    f"Gemini APIの呼び出し中にエラーが発生しました: "
                    f"{type(e).__name__}: {e}\n"
                    f"  - モデル名 (指定値: {cfg['model']}) / GEMINI_API_KEY / "
                    f"ネットワーク接続を確認してください"
                ) from e
            except Exception as e:
                raise RuntimeError(
                    f"Gemini APIの呼び出し中にエラーが発生しました: "
                    f"{type(e).__name__}: {e}\n"
                    f"  - モデル名 (指定値: {cfg['model']}) / GEMINI_API_KEY / "
                    f"ネットワーク接続を確認してください"
                ) from e

        if not audio_chunks:
            # No audio was returned — assemble a helpful diagnostic message so
            # the user can see *why* the request did not produce audio.
            details: list[str] = []
            details.append(f"受信チャンク数: {chunk_count}")
            if finish_reasons:
                details.append(f"finish_reason: {', '.join(finish_reasons)}")
            if prompt_feedback is not None:
                details.append(f"prompt_feedback: {prompt_feedback}")
            if text_responses:
                joined = "\n".join(text_responses).strip()
                if joined:
                    details.append(f"APIからのテキスト応答:\n{joined}")
            if last_response is not None and not finish_reasons and not text_responses:
                # Fall back to dumping the last raw response for debugging.
                details.append(f"最終レスポンス: {last_response!r}")

            message = (
                "Gemini APIから音声データが返されませんでした。"
                "リクエストがブロックされたか、モデル/パラメータが不正な可能性があります。"
            )
            if details:
                message += "\n" + "\n".join(details)
            raise RuntimeError(message)

        total_bytes = sum(len(c) for c in audio_chunks)
        print(
            f"[4/5] APIからのデータ受信が正常に完了しました "
            f"({len(audio_chunks)} chunks / {total_bytes:,} bytes)"
        )

        raw_pcm = b"".join(audio_chunks)
        src_params = parse_audio_mime_type(mime_type or "")
        src_rate = src_params["rate"]
        src_bits = src_params["bits_per_sample"]
        print(
            f"      音声フォーマット: {src_rate} Hz / {src_bits} bit / mono, "
            f"{len(raw_pcm):,} bytes"
        )
        if common_rate is None:
            common_rate, common_bits = src_rate, src_bits
        all_raw_pcm.append(raw_pcm)

    # Concatenate raw PCM from all turns and wrap in a single WAV container.
    full_pcm = b"".join(all_raw_pcm)
    data_buffer = build_wav(
        full_pcm,
        sample_rate=common_rate or 24000,
        bits_per_sample=common_bits or 16,
        num_channels=1,
    )
    output_path = resolve_output_path(base_name)
    save_binary_file(output_path, data_buffer)
    print(
        f"\n[5/5] WAVファイルの作成が正常に完了しました: {output_path}\n"
        f"      {common_rate} Hz / {common_bits} bit / mono, "
        f"全{total_sections}ターン結合, {len(full_pcm):,} bytes"
    )


def build_wav(
    audio_data: bytes,
    sample_rate: int,
    bits_per_sample: int,
    num_channels: int,
) -> bytes:
    """Build a PCM WAV file (header + data) from raw PCM bytes."""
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
