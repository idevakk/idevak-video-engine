"""Optional Gemini AI Studio TTS voiceover generator. See docs/GEMINI_TTS.md."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import mimetypes
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.workspace import (  # noqa: E402
    default_audio_rel,
    pop_project_arg,
    project_json_path,
    resolve_project_dir,
)

DEFAULT_MODEL = "gemini-3.8-flash-tts"
MALE_VOICE = "Sadaltager"
FEMALE_VOICE = "Aoede"
DEFAULT_VOICE = MALE_VOICE
DEFAULT_TEMPERATURE = 1.0
DEFAULT_MAX_CHUNK_CHARS = 700
DEFAULT_HTTP_TIMEOUT_MS = 240000

VOICE_ALIASES = {
    "sadaltager": MALE_VOICE,
    "male": MALE_VOICE,
    "aoede": FEMALE_VOICE,
    "female": FEMALE_VOICE,
}


def parse_audio_mime_type(mime_type: str) -> dict[str, int]:
    """Parse bits per sample and sample rate from an audio MIME type string."""
    bits_per_sample = 16
    rate = 24000

    for raw_param in (mime_type or "").split(";"):
        param = raw_param.strip()
        if param.lower().startswith("rate="):
            try:
                rate = int(param.split("=", 1)[1])
            except (ValueError, IndexError):
                pass
        elif param.lower().startswith("audio/l"):
            try:
                bits_per_sample = int(param[7:])
            except (ValueError, IndexError):
                pass

    return {"bits_per_sample": bits_per_sample, "rate": rate}


def convert_to_wav(audio_data: bytes, mime_type: str) -> bytes:
    """Generate a WAV file header for raw PCM audio data."""
    parameters = parse_audio_mime_type(mime_type)
    bits_per_sample = parameters["bits_per_sample"]
    sample_rate = parameters["rate"]
    num_channels = 1
    data_size = len(audio_data)
    bytes_per_sample = bits_per_sample // 8
    block_align = num_channels * bytes_per_sample
    byte_rate = sample_rate * block_align
    chunk_size = 36 + data_size

    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        chunk_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        num_channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        data_size,
    )
    return header + audio_data


def _detect_aspect_from_project(project_dir: Path) -> str:
    vjson = project_json_path(project_dir, ROOT)
    if vjson.is_file():
        try:
            data = json.loads(vjson.read_text(encoding="utf-8"))
            if str(data.get("aspect", "")).strip() == "9:16":
                return "9:16"
            comp = data.get("composition")
            if isinstance(comp, dict):
                w = comp.get("width")
                h = comp.get("height")
                if isinstance(w, (int, float)) and isinstance(h, (int, float)) and h > w:
                    return "9:16"
        except (OSError, json.JSONDecodeError):
            pass
    return "16:9"


def resolve_voice(voice_arg: str | None, project_dir: Path) -> str:
    """Resolve the Gemini TTS voice persona strictly to Sadaltager (male) or Aoede (female)."""
    if voice_arg is not None and voice_arg.strip():
        key = voice_arg.strip().lower()
        if key in VOICE_ALIASES:
            return VOICE_ALIASES[key]
        raise SystemExit(
            f"Error: Unsupported Gemini TTS voice '{voice_arg}'. "
            f"Only '{MALE_VOICE}' (male) and '{FEMALE_VOICE}' (female) are allowed."
        )
    aspect = _detect_aspect_from_project(project_dir)
    return FEMALE_VOICE if aspect == "9:16" else MALE_VOICE


def _resolve_output_path(project_dir: Path, out_arg: str | None) -> Path:
    if out_arg:
        p = Path(out_arg)
        return p if p.is_absolute() else (project_dir / p)

    vjson = project_json_path(project_dir, ROOT)
    audio_rel = default_audio_rel(project_dir, ROOT)
    if vjson.is_file():
        try:
            data = json.loads(vjson.read_text(encoding="utf-8"))
            if isinstance(data.get("audio"), str) and data["audio"].strip():
                audio_rel = data["audio"].strip()
        except (OSError, json.JSONDecodeError):
            pass

    p = Path(audio_rel)
    return p if p.is_absolute() else (project_dir / p)


def _resolve_script_text(project_dir: Path, script_arg: str | None, text_arg: str | None) -> tuple[str, str]:
    if text_arg is not None:
        cleaned = text_arg.strip()
        if not cleaned:
            raise SystemExit("Error: --text is empty.")
        return cleaned, "<inline --text>"

    if script_arg == "-":
        cleaned = sys.stdin.read().strip()
        if not cleaned:
            raise SystemExit("Error: stdin TTS script is empty.")
        return cleaned, "<stdin>"

    candidates: list[Path] = []
    if script_arg:
        p = Path(script_arg)
        if p.is_absolute() or p.is_file():
            candidates.append(p)
        else:
            candidates.append(project_dir / p)
            candidates.append(ROOT / p)
    else:
        candidates.extend([
            project_dir / "notes" / "phonetic_tts_script.txt",
            project_dir / "notes" / "tts_script.txt",
        ])

    for candidate in candidates:
        if candidate.is_file():
            cleaned = candidate.read_text(encoding="utf-8").strip()
            if not cleaned:
                raise SystemExit(f"Error: TTS script file is empty: {candidate}")
            return cleaned, str(candidate)

    searched = ", ".join(str(c) for c in candidates)
    raise SystemExit(f"Error: TTS script file not found (searched: {searched}).")


def _write_audio_output(out_path: Path, audio_bytes: bytes, mime_type: str) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    base_mime = mime_type.split(";", 1)[0].strip().lower() if mime_type else ""
    is_wav_container = audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE"
    ext = ".wav" if (is_wav_container or base_mime in {"audio/wav", "audio/x-wav"}) else (
        mimetypes.guess_extension(base_mime) if base_mime else None
    )

    # Raw PCM (e.g. audio/L16;rate=24000) has no standard extension in mimetypes.
    if not is_wav_container and (ext is None or base_mime.startswith("audio/l")):
        wav_bytes = convert_to_wav(audio_bytes, mime_type)
        final_path = out_path if out_path.suffix.lower() == ".wav" else out_path.with_suffix(".wav")
        final_path.write_bytes(wav_bytes)
        return final_path

    if ext.lower() == ".wav" and out_path.suffix.lower() == ".wav":
        out_path.write_bytes(audio_bytes)
        return out_path

    if out_path.suffix.lower() == ".wav" and shutil.which("ffmpeg"):
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
            tmp.write(audio_bytes)
            tmp_path = Path(tmp.name)
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(tmp_path), str(out_path)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return out_path
        finally:
            tmp_path.unlink(missing_ok=True)

    final_path = out_path.with_suffix(ext) if out_path.suffix.lower() != ext.lower() else out_path
    final_path.write_bytes(audio_bytes)
    return final_path


def _chunk_script(script_text: str, max_chars: int = DEFAULT_MAX_CHUNK_CHARS) -> list[str]:
    """Split long TTS transcripts at paragraph boundaries so single calls never stall."""
    cleaned = script_text.strip()
    if len(cleaned) <= max_chars:
        return [cleaned] if cleaned else []

    paragraphs = [p.strip() for p in cleaned.split("\n\n") if p.strip()]
    chunks: list[str] = []
    current: list[str] = []
    cur_len = 0

    for para in paragraphs:
        sep = 2 if current else 0
        if current and cur_len + sep + len(para) > max_chars:
            chunks.append("\n\n".join(current))
            current = [para]
            cur_len = len(para)
        else:
            current.append(para)
            cur_len += sep + len(para)

    if current:
        chunks.append("\n\n".join(current))
    return chunks


def _extract_wav_pcm(wav_bytes: bytes) -> tuple[bytes, int, int, int]:
    """Read PCM frames and stream parameters from an in-memory WAV payload."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        return wf.readframes(wf.getnframes()), wf.getnchannels(), wf.getsampwidth(), wf.getframerate()


