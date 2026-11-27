"""
voice_engine.py
Production-grade ElevenLabs Text-to-Speech (TTS) engine for the Solana Bounty Bot.
Synthesizes ultra-low-latency MP3 voice receipts using `eleven_flash_v2_5` and
voice "George" (`JBFqnCBsd6RMkjVDRZzb`) via direct, high-speed REST requests
(zero dependency conflicts with websockets or solana-py) with automatic cache
management and graceful error fallback.
"""

import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from typing import Optional

import requests
from dotenv import load_dotenv

# Load environment variables from .env
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

logger = logging.getLogger("VoiceEngine")

# Directory configuration: align with config.AUDIO_CACHE_DIR when available (cloud-safe)
try:
    from config import AUDIO_CACHE_DIR as _CONFIG_AUDIO_CACHE_DIR
    AUDIO_CACHE_DIR = str(_CONFIG_AUDIO_CACHE_DIR)
except Exception:
    AUDIO_CACHE_DIR = os.path.join(BASE_DIR, "audio_cache")

# Default ElevenLabs Sponsor Track settings
DEFAULT_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "JBFqnCBsd6RMkjVDRZzb").strip()  # "George"
DEFAULT_MODEL_ID = os.getenv("ELEVENLABS_MODEL_ID", "eleven_flash_v2_5").strip()
DEFAULT_OUTPUT_FORMAT = os.getenv("ELEVENLABS_OUTPUT_FORMAT", "mp3_44100_128").strip()

# Maximum age (in seconds) before old cached MP3 files are purged automatically
DEFAULT_CACHE_TTL_SECONDS = 1800  # 30 minutes


class VoiceEngineError(Exception):
    """Custom exception for ElevenLabs voice synthesis failures."""


def _ensure_cache_dir(cache_dir: str = AUDIO_CACHE_DIR) -> str:
    """Create the audio_cache directory if it does not already exist."""
    os.makedirs(cache_dir, exist_ok=True)
    return cache_dir


def _get_api_key(api_key_override: Optional[str] = None) -> Optional[str]:
    """Retrieve the active ElevenLabs API key (per-user override or environment)."""
    override = (api_key_override or "").strip()
    if override and override != "your_elevenlabs_api_key_here":
        return override
    key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    if not key or key == "your_elevenlabs_api_key_here":
        return None
    return key


def _normalize_for_speech(text_summary: str) -> str:
    """
    Clean up symbols, handles, and crypto tickers so `eleven_flash_v2_5`
    pronounces naturally and strictly complies with ElevenLabs Acceptable Use Policy.
    Filters out high-risk financial/phishing phrases that trigger automated moderation.
    """
    cleaned = text_summary.strip()

    # Policy guard: Strip phishing & financial spam trigger phrases
    prohibited_replacements = [
        (r"(?i)\b(?:click\s+(?:the\s+)?(?:checkout\s+)?link\s+to\s+pay)\b", "Details sent to chat"),
        (r"(?i)\b(?:claim\s+your\s+coins?)\b", "receive your tokens"),
        (r"(?i)\b(?:wire\s+money|send\s+cash)\b", "complete payment"),
    ]
    for pattern, repl in prohibited_replacements:
        cleaned = re.sub(pattern, repl, cleaned)

    # Replace '#12' with 'number 12'
    cleaned = re.sub(r"#(\d+)", r"number \1", cleaned)
    # Strip '@' from WhatsApp handles so TTS doesn't say "at helper"
    cleaned = re.sub(r"@([A-Za-z0-9_]+)", r"\1", cleaned)
    # Expand 'SOL' ticker into spoken 'Solana'
    cleaned = re.sub(r"\bSOL\b", "Solana", cleaned)
    # Collapse excessive whitespace
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _sanitize_prefix(prefix: str) -> str:
    """Keep only safe alphanumeric characters, hyphens, and underscores in filenames."""
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", (prefix or "receipt").strip())
    return safe or "receipt"


