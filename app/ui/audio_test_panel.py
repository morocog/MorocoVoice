"""Interactive Audio Diagnostics & A/B Noise Suppression Test Panel for MorocoVoice.

Provides:
- Input microphone selector backed by sounddevice.
- Live RMS input meter (dBFS) and VAD speech indicator while this tab is active.
- DSP noise suppression toggle and strength slider (0-100%).
- 5-second test recording with side-by-side metrics (original vs. suppressed).
- A/B audio playback ("Escuchar original" vs. "Escuchar con supresión").
- Optional test transcription via Groq Whisper displaying no_speech_prob / avg_logprob.
"""

from __future__ import annotations

import threading
import tkinter as tk
from collections.abc import Callable
from tkinter import ttk

import numpy as np
import sounddevice as sd

from app.audio.dsp import AudioStats, compute_audio_stats, process_audio
from app.audio.recorder import BLOCK_SIZE, SAMPLE_RATE, list_input_devices
from app.config import is_valid_groq_api_key
from app.engine.stt_cloud import CloudGroqWhisperEngine
from app.logging_setup import get_logger

logger = get_logger("audio_test_panel")

MAX_TEST_SECONDS = 8.0


def _rms_to_pct(rms: float) -> float:
    """Map linear RMS amplitude to a smooth 0..100 visual meter percentage."""
    if rms <= 1e-5:
        return 0.0
    db = float(20.0 * np.log10(rms))
    # Map -60 dBFS -> 0%, -6 dBFS -> 100%
    return max(0.0, min(100.0, (db + 60.0) / 54.0 * 100.0))