def _pack_wav(pcm_frames: bytes, channels: int, sampwidth: int, framerate: int) -> bytes:
    """Wrap raw PCM frames in a single canonical WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(framerate)
        wf.writeframes(pcm_frames)
    return buf.getvalue()


def _join_audio_chunks(chunks: list[tuple[bytes, str]]) -> tuple[bytes, str]:
    """Concatenate synthesized TTS audio chunks into a single valid audio payload."""
    if len(chunks) == 1:
        return chunks[0]

    first_mime = (chunks[0][1] or "").lower()
    if first_mime.startswith("audio/wav") or chunks[0][0][:4] == b"RIFF":
        pcm_out = bytearray()
        channels = sampwidth = framerate = 0
        for idx, (chunk_bytes, _) in enumerate(chunks):
            frames, ch, sw, rate = _extract_wav_pcm(chunk_bytes)
            if idx == 0:
                channels, sampwidth, framerate = ch, sw, rate
            elif (ch, sw, rate) != (channels, sampwidth, framerate):
                raise SystemExit(
                    f"Error: Inconsistent WAV stream params across TTS chunks: "
                    f"expected {(channels, sampwidth, framerate)}, got {(ch, sw, rate)}."
                )
            if idx > 0:
                pad_frames = int(framerate * 0.30)
                pcm_out.extend(b"\x00" * (pad_frames * channels * sampwidth))
            pcm_out.extend(frames)
        return _pack_wav(bytes(pcm_out), channels, sampwidth, framerate), "audio/wav"

    pcm_out = bytearray()
    mime_type = chunks[0][1]
    params = parse_audio_mime_type(mime_type)
    for idx, (chunk_bytes, chunk_mime) in enumerate(chunks):
        if idx > 0:
            pad_samples = int(params["rate"] * 0.30)
            pcm_out.extend(b"\x00" * (pad_samples * (params["bits_per_sample"] // 8)))
        pcm_out.extend(chunk_bytes)
        if chunk_mime:
            mime_type = chunk_mime
    return bytes(pcm_out), mime_type


def _collect_response_audio(response: object) -> tuple[bytes, str]:
    """Extract inline audio bytes and MIME type from a non-streaming or streamed chunk."""
    chunk_audio = bytearray()
    mime_type = ""
    candidates = getattr(response, "candidates", None) or []
    if candidates:
        content = getattr(candidates[0], "content", None)
        parts = getattr(content, "parts", None) or []
    else:
        parts = getattr(response, "parts", None) or []

    for part in parts:
        inline_data = getattr(part, "inline_data", None)
        if inline_data and getattr(inline_data, "data", None):
            chunk_audio.extend(inline_data.data)
            mime_type = inline_data.mime_type or mime_type
        elif getattr(part, "text", None):
            print(part.text, flush=True)
    if not parts and getattr(response, "text", None):
        print(response.text, flush=True)
    return bytes(chunk_audio), mime_type


def _is_retryable_transport_error(err_msg: str) -> bool:
    """Return True only for transient socket, timeout, or 5xx transport failures."""
    lower_err = err_msg.lower()
    non_retryable = (
        "429",
        "rate",
        "quota",
        "resource_exhausted",
        "voice",
        "not found",
        "404",
        "invalid",
        "401",
        "403",
        "permission",
        "api_key",
    )
    if any(tok in lower_err for tok in non_retryable):
        return False
    retryable = (
        "10054",
        "connection",
        "reset",
        "timed out",
        "timeout",
        "eof",
        "broken pipe",
        "remote host",
        "500",
        "502",
        "503",
        "504",
        "unavailable",
    )
    return any(tok in lower_err for tok in retryable)


def _chunk_cache_paths(
    cache_dir: Path,
    *,
    model: str,
    voice_name: str,
    temperature: float,
    chunk_text: str,
) -> tuple[Path, Path]:
    key = hashlib.sha256(
        f"{model}\n{voice_name}\n{temperature}\n{chunk_text}".encode("utf-8")
    ).hexdigest()[:24]
    return cache_dir / f"{key}.bin", cache_dir / f"{key}.json"


def generate_voiceover(
    script_text: str,
    out_path: Path,
    *,
    api_key: str,
    model: str = DEFAULT_MODEL,
    voice_name: str = DEFAULT_VOICE,
    temperature: float = DEFAULT_TEMPERATURE,
    cache_dir: Path | None = None,
    max_retries: int = 3,
    retry_base_delay: float = 2.0,
) -> Path:
    """Synthesize voiceover audio from a phonetic TTS script via Gemini TTS."""
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise SystemExit(
            "Missing dependency: google-genai. Install with:\n"
            "  python -m pip install google-genai"
        ) from exc

    def make_client():
        return genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(api_version="v1beta", timeout=DEFAULT_HTTP_TIMEOUT_MS),
        )

    client = make_client()

    chunks = _chunk_script(script_text)
    config = types.GenerateContentConfig(
        temperature=temperature,
        response_modalities=["audio"],
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(
                    voice_name=voice_name,
                )
            )
        ),
    )

    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)

    synthesized: list[tuple[bytes, str]] = []
    for idx, chunk_text in enumerate(chunks, start=1):
        bin_cache = meta_cache = None
        if cache_dir is not None:
            bin_cache, meta_cache = _chunk_cache_paths(
                cache_dir,
                model=model,
                voice_name=voice_name,
                temperature=temperature,
                chunk_text=chunk_text,
            )
            if bin_cache.is_file() and meta_cache.is_file():
                try:
                    cached_meta = json.loads(meta_cache.read_text(encoding="utf-8"))
                    cached_bytes = bin_cache.read_bytes()
                    if cached_bytes:
                        if len(chunks) > 1:
                            print(f"[tts] Using cached chunk {idx}/{len(chunks)} ({len(chunk_text)} chars).", flush=True)
                        synthesized.append((cached_bytes, str(cached_meta.get("mime_type", ""))))
                        continue
                except (OSError, json.JSONDecodeError):
                    pass

        if len(chunks) > 1:
            print(f"[tts] Synthesizing chunk {idx}/{len(chunks)} ({len(chunk_text)} chars)...", flush=True)
        contents = [
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(text=f"## Transcript:\n{chunk_text}"),
                ],
            ),
        ]

        chunk_audio = bytearray()
        mime_type = ""
        last_exc: Exception | None = None
        for attempt in range(1, max_retries + 1):
            chunk_audio = bytearray()
            mime_type = ""
            try:
                if hasattr(client.models, "generate_content"):
                    resp = client.models.generate_content(
                        model=model,
                        contents=contents,
                        config=config,
                    )
                    extracted, mime_type = _collect_response_audio(resp)
                    chunk_audio.extend(extracted)
                else:
                    for chunk in client.models.generate_content_stream(
                        model=model,
                        contents=contents,
                        config=config,
                    ):
                        extracted, chunk_mime = _collect_response_audio(chunk)
                        chunk_audio.extend(extracted)
                        mime_type = chunk_mime or mime_type
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                err_msg = str(exc)
                if attempt < max_retries and _is_retryable_transport_error(err_msg):
                    delay = retry_base_delay * (2 ** (attempt - 1))
                    print(
                        f"[tts] Transient error on chunk {idx}/{len(chunks)} (attempt {attempt}/{max_retries}): "
                        f"{err_msg}. Retrying in {delay:.1f}s...",
                        flush=True,
                    )
                    if delay > 0:
                        time.sleep(delay)
                    client = make_client()
                    continue
                break

        if last_exc is not None:
            err_msg = str(last_exc)
            lower_err = err_msg.lower()
            alt_voice = FEMALE_VOICE if voice_name == MALE_VOICE else MALE_VOICE
            if "429" in lower_err or "rate" in lower_err or "quota" in lower_err or "resource_exhausted" in lower_err:
                raise SystemExit(
                    f"Error: Gemini TTS rate limit or quota hit for model '{model}' with voice '{voice_name}'.\n"
                    f"Details: {err_msg}\n"
                    f"Action needed: Do not switch to an unapproved voice persona. Ask the user how to proceed "
                    f"(e.g., retry after cooldown, use an available Gemini TTS model such as gemini-2.5-flash-preview-tts "
                    f"or gemini-2.5-pro-preview-tts, or supply a recorded voiceover)."
                ) from last_exc
            if "voice" in lower_err or "not found" in lower_err or "404" in lower_err or "invalid" in lower_err:
                raise SystemExit(
                    f"Error: Gemini TTS model '{model}' or voice persona '{voice_name}' is unavailable.\n"
                    f"Details: {err_msg}\n"
                    f"Action needed: Do not randomly pick another voice persona. Ask the user how to proceed "
                    f"(e.g., switch to '{alt_voice}', try an available Gemini TTS model such as gemini-2.5-flash-preview-tts "
                    f"or gemini-2.5-pro-preview-tts, or supply a recorded voiceover)."
                ) from last_exc
            raise SystemExit(
                f"Error: Gemini TTS synthesis failed for model '{model}' with voice '{voice_name}'.\n"
                f"Details: {err_msg}\n"
                f"Action needed: Report this failure to the user and ask how to proceed (do not randomly switch voices)."
            ) from last_exc

        if not chunk_audio:
            raise SystemExit(f"Error: Gemini TTS returned no audio data for chunk {idx}/{len(chunks)}.")
        chunk_bytes = bytes(chunk_audio)
        if bin_cache is not None and meta_cache is not None:
            bin_cache.write_bytes(chunk_bytes)
            meta_cache.write_text(json.dumps({"mime_type": mime_type}), encoding="utf-8")
        synthesized.append((chunk_bytes, mime_type))

    if not synthesized:
        raise SystemExit("Error: Gemini TTS returned no audio data.")

    joined_audio, joined_mime = _join_audio_chunks(synthesized)
    return _write_audio_output(out_path, joined_audio, joined_mime)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Optional Gemini AI Studio TTS voiceover generator for iDevak Video Engine."
    )
    parser.add_argument(
        "script_pos",
        nargs="?",
        help="Optional path to the phonetic TTS script file (or '-' for stdin).",
    )
    parser.add_argument(
        "--script",
        "-s",
        dest="script",
        help="Path to the phonetic TTS script file (or '-' for stdin).",
    )
    parser.add_argument(
        "--text",
        "-t",
        help="Inline phonetic TTS script text.",
    )
    parser.add_argument(
        "--out",
        "-o",
        help="Output audio path (defaults to the project's configured audio path, e.g. voiceover.wav).",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Gemini TTS model (default: {DEFAULT_MODEL}).",
    )
    parser.add_argument(
        "--voice",
        default=None,
        help=(
            f"Voice persona: '{MALE_VOICE}' (male, default for 16:9 landscape) or "
            f"'{FEMALE_VOICE}' (female, default for 9:16 portrait). Aliases: 'male', 'female'."
        ),
    )
    parser.add_argument(
        "--temperature",
        type=float,
        default=DEFAULT_TEMPERATURE,
        help=f"Sampling temperature (default: {DEFAULT_TEMPERATURE}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate script and output path without calling the Gemini API.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    project_spec, rest = pop_project_arg(raw_argv)
    args = build_parser().parse_args(rest)

    project_dir = resolve_project_dir(project_spec)
    voice_name = resolve_voice(args.voice, project_dir)
    script_arg = args.script or args.script_pos
    script_text, script_source = _resolve_script_text(project_dir, script_arg, args.text)
    out_path = _resolve_output_path(project_dir, args.out)

    if args.dry_run:
        print(f"[tts] Dry run OK: project={project_dir}")
        print(f"[tts] Script source: {script_source} ({len(script_text)} chars)")
        print(f"[tts] Output target: {out_path}")
        print(f"[tts] Model={args.model} Voice={voice_name} Temperature={args.temperature}")
        return 0

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print(
            "Error: GEMINI_API_KEY is not set in the environment.\n"
            "Ask the user for GEMINI_API_KEY via private secret input (request_secret) "
            "and do not store it in files or ordinary chat.",
            file=sys.stderr,
        )
        return 1

    saved_path = generate_voiceover(
        script_text,
        out_path,
        api_key=api_key,
        model=args.model,
        voice_name=voice_name,
        temperature=args.temperature,
        cache_dir=project_dir / "build" / "cache" / "tts",
    )
    print(f"[tts] Voiceover saved to: {saved_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