def cleanup_audio_file(file_path: Optional[str]) -> bool:
    """
    Safely delete a single temporary MP3 file after Selenium uploads it to WhatsApp.
    Returns True if the file was deleted, or False if it did not exist or failed.
    """
    if not file_path or not isinstance(file_path, str):
        return False

    try:
        if os.path.isfile(file_path):
            os.remove(file_path)
            return True
    except OSError as exc:
        logger.warning("Could not delete temporary audio file '%s': %s", file_path, exc)
    return False


def cleanup_old_receipts(
    max_age_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
    cache_dir: str = AUDIO_CACHE_DIR,
) -> int:
    """
    Delete cached `.mp3`, `.ogg`, and `.opus` files older than `max_age_seconds` so disk space
    never fills up during long bot sessions.
    """
    if not os.path.isdir(cache_dir):
        return 0

    now = time.time()
    deleted_count = 0

    try:
        for entry in os.scandir(cache_dir):
            if not entry.is_file():
                continue
            name_lower = entry.name.lower()
            if not (name_lower.endswith(".mp3") or name_lower.endswith(".ogg") or name_lower.endswith(".opus")):
                continue
            try:
                file_age = now - entry.stat().st_mtime
                if file_age >= max_age_seconds:
                    os.remove(entry.path)
                    deleted_count += 1
            except OSError:
                continue
    except OSError as exc:
        logger.warning("Error scanning audio_cache directory for cleanup: %s", exc)

    return deleted_count


def _is_voice_enabled() -> bool:
    """Return True when ElevenLabs voice receipts are enabled via env or config."""
    env_flag = os.getenv("ENABLE_VOICE_RECEIPTS")
    if env_flag is not None and env_flag.strip() != "":
        return env_flag.strip().lower() in ("1", "true", "yes")
    try:
        from config import ENABLE_VOICE_RECEIPTS
        return bool(ENABLE_VOICE_RECEIPTS)
    except Exception:
        return True


def _resolve_ffmpeg_binary() -> Optional[str]:
    """Locate an executable ffmpeg binary on Windows or Linux."""
    if os.path.exists(r"C:\ffmpeg\ffmpeg.exe"):
        return r"C:\ffmpeg\ffmpeg.exe"
    return shutil.which("ffmpeg")


