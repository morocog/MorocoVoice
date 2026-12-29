"""In-memory Cloud Speech-to-Text connector using Groq whisper-large-v3.

Delivers Wispr Flow parity with sub-500ms transcription latency via in-memory WAV buffers.
"""

from __future__ import annotations

import struct
import time

import numpy as np
from groq import Groq

from app.contracts import AudioEngineType, InferenceError, TranscriptionResult
from app.logging_setup import get_logger

logger = get_logger("stt_cloud")

# Thresholds for filtering Whisper hallucinated segments from verbose_json metadata
NO_SPEECH_HARD_THRESHOLD = 0.85
NO_SPEECH_COMBINED_THRESHOLD = 0.65
AVG_LOGPROB_COMBINED_THRESHOLD = -0.80
AVG_LOGPROB_HARD_THRESHOLD = -1.35
COMPRESSION_RATIO_THRESHOLD = 2.40


def _segment_field(seg: object, key: str, default: object = None) -> object:
    """Read a field from a Whisper segment returned as either a dict or an object."""
    if isinstance(seg, dict):
        return seg.get(key, default)
    return getattr(seg, key, default)


def filter_whisper_segments(
    segments: list[object] | None,
    fallback_text: str,
) -> tuple[str, float | None, float | None, int]:
    """Filter low-confidence / silent hallucinated segments from Whisper verbose_json.

    Returns ``(clean_text, max_no_speech_prob, min_avg_logprob, suppressed_count)``.
    """
    if not segments:
        return fallback_text.strip(), None, None, 0

    kept_texts: list[str] = []
    suppressed = 0
    no_speech_probs: list[float] = []
    avg_logprobs: list[float] = []

    for seg in segments:
        seg_text = str(_segment_field(seg, "text", "") or "").strip()
        if not seg_text:
            continue

        raw_nsp = _segment_field(seg, "no_speech_prob", None)
        raw_alp = _segment_field(seg, "avg_logprob", None)
        raw_cr = _segment_field(seg, "compression_ratio", None)

        nsp = float(raw_nsp) if raw_nsp is not None else 0.0
        alp = float(raw_alp) if raw_alp is not None else 0.0
        cr = float(raw_cr) if raw_cr is not None else 1.0

        if raw_nsp is not None:
            no_speech_probs.append(nsp)
        if raw_alp is not None:
            avg_logprobs.append(alp)

        is_hallucinated_seg = (
            (raw_nsp is not None and nsp >= NO_SPEECH_HARD_THRESHOLD)
            or (
                raw_nsp is not None
                and raw_alp is not None
                and nsp >= NO_SPEECH_COMBINED_THRESHOLD
                and alp <= AVG_LOGPROB_COMBINED_THRESHOLD
            )
            or (raw_alp is not None and alp <= AVG_LOGPROB_HARD_THRESHOLD)
            or (raw_cr is not None and cr >= COMPRESSION_RATIO_THRESHOLD)
        )

        if is_hallucinated_seg:
            suppressed += 1
            logger.info(
                "Suppressed low-confidence Whisper segment (no_speech_prob=%.2f, avg_logprob=%.2f, cr=%.2f).",
                nsp,
                alp,
                cr,
            )
            continue

        kept_texts.append(seg_text)

    clean_text = " ".join(kept_texts).strip()
    max_nsp = max(no_speech_probs) if no_speech_probs else None
    min_alp = min(avg_logprobs) if avg_logprobs else None
    return clean_text, max_nsp, min_alp, suppressed


def numpy_to_wav_bytes(audio_data: np.ndarray, sample_rate: int = 16000) -> bytes:
    """Encode 1D float32 numpy audio array into an in-memory 16-bit PCM WAV byte buffer."""
    if audio_data.ndim > 1:
        audio_data = audio_data.squeeze()

    # Clip and scale float32 (-1.0 to 1.0) to int16 (-32768 to 32767)
    clipped = np.clip(audio_data, -1.0, 1.0)
    pcm_16 = (clipped * 32767.0).astype(np.int16)
    raw_data = pcm_16.tobytes()

    num_channels = 1
    bits_per_sample = 16
    byte_rate = sample_rate * num_channels * (bits_per_sample // 8)
    block_align = num_channels * (bits_per_sample // 8)
    data_size = len(raw_data)
    riff_chunk_size = 36 + data_size

    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        riff_chunk_size,
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        num_channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        data_size,
    )
    return header + raw_data


class CloudGroqWhisperEngine:
    """Cloud STT engine backed by Groq whisper-large-v3."""

    def __init__(
        self,
        api_key: str,
        model: str = "whisper-large-v3",
        language: str = "es",
        sample_rate: int = 16000,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.language = language
        self.sample_rate = sample_rate
        self._client: Groq | None = None

    def _get_client(self) -> Groq:
        """Lazy initialization of the Groq API client with 15s timeout."""
        if self._client is None:
            if not self.api_key:
                raise InferenceError("GROQ_API_KEY is not configured for Cloud STT.")
            self._client = Groq(api_key=self.api_key, timeout=15.0)
        return self._client

    def transcribe(
        self, audio_data: np.ndarray, initial_prompt: str | None = None
    ) -> TranscriptionResult:
        """Transcribe audio via Groq Whisper API entirely in memory."""
        if len(audio_data) == 0:
            return TranscriptionResult(
                text="", language=self.language, duration_ms=0.0, confidence=1.0, engine=AudioEngineType.CLOUD
            )

        t0 = time.perf_counter()
        try:
            client = self._get_client()
            wav_bytes = numpy_to_wav_bytes(audio_data, sample_rate=self.sample_rate)
            audio_file = ("audio.wav", wav_bytes)

            kwargs = {
                "file": audio_file,
                "model": self.model,
                "language": self.language,
                "response_format": "verbose_json",
            }
            if initial_prompt:
                kwargs["prompt"] = initial_prompt

            transcription = client.audio.transcriptions.create(**kwargs)

            raw_text = getattr(transcription, "text", "") or ""
            language = getattr(transcription, "language", "es") or "es"
            segments = getattr(transcription, "segments", None)
            clean_text, max_nsp, min_alp, suppressed = filter_whisper_segments(
                segments, fallback_text=raw_text
            )
            confidence = 1.0 - max_nsp if max_nsp is not None else 1.0
            duration_ms = (time.perf_counter() - t0) * 1000.0

            logger.info(
                "Cloud Groq transcription completed. Duration: %.2f ms, Characters: %d, Suppressed segments: %d, max_no_speech_prob=%s, min_avg_logprob=%s",
                duration_ms,
                len(clean_text),
                suppressed,
                f"{max_nsp:.2f}" if max_nsp is not None else "n/a",
                f"{min_alp:.2f}" if min_alp is not None else "n/a",
            )

            return TranscriptionResult(
                text=clean_text,
                language=language,
                duration_ms=duration_ms,
                confidence=max(0.0, min(1.0, confidence)),
                engine=AudioEngineType.CLOUD,
                no_speech_prob=max_nsp,
                avg_logprob=min_alp,
                suppressed_segments=suppressed,
            )
        except Exception as e:
            logger.error("Cloud Groq transcription error: %s", e)
            raise InferenceError(f"Cloud STT failure: {e}") from e
