"""Lightweight NumPy DSP preprocessing for MorocoVoice (ZERO PyTorch, ZERO SciPy).

Designed for headset microphones at 16 kHz mono float32:
1. DC offset removal and 1st-order high-pass filter (~80 Hz) to cut rumble, AC hum, and breath pops.
2. Spectral noise suppression (STFT Wiener-like attenuation using an adaptive noise floor
   estimated from the quietest frames) with temporal smoothing and a soft floor to preserve consonants.
3. Safety peak limiter to avoid clipping on int16 WAV encoding.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

DEFAULT_HIGHPASS_HZ = 80.0
DEFAULT_NOISE_STRENGTH = 0.6
STFT_FRAME_SIZE = 512
STFT_HOP_SIZE = 256  # 50% overlap


@dataclass(frozen=True)
class AudioStats:
    """Measured signal diagnostics for comparing raw vs. suppressed audio."""

    duration_s: float
    rms: float
    rms_db: float
    peak_db: float
    noise_floor_db: float
    snr_db: float


def _to_dbfs(amplitude: float, floor_db: float = -80.0) -> float:
    """Convert linear amplitude (0..1+) to dBFS."""
    if amplitude <= 1e-8:
        return floor_db
    return max(floor_db, float(20.0 * np.log10(amplitude)))


def compute_audio_stats(audio: np.ndarray, sample_rate: int = 16000) -> AudioStats:
    """Compute duration, RMS, peak, estimated noise floor, and SNR for a 1D float32 buffer."""
    signal = np.asarray(audio, dtype=np.float32).squeeze()
    if signal.ndim != 1 or len(signal) == 0:
        return AudioStats(
            duration_s=0.0,
            rms=0.0,
            rms_db=-80.0,
            peak_db=-80.0,
            noise_floor_db=-80.0,
            snr_db=0.0,
        )

    duration_s = float(len(signal)) / float(max(1, sample_rate))
    rms = float(np.sqrt(np.mean(np.square(signal, dtype=np.float32))))
    peak = float(np.max(np.abs(signal)))

    frame_size = min(STFT_FRAME_SIZE, len(signal))
    if frame_size >= 64:
        hop = max(32, frame_size // 2)
        frame_rms: list[float] = []
        for start in range(0, len(signal) - frame_size + 1, hop):
            seg = signal[start : start + frame_size]
            frame_rms.append(float(np.sqrt(np.mean(np.square(seg, dtype=np.float32)))))
        if frame_rms:
            arr = np.asarray(frame_rms, dtype=np.float32)
            noise_floor = float(np.percentile(arr, 20))
            speech_level = float(np.percentile(arr, 90))
        else:
            noise_floor = rms
            speech_level = rms
    else:
        noise_floor = rms
        speech_level = rms

    rms_db = _to_dbfs(rms)
    peak_db = _to_dbfs(peak)
    noise_floor_db = _to_dbfs(noise_floor)
    speech_db = _to_dbfs(speech_level)
    snr_db = max(0.0, speech_db - noise_floor_db)

    return AudioStats(
        duration_s=duration_s,
        rms=rms,
        rms_db=rms_db,
        peak_db=peak_db,
        noise_floor_db=noise_floor_db,
        snr_db=snr_db,
    )


def apply_highpass_filter(
    audio: np.ndarray,
    sample_rate: int = 16000,
    cutoff_hz: float = DEFAULT_HIGHPASS_HZ,
) -> np.ndarray:
    """Apply DC removal and a 1st-order RC high-pass filter."""
    signal = np.asarray(audio, dtype=np.float32).copy()
    if signal.ndim > 1:
        signal = signal.squeeze()
    if len(signal) < 2 or cutoff_hz <= 0.0:
        return signal

    # Remove DC offset first
    signal -= float(np.mean(signal))

    # Zero-phase smooth FFT high-pass filter (fast in pure NumPy even for 60 s buffers)
    return _fft_highpass(signal, sample_rate=sample_rate, cutoff_hz=cutoff_hz)


def _fft_highpass(signal: np.ndarray, sample_rate: int, cutoff_hz: float) -> np.ndarray:
    """Zero-phase smooth FFT high-pass filter (fast in pure NumPy even for 60 s buffers)."""
    n = len(signal)
    freqs = np.fft.rfftfreq(n, d=1.0 / float(max(1, sample_rate)))
    # Smooth 2nd-order Butterworth-like magnitude response
    ratio = np.where(freqs > 0.0, cutoff_hz / np.maximum(freqs, 1e-6), 1e6)
    response = 1.0 / np.sqrt(1.0 + np.power(ratio, 4))
    response[0] = 0.0  # remove DC strictly
    spectrum = np.fft.rfft(signal) * response.astype(np.float32)
    return np.fft.irfft(spectrum, n=n).astype(np.float32)


def apply_spectral_suppression(
    audio: np.ndarray,
    strength: float = DEFAULT_NOISE_STRENGTH,
    frame_size: int = STFT_FRAME_SIZE,
    hop_size: int = STFT_HOP_SIZE,
) -> np.ndarray:
    """Attenuate stationary background noise using STFT Wiener-like gain masking.

    Estimates the noise magnitude spectrum from the quietest 20% of frames so it
    adapts automatically to headset noise floor without requiring a separate calibration step.
    """
    signal = np.asarray(audio, dtype=np.float32)
    if signal.ndim > 1:
        signal = signal.squeeze()

    clamped_strength = float(np.clip(strength, 0.0, 1.0))
    if len(signal) < frame_size or clamped_strength <= 0.0:
        return signal.copy()

    window = np.hanning(frame_size).astype(np.float32)
    orig_len = len(signal)

    # Pad tail so the last partial frame is covered cleanly
    remainder = (orig_len - frame_size) % hop_size
    pad_tail = (hop_size - remainder) if remainder != 0 else 0
    padded = np.pad(signal, (0, pad_tail), mode="constant") if pad_tail > 0 else signal

    num_frames = 1 + (len(padded) - frame_size) // hop_size
    if num_frames < 4:
        return signal.copy()

    # Build framed matrix (num_frames, frame_size)
    indices = np.arange(frame_size)[None, :] + (np.arange(num_frames) * hop_size)[:, None]
    frames = padded[indices] * window[None, :]

    spectra = np.fft.rfft(frames, axis=1)
    mag = np.abs(spectra)
    phase = np.angle(spectra)
    power = mag * mag

    # Estimate stationary noise profile from the quietest 20% of frames
    frame_energy = np.mean(power, axis=1)
    noise_cutoff = np.percentile(frame_energy, 20)
    noise_mask = frame_energy <= max(float(noise_cutoff), 1e-12)
    if not np.any(noise_mask):
        noise_mask = np.zeros(num_frames, dtype=bool)
        noise_mask[int(np.argmin(frame_energy))] = True

    noise_power = np.mean(power[noise_mask], axis=0, keepdims=True)
    # Over-subtraction factor & spectral floor scaled smoothly by strength
    alpha = 0.8 + 2.6 * clamped_strength  # 0.8 .. 3.4
    min_gain = max(0.04, 0.35 * (1.0 - clamped_strength) + 0.04)  # 0.39 .. 0.04

    # Wiener-like gain per time-frequency bin
    clean_power = np.maximum(power - alpha * noise_power, 0.0)
    gain = clean_power / (power + 1e-12)
    gain = np.clip(gain, min_gain, 1.0).astype(np.float32)

    # Mild temporal smoothing to suppress musical noise artifacts
    if num_frames >= 3:
        smoothed = gain.copy()
        for t in range(1, num_frames):
            smoothed[t] = 0.65 * gain[t] + 0.35 * smoothed[t - 1]
        gain = smoothed

    filtered_spectra = (mag * gain) * np.exp(1j * phase)
    reconstructed_frames = np.fft.irfft(filtered_spectra, n=frame_size, axis=1).astype(np.float32)
    reconstructed_frames *= window[None, :]

    # Overlap-add reconstruction with window normalization
    output = np.zeros(len(padded), dtype=np.float32)
    norm = np.zeros(len(padded), dtype=np.float32)
    win_sq = window * window
    for t in range(num_frames):
        start = t * hop_size
        end = start + frame_size
        output[start:end] += reconstructed_frames[t]
        norm[start:end] += win_sq

    valid = norm > 1e-6
    output[valid] /= norm[valid]
    return output[:orig_len]


def process_audio(
    audio: np.ndarray,
    sample_rate: int = 16000,
    enabled: bool = True,
    strength: float = DEFAULT_NOISE_STRENGTH,
    highpass_hz: float = DEFAULT_HIGHPASS_HZ,
) -> np.ndarray:
    """Run the full MorocoVoice DSP noise-suppression pipeline on a mono float32 buffer."""
    signal = np.asarray(audio, dtype=np.float32)
    if signal.ndim > 1:
        signal = signal.squeeze()
    if len(signal) == 0 or not enabled:
        return signal.copy()

    # 1. Remove rumble / DC / breath pops
    filtered = apply_highpass_filter(signal, sample_rate=sample_rate, cutoff_hz=highpass_hz)

    # 2. Spectral noise attenuation
    if strength > 0.0:
        filtered = apply_spectral_suppression(filtered, strength=strength)

    # 3. Safety clip protection (never amplify pure silence)
    return np.clip(filtered, -1.0, 1.0).astype(np.float32)