def convert_to_whatsapp_ptt(mp3_path: str) -> str:
    """
    Converts MP3 to WhatsApp native Voice Note (PTT) format:
    OGG container with Opus codec (VoIP profile), 16kHz input, mono channel.
    Returns the path to the .ogg file (or .mp3 if ffmpeg is unavailable or conversion fails).
    """
    ogg_path = mp3_path.rsplit(".", 1)[0] + ".ogg"
    ffmpeg_cmd = _resolve_ffmpeg_binary()
    if not ffmpeg_cmd:
        logger.warning("FFmpeg not found on PATH or C:\\ffmpeg\\ffmpeg.exe; keeping MP3 audio.")
        return mp3_path

    try:
        cmd = [
            ffmpeg_cmd, "-y",
            "-i", mp3_path,
            "-c:a", "libopus",
            "-application", "voip",
            "-b:a", "32k",
            "-ar", "16000",
            "-ac", "1",
            ogg_path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        if res.returncode == 0 and os.path.exists(ogg_path) and os.path.getsize(ogg_path) > 0:
            logger.info("Converted to WhatsApp native Voice Note (Opus/OGG): %s", os.path.basename(ogg_path))
            cleanup_audio_file(mp3_path)
            return ogg_path
        logger.warning(
            "FFmpeg OGG Opus conversion exited with code %s (%s); keeping MP3.",
            res.returncode,
            (res.stderr or "").strip()[:200],
        )
        cleanup_audio_file(ogg_path)
    except Exception as exc:
        logger.warning("FFmpeg conversion to OGG Opus failed, using MP3: %s", exc)
        cleanup_audio_file(ogg_path)

    return mp3_path


def generate_voice_receipt(
    text_summary: str,
    filename_prefix: str = "receipt",
    voice_id: str = DEFAULT_VOICE_ID,
    model_id: str = DEFAULT_MODEL_ID,
    raise_on_error: bool = False,
    enabled_override: Optional[bool] = None,
    api_key_override: Optional[str] = None,
) -> Optional[str]:
    """
    Synthesize a spoken audio receipt using ElevenLabs `eleven_flash_v2_5`,
    convert it to WhatsApp-compatible OGG/Opus (falling back to MP3 if FFmpeg is missing),
    and save it to `audio_cache/`.

    Args:
        text_summary: Spoken confirmation text (e.g., "Bounty #1 confirmed! 0.2 SOL released to @helper.").
        filename_prefix: Prefix for the saved audio filename (e.g., "bounty_1" or "receipt").
        voice_id: ElevenLabs Voice ID (defaults to "George" -> JBFqnCBsd6RMkjVDRZzb).
        model_id: ElevenLabs Model ID (defaults to "eleven_flash_v2_5").
        raise_on_error: If False (default), logs errors and returns None gracefully.
        enabled_override: Optional per-user override; None falls back to env ENABLE_VOICE_RECEIPTS.
        api_key_override: Optional per-user decrypted ElevenLabs API key.

    Returns:
        Full absolute path (`str`) to the generated `.ogg` or `.mp3` file, or `None` if disabled/failed.
    """
    if enabled_override is False:
        logger.debug("Per-user voice receipts disabled; skipping voice synthesis.")
        return None
    if enabled_override is None and not _is_voice_enabled():
        logger.debug("ENABLE_VOICE_RECEIPTS is disabled; skipping voice synthesis.")
        return None

    if not text_summary or not text_summary.strip():
        if raise_on_error:
            raise VoiceEngineError("text_summary cannot be empty.")
        return None

    api_key = _get_api_key(api_key_override=api_key_override)
    if not api_key:
        logger.warning("ELEVENLABS_API_KEY is not configured in .env. Skipping voice synthesis.")
        if raise_on_error:
            raise VoiceEngineError("ELEVENLABS_API_KEY is missing or unconfigured.")
        return None

    # Opportunistically purge stale audio files older than 30 minutes
    cleanup_old_receipts()

    spoken_text = _normalize_for_speech(text_summary)
    safe_prefix = _sanitize_prefix(filename_prefix)
    unique_tag = uuid.uuid4().hex[:6]
    clean_title = safe_prefix.replace("_", " ").title().replace(" ", "_")
    filename = f"Solana_Voice_Receipt_{clean_title}_{unique_tag}.mp3"

    cache_dir = _ensure_cache_dir(AUDIO_CACHE_DIR)
    output_path = os.path.abspath(os.path.join(cache_dir, filename))

    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id or DEFAULT_VOICE_ID}"
    params = {"output_format": DEFAULT_OUTPUT_FORMAT} if DEFAULT_OUTPUT_FORMAT else None
    headers = {
        "xi-api-key": api_key,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }
    payload = {
        "text": spoken_text,
        "model_id": model_id or DEFAULT_MODEL_ID,
        "voice_settings": {
            "stability": 0.5,
            "similarity_boost": 0.75,
        },
    }

    try:
        response = requests.post(url, params=params, json=payload, headers=headers, timeout=15)
        if response.status_code != 200:
            error_detail = response.text[:250]
            logger.error(
                "ElevenLabs API error (status=%s): %s", response.status_code, error_detail
            )
            if raise_on_error:
                raise VoiceEngineError(
                    f"ElevenLabs API returned HTTP {response.status_code}: {error_detail}"
                )
            return None

        with open(output_path, "wb") as f:
            f.write(response.content)

        if os.path.getsize(output_path) == 0:
            cleanup_audio_file(output_path)
            raise VoiceEngineError("ElevenLabs returned an empty audio stream (0 bytes).")

        logger.info("Synthesized ElevenLabs voice receipt: %s (%d bytes)", os.path.basename(output_path), os.path.getsize(output_path))
        # Convert to WhatsApp native voice note (OGG Opus) so it plays cleanly inside WhatsApp
        final_ptt_path = convert_to_whatsapp_ptt(output_path)
        return final_ptt_path

    except Exception as exc:
        cleanup_audio_file(output_path)
        logger.error("Exception during ElevenLabs voice synthesis: %s", exc)
        if raise_on_error:
            raise VoiceEngineError(f"ElevenLabs TTS failed: {exc}") from exc
        return None
