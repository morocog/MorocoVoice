"""Tests for lightweight DSP noise suppression and Groq Whisper confidence filtering."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from app.audio.dsp import compute_audio_stats, process_audio
from app.engine.stt_cloud import filter_whisper_segments


def test_process_audio_disabled_returns_copy() -> None:
    sig = np.linspace(-0.2, 0.2, 1600, dtype=np.float32)
    out = process_audio(sig, sample_rate=16000, enabled=False, strength=0.8)
    assert np.allclose(out, sig)
    assert out is not sig


def test_process_audio_removes_dc_and_low_rumble() -> None:
    sr = 16000
    t = np.arange(sr, dtype=np.float32) / sr
    # DC offset + 20 Hz rumble + 440 Hz voice-band tone
    rumble = 0.25 * np.sin(2.0 * np.pi * 20.0 * t)
    tone = 0.2 * np.sin(2.0 * np.pi * 440.0 * t)
    raw = (0.3 + rumble + tone).astype(np.float32)

    cleaned = process_audio(raw, sample_rate=sr, enabled=True, strength=0.0)
    assert abs(float(np.mean(cleaned))) < 0.02
    # Energy should drop substantially because DC and 20 Hz rumble are stripped
    assert float(np.sqrt(np.mean(cleaned**2))) < float(np.sqrt(np.mean(raw**2))) * 0.65


def test_spectral_suppression_reduces_stationary_noise_floor() -> None:
    rng = np.random.default_rng(42)
    sr = 16000
    noise = rng.normal(0.0, 0.04, size=sr * 3).astype(np.float32)
    # Add a clear speech-band burst in the middle second
    t = np.arange(sr, dtype=np.float32) / sr
    burst = 0.35 * np.sin(2.0 * np.pi * 600.0 * t)
    raw = noise.copy()
    raw[sr : sr * 2] += burst

    raw_stats = compute_audio_stats(raw, sr)
    proc = process_audio(raw, sample_rate=sr, enabled=True, strength=0.7)
    proc_stats = compute_audio_stats(proc, sr)

    assert proc_stats.noise_floor_db < raw_stats.noise_floor_db - 2.0
    assert proc_stats.snr_db > raw_stats.snr_db
    assert len(proc) == len(raw)


def test_compute_audio_stats_empty() -> None:
    stats = compute_audio_stats(np.array([], dtype=np.float32), 16000)
    assert stats.duration_s == 0.0
    assert stats.noise_floor_db == -80.0
    assert stats.snr_db == 0.0


def test_filter_whisper_segments_keeps_confident_and_drops_hallucinations() -> None:
    segments = [
        {"text": "Hola Ricardo", "no_speech_prob": 0.05, "avg_logprob": -0.25, "compression_ratio": 1.1},
        {"text": "Gracias por ver el video", "no_speech_prob": 0.91, "avg_logprob": -0.60, "compression_ratio": 1.2},
        SimpleNamespace(text="buenos días", no_speech_prob=0.10, avg_logprob=-0.30, compression_ratio=1.0),
        {"text": "ruido fantasma", "no_speech_prob": 0.72, "avg_logprob": -0.95, "compression_ratio": 1.0},
        {"text": "bucle bucle bucle", "no_speech_prob": 0.15, "avg_logprob": -0.40, "compression_ratio": 2.8},
    ]
    clean, max_nsp, min_alp, suppressed = filter_whisper_segments(segments, fallback_text="fallback")
    assert clean == "Hola Ricardo buenos días"
    assert suppressed == 3
    assert max_nsp == 0.91
    assert min_alp == -0.95


def test_filter_whisper_segments_no_segments_uses_fallback() -> None:
    clean, max_nsp, min_alp, suppressed = filter_whisper_segments(None, fallback_text="  texto libre  ")
    assert clean == "texto libre"
    assert max_nsp is None
    assert min_alp is None
    assert suppressed == 0
