"""Unit tests for VAD detection, software RMS fallback, and recorder buffers."""

import numpy as np

from app.audio.vad import VoiceActivityDetector
from app.contracts import VADMode


def test_vad_rms_silence_detection():
    """Verify RMS fallback identifies pure silence as non-speech."""
    vad = VoiceActivityDetector(rms_threshold=0.015)
    silence = np.zeros(512, dtype=np.float32)
    assert not vad.is_speech_chunk(silence)


def test_vad_rms_tone_detection():
    """Verify RMS fallback identifies loud sinusoidal tone as speech."""
    vad = VoiceActivityDetector(rms_threshold=0.015)
    t = np.linspace(0, 512 / 16000, 512, endpoint=False)
    # Amplitude 0.5 is far above 0.015 threshold
    tone = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    assert vad._is_speech_rms(tone)


def test_vad_reset_and_modes():
    """Verify reset handles internal tensors and mode returns valid enum."""
    vad = VoiceActivityDetector()
    vad.reset()
    assert vad.get_mode() in (VADMode.SILERO, VADMode.RMS)


def test_empty_audio_chunk():
    """Verify empty numpy array does not crash VAD."""
    vad = VoiceActivityDetector()
    empty = np.array([], dtype=np.float32)
    assert not vad.is_speech_chunk(empty)


def test_audio_recorder_speech_detection_tracking():
    """Verify AudioRecorder speech chunk tracking and has_detected_speech method."""
    import time
    from unittest.mock import MagicMock

    from app.audio.recorder import AudioRecorder

    vad = MagicMock()
    rec = AudioRecorder(sample_rate=16000, block_size=512, vad=vad, silence_cutoff_seconds=0.5)
    rec._is_recording = True
    rec._start_time = time.perf_counter()

    # 1. Feed silence chunk (VAD returns False)
    vad.is_speech_chunk.return_value = False
    chunk1 = np.zeros((512, 1), dtype=np.float32)
    rec._audio_callback(chunk1, 512, None, None)
    assert not rec.has_detected_speech()

    # 2. Feed speech chunk (VAD returns True)
    vad.is_speech_chunk.return_value = True
    chunk2 = np.ones((512, 1), dtype=np.float32)
    rec._audio_callback(chunk2, 512, None, None)
    assert rec.has_detected_speech()


def test_pii_safe_filter_redacts_formatted_args():
    """Verify PIISafeFilter redacts messages with realistic speech transcripts and dictionary payloads."""
    import logging

    from app.logging_setup import PIISafeFilter

    f = PIISafeFilter()

    # Case 1: Raw dict payload
    record1 = logging.LogRecord("test", logging.INFO, "path", 10, "Payload: 'transcription': 'secret'", (), None)
    f.filter(record1)
    assert record1.msg == "[REDACTED_PII_PAYLOAD]"

    # Case 2: Realistic post-processing leak with arbitrary user speech
    record2 = logging.LogRecord(
        "test",
        logging.INFO,
        "path",
        10,
        "Vocabulary post-processing adjusted text: '%s' -> '%s'",
        ("la reunion confidencial de las 5", "la reunion confidencial de las 17:00"),
        None,
    )
    f.filter(record2)
    assert record2.msg == "[REDACTED_PII_PAYLOAD]"
    assert record2.args == ()

    # Case 3: Direct user transcription leak
    record3 = logging.LogRecord(
        "test",
        logging.INFO,
        "path",
        10,
        "Transcription: %s",
        ("contrasena secreta 1234",),
        None,
    )
    f.filter(record3)
    assert record3.msg == "[REDACTED_PII_PAYLOAD]"
    assert record3.args == ()


def test_vad_context_continuity():
    """Verify that Silero VAD updates and maintains the 64-sample context buffer."""
    vad = VoiceActivityDetector()
    assert vad._context.shape == (1, 64)
    chunk = np.random.randn(512).astype(np.float32) * 0.01
    vad.is_speech_chunk(chunk)
    assert vad._context.shape == (1, 64)
    vad.reset()
    assert np.all(vad._context == 0.0)


def test_head_silence_truncation_keeps_preroll():
    """Verify AudioRecorder trims leading silence while preserving head_preroll_chunks."""
    import time
    from unittest.mock import MagicMock

    from app.audio.recorder import AudioRecorder

    vad = MagicMock()
    rec = AudioRecorder(
        sample_rate=16000,
        block_size=512,
        vad=vad,
        silence_cutoff_seconds=0.0,
        head_preroll_chunks=2,
    )
    rec._is_recording = True
    rec._start_time = time.perf_counter()

    # 5 silence chunks followed by 2 speech chunks
    vad.is_speech_chunk.return_value = False
    for i in range(5):
        rec._audio_callback(np.full((512, 1), float(i), dtype=np.float32), 512, None, None)

    vad.is_speech_chunk.return_value = True
    for i in range(5, 7):
        rec._audio_callback(np.full((512, 1), float(i), dtype=np.float32), 512, None, None)

    buf = rec.stop()
    # Speech starts at index 5; with preroll=2 we trim chunks 0,1,2 and keep chunks 3,4,5,6
    assert len(buf) == 4 * 512
    assert buf[0] == 3.0
    assert buf[-1] == 6.0


def test_head_silence_truncation_preserves_buffer_when_no_speech():
    """Verify buffer is NOT discarded when VAD never reports speech."""
    import time
    from unittest.mock import MagicMock

    from app.audio.recorder import AudioRecorder

    vad = MagicMock()
    vad.is_speech_chunk.return_value = False
    rec = AudioRecorder(
        sample_rate=16000,
        block_size=512,
        vad=vad,
        silence_cutoff_seconds=0.0,
        head_preroll_chunks=2,
    )
    rec._is_recording = True
    rec._start_time = time.perf_counter()

    for _ in range(4):
        rec._audio_callback(np.zeros((512, 1), dtype=np.float32), 512, None, None)

    buf = rec.stop()
    assert len(buf) == 4 * 512