class AudioTestPanel:
    """Modular UI controller mounted inside the 'Audio y supresión' Settings tab."""

    def __init__(
        self,
        parent: tk.Frame,
        *,
        colors: dict[str, str],
        pill_button_cls: type,
        var_device_index: tk.StringVar,
        var_device_name: tk.StringVar,
        var_suppression_enabled: tk.BooleanVar,
        var_suppression_strength: tk.DoubleVar,
        get_groq_credentials: Callable[[], tuple[str, str, str]],
        sample_rate: int = SAMPLE_RATE,
    ) -> None:
        self.parent = parent
        self.c = colors
        self.PillButton = pill_button_cls
        self.var_device_index = var_device_index
        self.var_device_name = var_device_name
        self.var_suppression_enabled = var_suppression_enabled
        self.var_suppression_strength = var_suppression_strength
        self.get_groq_credentials = get_groq_credentials
        self.sample_rate = sample_rate

        self._devices: list[tuple[int | None, str]] = []
        self._label_to_device: dict[str, tuple[int | None, str]] = {}
        self._var_device_label = tk.StringVar(value="Sistema predeterminado")

        # Live monitor / test recording state
        self._lock = threading.Lock()
        self._monitor_stream: sd.InputStream | None = None
        self._monitoring = False
        self._recording_test = False
        self._test_frames: list[np.ndarray] = []
        self._live_rms = 0.0
        self._meter_after_id: str | None = None
        self._record_auto_stop_id: str | None = None
        self._transcribing = False

        # Captured buffers for A/B comparison
        self._raw_buffer: np.ndarray | None = None
        self._processed_buffer: np.ndarray | None = None

        # UI refs
        self._device_combo: ttk.Combobox | None = None
        self._meter_canvas: tk.Canvas | None = None
        self._meter_db_lbl: tk.Label | None = None
        self._strength_lbl: tk.Label | None = None
        self._status_lbl: tk.Label | None = None
        self._raw_stats_lbl: tk.Label | None = None
        self._proc_stats_lbl: tk.Label | None = None
        self._transcript_box: tk.Text | None = None
        self._transcript_meta_lbl: tk.Label | None = None
        self._btn_record: object | None = None
        self._btn_play_raw: object | None = None
        self._btn_play_proc: object | None = None

        self._build_ui()
        self.refresh_devices()

    def _create_card(self, parent: tk.Frame, title: str, subtitle: str) -> tk.Frame:
        card = tk.Frame(
            parent,
            bg=self.c["panel"],
            highlightthickness=1,
            highlightbackground=self.c["border"],
            padx=20,
            pady=16,
        )
        card.pack(fill=tk.BOTH, expand=False, pady=(0, 14))

        tk.Label(
            card,
            text=title,
            font=("Georgia", 11, "bold"),
            fg=self.c["white"],
            bg=self.c["panel"],
        ).pack(anchor="w")
        tk.Label(
            card,
            text=subtitle,
            font=("Segoe UI", 8),
            fg=self.c["muted"],
            bg=self.c["panel"],
        ).pack(anchor="w", pady=(2, 12))
        return card

    def _build_ui(self) -> None:
        self.parent.grid_columnconfigure(0, weight=1, uniform="audio_cols")
        self.parent.grid_columnconfigure(1, weight=1, uniform="audio_cols")
        self.parent.grid_rowconfigure(0, weight=1)

        col_left = tk.Frame(self.parent, bg=self.c["canvas"])
        col_left.grid(row=0, column=0, sticky="nsew", padx=(0, 10))

        col_right = tk.Frame(self.parent, bg=self.c["canvas"])
        col_right.grid(row=0, column=1, sticky="nsew", padx=(10, 0))

        # === CARD 1 (LEFT): MICRÓFONO Y SUPRESIÓN ===
        card_dev = self._create_card(
            col_left,
            "Micrófono y supresión DSP",
            "Selecciona tu diadema y ajusta la intensidad del filtro de ruido en tiempo real.",
        )

        tk.Label(
            card_dev,
            text="Dispositivo de entrada",
            font=("Segoe UI", 9, "bold"),
            fg=self.c["white"],
            bg=self.c["panel"],
        ).pack(anchor="w", pady=(0, 4))

        dev_row = tk.Frame(card_dev, bg=self.c["panel"])
        dev_row.pack(fill=tk.X, pady=(0, 14))

        self._device_combo = ttk.Combobox(
            dev_row,
            textvariable=self._var_device_label,
            state="readonly",
            style="Dark.TCombobox",
            font=("Segoe UI", 9),
        )
        self._device_combo.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self._device_combo.bind("<<ComboboxSelected>>", self._on_device_selected)

        btn_refresh = self.PillButton(
            dev_row,
            text="Actualizar",
            font=("Segoe UI", 8, "bold"),
            bg_color=self.c["input_bg"],
            fg_color=self.c["white"],
            hover_bg=self.c["panel_hover"],
            hover_fg=self.c["white"],
            border_color=self.c["border"],
            padx=12,
            pady=5,
            canvas_bg=self.c["panel"],
            command=self.refresh_devices,
        )
        btn_refresh.pack(side=tk.RIGHT)

        # Live RMS meter
        meter_hdr = tk.Frame(card_dev, bg=self.c["panel"])
        meter_hdr.pack(fill=tk.X, pady=(0, 4))

        tk.Label(
            meter_hdr,
            text="Nivel en vivo",
            font=("Segoe UI", 9, "bold"),
            fg=self.c["white"],
            bg=self.c["panel"],
        ).pack(side=tk.LEFT)

        self._meter_db_lbl = tk.Label(
            meter_hdr,
            text="-80.0 dBFS  ·  Monitor en pausa",
            font=("Segoe UI", 8),
            fg=self.c["muted"],
            bg=self.c["panel"],
        )
        self._meter_db_lbl.pack(side=tk.RIGHT)

        self._meter_canvas = tk.Canvas(
            card_dev,
            height=14,
            bg=self.c["input_bg"],
            highlightthickness=1,
            highlightbackground=self.c["border"],
        )
        self._meter_canvas.pack(fill=tk.X, pady=(0, 14))

        # DSP Toggle
        chk = tk.Checkbutton(
            card_dev,
            text="Activar supresión de ruido (filtro paso alto 80 Hz + STFT)",
            variable=self.var_suppression_enabled,
            command=self._on_dsp_params_changed,
            bg=self.c["panel"],
            fg=self.c["white"],
            selectcolor=self.c["input_bg"],
            activebackground=self.c["panel"],
            activeforeground=self.c["white"],
            font=("Segoe UI", 9),
            anchor="w",
            cursor="hand2",
        )
        chk.pack(fill=tk.X, pady=(0, 10))

        # Strength slider
        str_hdr = tk.Frame(card_dev, bg=self.c["panel"])
        str_hdr.pack(fill=tk.X, pady=(0, 4))

        tk.Label(
            str_hdr,
            text="Intensidad de supresión",
            font=("Segoe UI", 9, "bold"),
            fg=self.c["white"],
            bg=self.c["panel"],
        ).pack(side=tk.LEFT)

        pct_val = int(round(self.var_suppression_strength.get() * 100))
        self._strength_lbl = tk.Label(
            str_hdr,
            text=f"{pct_val}%",
            font=("Segoe UI", 9, "bold"),
            fg=self.c["accent"],
            bg=self.c["panel"],
        )
        self._strength_lbl.pack(side=tk.RIGHT)

        scale = tk.Scale(
            card_dev,
            from_=0,
            to=100,
            orient=tk.HORIZONTAL,
            showvalue=False,
            bg=self.c["panel"],
            fg=self.c["white"],
            troughcolor=self.c["input_bg"],
            activebackground=self.c["accent"],
            highlightthickness=0,
            sliderrelief="flat",
            command=self._on_strength_slide,
        )
        scale.set(pct_val)
        scale.pack(fill=tk.X, pady=(0, 6))

        tk.Label(
            card_dev,
            text="Recomendado para diadema: 50% a 70%. Si subes arriba de 85% puede recortar consonantes.",
            font=("Segoe UI", 8),
            fg=self.c["hint"],
            bg=self.c["panel"],
            wraplength=430,
            justify="left",
        ).pack(anchor="w")

        # === CARD 2 (RIGHT): PRUEBA DE GRABACIÓN A/B ===
        card_ab = self._create_card(
            col_right,
            "Prueba de grabación A/B",
            "Graba hasta 8 s hablando normal y dejando 1 s de silencio para comparar ambos audios.",
        )

        rec_row = tk.Frame(card_ab, bg=self.c["panel"])
        rec_row.pack(fill=tk.X, pady=(0, 10))

        self._btn_record = self.PillButton(
            rec_row,
            text="Grabar prueba (8 s)",
            font=("Segoe UI", 9, "bold"),
            bg_color=self.c["accent"],
            fg_color=self.c["accent_text"],
            hover_bg=self.c["accent_hover"],
            hover_fg=self.c["accent_text"],
            padx=18,
            pady=7,
            canvas_bg=self.c["panel"],
            command=self._toggle_test_recording,
        )
        self._btn_record.pack(side=tk.LEFT, padx=(0, 10))

        self._status_lbl = tk.Label(
            rec_row,
            text="Listo para grabar prueba",
            font=("Segoe UI", 9),
            fg=self.c["muted"],
            bg=self.c["panel"],
            anchor="w",
        )
        self._status_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # Stats comparison box
        stats_frame = tk.Frame(
            card_ab,
            bg=self.c["input_bg"],
            highlightthickness=1,
            highlightbackground=self.c["border"],
            padx=12,
            pady=10,
        )
        stats_frame.pack(fill=tk.X, pady=(0, 12))

        self._raw_stats_lbl = tk.Label(
            stats_frame,
            text="Original: sin grabación",
            font=("Consolas", 8),
            fg=self.c["muted"],
            bg=self.c["input_bg"],
            anchor="w",
        )
        self._raw_stats_lbl.pack(fill=tk.X, pady=(0, 4))

        self._proc_stats_lbl = tk.Label(
            stats_frame,
            text="Con supresión: sin grabación",
            font=("Consolas", 8),
            fg=self.c["ok"],
            bg=self.c["input_bg"],
            anchor="w",
        )
        self._proc_stats_lbl.pack(fill=tk.X)

        # Playback controls
        play_row = tk.Frame(card_ab, bg=self.c["panel"])
        play_row.pack(fill=tk.X, pady=(0, 12))

        self._btn_play_raw = self.PillButton(
            play_row,
            text="▶ Escuchar original",
            font=("Segoe UI", 8, "bold"),
            bg_color=self.c["input_bg"],
            fg_color=self.c["white"],
            hover_bg=self.c["panel_hover"],
            hover_fg=self.c["white"],
            border_color=self.c["border"],
            padx=14,
            pady=6,
            canvas_bg=self.c["panel"],
            command=lambda: self._play_buffer("raw"),
        )
        self._btn_play_raw.pack(side=tk.LEFT, padx=(0, 8))

        self._btn_play_proc = self.PillButton(
            play_row,
            text="▶ Escuchar con supresión",
            font=("Segoe UI", 8, "bold"),
            bg_color=self.c["input_bg"],
            fg_color=self.c["ok"],
            hover_bg=self.c["panel_hover"],
            hover_fg=self.c["white"],
            border_color=self.c["border"],
            padx=14,
            pady=6,
            canvas_bg=self.c["panel"],
            command=lambda: self._play_buffer("processed"),
        )
        self._btn_play_proc.pack(side=tk.LEFT, padx=(0, 8))

        btn_stop_play = self.PillButton(
            play_row,
            text="Detener",
            font=("Segoe UI", 8),
            bg_color=self.c["input_bg"],
            fg_color=self.c["muted"],
            hover_bg=self.c["panel_hover"],
            hover_fg=self.c["white"],
            border_color=self.c["border"],
            padx=12,
            pady=6,
            canvas_bg=self.c["panel"],
            command=self._stop_playback,
        )
        btn_stop_play.pack(side=tk.LEFT)

        # Transcription test section
        trans_row = tk.Frame(card_ab, bg=self.c["panel"])
        trans_row.pack(fill=tk.X, pady=(4, 6))

        btn_test_stt = self.PillButton(
            trans_row,
            text="Probar transcripción (Groq)",
            font=("Segoe UI", 8, "bold"),
            bg_color=self.c["panel_hover"],
            fg_color=self.c["white"],
            hover_bg=self.c["accent"],
            hover_fg=self.c["accent_text"],
            border_color=self.c["border"],
            padx=14,
            pady=6,
            canvas_bg=self.c["panel"],
            command=self._run_test_transcription,
        )
        btn_test_stt.pack(side=tk.LEFT, padx=(0, 10))

        self._transcript_meta_lbl = tk.Label(
            trans_row,
            text="",
            font=("Segoe UI", 8),
            fg=self.c["muted"],
            bg=self.c["panel"],
            anchor="w",
        )
        self._transcript_meta_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self._transcript_box = tk.Text(
            card_ab,
            height=4,
            bg=self.c["input_bg"],
            fg=self.c["white"],
            insertbackground=self.c["white"],
            relief="flat",
            font=("Segoe UI", 9),
            wrap=tk.WORD,
            highlightthickness=1,
            highlightbackground=self.c["border"],
            padx=10,
            pady=8,
        )
        self._transcript_box.pack(fill=tk.X, pady=(0, 2))
        self._transcript_box.insert("1.0", "Aquí aparecerá la transcripción y métricas de confianza de Whisper.")
        self._transcript_box.configure(state="disabled")

    def refresh_devices(self) -> None:
        """Query audio input devices and select the configured one if available."""
        self._devices = list_input_devices()
        self._label_to_device = {}
        labels: list[str] = []
        selected_label = self._devices[0][1] if self._devices else "Sistema predeterminado"

        target_idx_str = self.var_device_index.get().strip()
        target_name = self.var_device_name.get().strip().lower()
        target_idx: int | None = int(target_idx_str) if target_idx_str.isdigit() else None

        for idx, name in self._devices:
            display = f"{name}" if idx is None else f"{name}  [#{idx}]"
            self._label_to_device[display] = (idx, name)
            labels.append(display)
            if target_idx is not None and idx == target_idx:
                selected_label = display
            elif target_name and idx is not None and name.lower() == target_name:
                selected_label = display

        if self._device_combo is not None:
            self._device_combo["values"] = labels
        self._var_device_label.set(selected_label)

    def _selected_device_index(self) -> int | None:
        raw = self.var_device_index.get().strip()
        return int(raw) if raw.isdigit() else None

    def _on_device_selected(self, _event: object | None = None) -> None:
        label = self._var_device_label.get()
        idx, name = self._label_to_device.get(label, (None, ""))
        self.var_device_index.set("" if idx is None else str(idx))
        self.var_device_name.set("" if idx is None else name)
        if self._monitoring:
            self.stop_monitoring()
            self.start_monitoring()

    def _on_strength_slide(self, value: str) -> None:
        pct = int(float(value))
        self.var_suppression_strength.set(round(pct / 100.0, 2))
        if self._strength_lbl is not None:
            self._strength_lbl.configure(text=f"{pct}%")
        self._on_dsp_params_changed()

    def _on_dsp_params_changed(self) -> None:
        if self._raw_buffer is not None and len(self._raw_buffer) > 0:
            self._recompute_processed_buffer()

    def start_monitoring(self) -> None:
        """Open live RMS monitor stream while the Audio tab is visible."""
        if self._monitoring:
            return
        dev_idx = self._selected_device_index()
        try:
            kwargs: dict[str, object] = {
                "samplerate": self.sample_rate,
                "blocksize": BLOCK_SIZE,
                "channels": 1,
                "dtype": "float32",
                "callback": self._monitor_callback,
            }
            if dev_idx is not None:
                kwargs["device"] = dev_idx
            self._monitor_stream = sd.InputStream(**kwargs)
            self._monitor_stream.start()
            self._monitoring = True
            self._schedule_meter_tick()
        except Exception as e:
            logger.warning("Audio test monitor could not open device %s: %s", dev_idx, e)
            self._set_status(f"No se pudo abrir el micrófono: {e}", is_error=True)

    def stop_monitoring(self) -> None:
        """Stop live monitor, any active test recording, and audio playback."""
        self._stop_playback()
        if self._record_auto_stop_id is not None:
            try:
                self.parent.after_cancel(self._record_auto_stop_id)
            except Exception:
                pass
            self._record_auto_stop_id = None
        if self._meter_after_id is not None:
            try:
                self.parent.after_cancel(self._meter_after_id)
            except Exception:
                pass
            self._meter_after_id = None

        with self._lock:
            self._recording_test = False
            self._monitoring = False
            stream = self._monitor_stream
            self._monitor_stream = None

        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

    def _monitor_callback(
        self, indata: np.ndarray, frames: int, time_info: object, status: sd.CallbackFlags
    ) -> None:
        chunk = indata[:, 0].copy()
        rms = float(np.sqrt(np.mean(np.square(chunk, dtype=np.float32)))) if len(chunk) > 0 else 0.0
        with self._lock:
            self._live_rms = rms
            if self._recording_test:
                self._test_frames.append(chunk)

    def _schedule_meter_tick(self) -> None:
        if not self._monitoring:
            return
        try:
            if not self.parent.winfo_exists():
                return
            with self._lock:
                rms = self._live_rms
            pct = _rms_to_pct(rms)
            db = float(20.0 * np.log10(max(rms, 1e-4)))
            if self._meter_canvas is not None:
                w = max(1, int(self._meter_canvas.winfo_width()))
                h = max(1, int(self._meter_canvas.winfo_height()))
                bar_w = int(w * pct / 100.0)
                self._meter_canvas.delete("all")
                if bar_w > 0:
                    fill_col = self.c["ok"] if pct < 75 else self.c["gold"] if pct < 92 else self.c["danger"]
                    self._meter_canvas.create_rectangle(0, 0, bar_w, h, fill=fill_col, width=0)
            if self._meter_db_lbl is not None:
                tag = "Grabando prueba..." if self._recording_test else "Escuchando nivel"
                self._meter_db_lbl.configure(text=f"{db:5.1f} dBFS  ·  {tag}")
            self._meter_after_id = self.parent.after(60, self._schedule_meter_tick)
        except Exception:
            pass

    def _toggle_test_recording(self) -> None:
        if self._recording_test:
            self._finish_test_recording()
        else:
            self._start_test_recording()

    def _start_test_recording(self) -> None:
        self._stop_playback()
        if not self._monitoring:
            self.start_monitoring()
            if not self._monitoring:
                return
        with self._lock:
            self._test_frames.clear()
            self._recording_test = True
        if self._btn_record is not None:
            self._btn_record.text_str = "Detener grabación"
            self._btn_record.draw(self.c["danger"], self.c["white"])
        self._set_status("Grabando prueba... habla normal y deja 1 s de silencio.")
        self._record_auto_stop_id = self.parent.after(
            int(MAX_TEST_SECONDS * 1000), self._finish_test_recording
        )

    def _finish_test_recording(self) -> None:
        if self._record_auto_stop_id is not None:
            try:
                self.parent.after_cancel(self._record_auto_stop_id)
            except Exception:
                pass
            self._record_auto_stop_id = None

        with self._lock:
            if not self._recording_test:
                return
            self._recording_test = False
            frames = list(self._test_frames)
            self._test_frames.clear()

        if self._btn_record is not None:
            self._btn_record.text_str = "Grabar prueba (8 s)"
            self._btn_record.draw(self.c["accent"], self.c["accent_text"])

        if not frames:
            self._set_status("No se capturó audio.", is_error=True)
            return

        self._raw_buffer = np.concatenate(frames).astype(np.float32)
        self._recompute_processed_buffer()
        dur = len(self._raw_buffer) / float(self.sample_rate)
        self._set_status(f"Prueba lista ({dur:.1f} s). Compara Original vs. Con supresión.")

    def _recompute_processed_buffer(self) -> None:
        if self._raw_buffer is None or len(self._raw_buffer) == 0:
            return
        enabled = bool(self.var_suppression_enabled.get())
        strength = float(self.var_suppression_strength.get())
        self._processed_buffer = process_audio(
            self._raw_buffer,
            sample_rate=self.sample_rate,
            enabled=enabled,
            strength=strength,
        )
        raw_stats = compute_audio_stats(self._raw_buffer, self.sample_rate)
        proc_stats = compute_audio_stats(self._processed_buffer, self.sample_rate)
        self._update_stats_labels(raw_stats, proc_stats)

    def _update_stats_labels(self, raw_s: AudioStats, proc_s: AudioStats) -> None:
        noise_delta = proc_s.noise_floor_db - raw_s.noise_floor_db
        if self._raw_stats_lbl is not None:
            self._raw_stats_lbl.configure(
                text=f"Original      | {raw_s.duration_s:4.1f}s | RMS {raw_s.rms_db:5.1f} dB | Ruido {raw_s.noise_floor_db:5.1f} dB | SNR {raw_s.snr_db:4.1f} dB"
            )
        if self._proc_stats_lbl is not None:
            self._proc_stats_lbl.configure(
                text=f"Con supresión | {proc_s.duration_s:4.1f}s | RMS {proc_s.rms_db:5.1f} dB | Ruido {proc_s.noise_floor_db:5.1f} dB ({noise_delta:+.1f}) | SNR {proc_s.snr_db:4.1f} dB"
            )

    def _play_buffer(self, which: str) -> None:
        buf = self._raw_buffer if which == "raw" else self._processed_buffer
        if buf is None or len(buf) == 0:
            self._set_status("Primero graba un clip de prueba.", is_error=True)
            return
        self._stop_playback()
        label = "original" if which == "raw" else "con supresión"
        try:
            sd.play(buf, samplerate=self.sample_rate, blocking=False)
            self._set_status(f"Reproduciendo audio {label}...")
        except Exception as e:
            self._set_status(f"Error al reproducir: {e}", is_error=True)

    def _stop_playback(self) -> None:
        try:
            sd.stop()
        except Exception:
            pass

    def _run_test_transcription(self) -> None:
        if self._transcribing:
            return
        if self._processed_buffer is None or len(self._processed_buffer) == 0:
            self._set_status("Primero graba un clip de prueba.", is_error=True)
            return
        api_key, stt_model, stt_lang = self.get_groq_credentials()
        if not is_valid_groq_api_key(api_key):
            self._set_status("Configura una clave Groq válida para probar transcripción.", is_error=True)
            return

        self._transcribing = True
        audio_copy = self._processed_buffer.copy()
        self._set_transcript("Transcribiendo con Groq Whisper...", "Enviando...")

        def _worker() -> None:
            try:
                engine = CloudGroqWhisperEngine(
                    api_key=api_key,
                    model=stt_model or "whisper-large-v3",
                    language=stt_lang or "es",
                    sample_rate=self.sample_rate,
                )
                res = engine.transcribe(audio_copy)
                nsp_txt = f"{res.no_speech_prob:.2f}" if res.no_speech_prob is not None else "n/a"
                alp_txt = f"{res.avg_logprob:.2f}" if res.avg_logprob is not None else "n/a"
                meta = f"{res.duration_ms:.0f} ms · no_speech={nsp_txt} · logprob={alp_txt} · filtrados={res.suppressed_segments}"
                body = res.text if res.text else "(Sin voz válida o bloqueado por filtro anti-alucinación)"
            except Exception as exc:
                meta = "Error"
                body = f"No se pudo transcribir: {exc}"
            finally:
                self._transcribing = False

            try:
                self.parent.after(0, lambda: self._set_transcript(body, meta))
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True, name="AudioTestSTT").start()

    def _set_transcript(self, text: str, meta: str) -> None:
        if self._transcript_meta_lbl is not None:
            self._transcript_meta_lbl.configure(text=meta)
        if self._transcript_box is not None:
            self._transcript_box.configure(state="normal")
            self._transcript_box.delete("1.0", tk.END)
            self._transcript_box.insert("1.0", text)
            self._transcript_box.configure(state="disabled")

    def _set_status(self, message: str, is_error: bool = False) -> None:
        if self._status_lbl is not None:
            self._status_lbl.configure(
                text=message,
                fg=self.c["danger"] if is_error else self.c["muted"],
            )
