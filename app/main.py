"""Main runtime orchestrator for MorocoVoice.

Initializes Per-Monitor DPI Awareness v2 before importing Tkinter,
enforces single-instance Win32 Mutex, orchestrates staggered warm-up,
and executes graceful shutdown_ordered with safety watchdogs.
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
import tkinter as tk
from ctypes import wintypes
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# CRITICAL DPI AWARENESS: Must execute before any Tkinter / UI imports
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

from app.audio.dsp import process_audio
from app.audio.recorder import AudioRecorder
from app.audio.vad import VoiceActivityDetector
from app.config import is_valid_groq_api_key, load_config
from app.contracts import AppConfig, AppState
from app.engine.engine_manager import EngineManager
from app.llm.context import (
    build_asr_context_prompt,
    get_foreground_app_info,
    get_foreground_window_context,
    get_selected_text,
    is_current_process_elevated,
)
from app.llm.rewriter import SemanticRewriter
from app.logging_setup import setup_logging
from app.platform.environment import describe_restriction, get_security_context
from app.platform.hotkey import HotkeyListener
from app.platform.injector import emergency_restore, inject_text
from app.platform.sounds import play_sound_blip, play_sound_pop
from app.ui.hud import FloatingHUD
from app.ui.settings_window import SettingsModal
from app.ui.tray import SystemTrayManager

logger = setup_logging()

# Win32 Mutex Constants
ERROR_ALREADY_EXISTS = 183
MUTEX_NAME = "Global\\MorocoVoice_SingleInstance_Mutex"


class MorocoVoiceApplication:
    """Central controller coordinating audio capture, VAD, STT, LLM, HUD and injection."""

    def __init__(self, root: tk.Tk, config: AppConfig) -> None:
        self.root = root
        self.config = config
        self._mutex_handle: wintypes.HANDLE | None = None
        self._is_shutting_down = False
        self._worker_lock = threading.Lock()
        self._active_job_id = 0
        self._current_context_prompt = ""

        # Subsystems
        self.hud = FloatingHUD(root, bottom_margin_px=config.hud_bottom_margin_px)
        self.vad = VoiceActivityDetector(
            speech_threshold=0.5, rms_threshold=config.energy_rms_threshold
        )
        self.recorder = AudioRecorder(
            sample_rate=config.sample_rate,
            vad=self.vad,
            max_duration_seconds=config.max_recording_seconds,
            silence_cutoff_seconds=config.silence_threshold_seconds,
            input_device_index=config.input_device_index,
            on_max_duration_reached=self._on_max_recording_reached,
            on_silence_cutoff=self._on_silence_cutoff_reached,
        )
        self.engine_mgr = EngineManager(config)
        self.rewriter = SemanticRewriter(config)
        self.settings_modal = SettingsModal(
            parent=self.root,
            current_config=self.config,
            config_file_path="config.json",
            on_saved=self.reload_config,
        )
        self.tray = SystemTrayManager(
            root=self.root,
            on_shutdown=self.shutdown_ordered,
            on_open_settings=self.open_settings,
            engine_type=config.engine,
            vad_mode=self.vad.get_mode(),
            hotkey_dictation=config.hotkey_dictation,
            hotkey_settings="",
        )
        self.hotkeys = HotkeyListener(
            hotkey_dictation=config.hotkey_dictation,
            hotkey_rewrite=config.hotkey_rewrite,
            hotkey_shutdown="",
            hotkey_diagnostics="",
            hotkey_settings="",
            on_dictate_toggle=self.toggle_dictation,
            on_rewrite_trigger=self.trigger_rewrite,
            on_shutdown_trigger=self.shutdown_ordered,
            on_diagnostics_trigger=None,
            on_settings_trigger=self.open_settings,
        )

    def open_settings(self) -> None:
        """Display the visual settings modal."""
        self.settings_modal.show()

    def reload_config(self, new_config: AppConfig) -> None:
        """Live hot reload of runtime configuration without restarting."""
        self.config = new_config
        self.settings_modal.current_config = new_config
        self.recorder.max_duration_seconds = new_config.max_recording_seconds
        self.recorder.silence_cutoff_seconds = new_config.silence_threshold_seconds
        self.recorder.input_device_index = new_config.input_device_index
        self.hotkeys.update_shortcuts(
            dictation=new_config.hotkey_dictation,
            rewrite=new_config.hotkey_rewrite,
            shutdown="",
            diagnostics="",
            settings="",
        )
        # Cleanly release previous engine resources before instantiating new manager
        old_engine = self.engine_mgr
        self.engine_mgr = EngineManager(new_config)
        del old_engine
        self.rewriter = SemanticRewriter(new_config)
        self.tray.update_status(new_config.engine, self.vad.get_mode(), new_config.hotkey_dictation)
        logger.info("Configuration hot-reloaded successfully in live runtime.")

    def enforce_single_instance(self) -> bool:
        """Enforce single instance execution via Win32 Named Mutex."""
        # VERIFY: CreateMutexW to prevent duplicate overlapping instances
        # Try Global namespace first, then fall back to Local namespace if restricted
        handle = ctypes.windll.kernel32.CreateMutexW(None, True, MUTEX_NAME)
        if not handle:
            local_name = r"Local\MorocoVoice_SingleInstance_Mutex"
            handle = ctypes.windll.kernel32.CreateMutexW(None, True, local_name)
        if not handle:
            logger.error("Failed to create Win32 named mutex in Global and Local namespaces.")
            return False
        last_err = ctypes.windll.kernel32.GetLastError()
        if last_err == ERROR_ALREADY_EXISTS:
            logger.warning("Another instance of MorocoVoice is already running. Exiting.")
            ctypes.windll.kernel32.CloseHandle(handle)
            return False
        self._mutex_handle = handle
        return True

    def start(self) -> None:
        """Perform staggered warm-up and start listener threads."""
        logger.info("Starting MorocoVoice runtime...")

        # Environment gate: detect a restricted security context BEFORE the tray and
        # the hotkey hook fail silently for reasons nothing else can explain.
        is_unrestricted = self._check_security_context()

        # Level 1 Warm-up (blocking 2-5s if local)
        self.engine_mgr.warm_up()

        # Level 2 Warm-up (background LLM probe)
        self.rewriter.start_warmup()

        # Start tray and hotkey listeners
        self.tray.start()
        self.hotkeys.start()
        logger.info("MorocoVoice is live and ready.")

        # Visual confirmation HUD banner on startup (only if not showing a security warning)
        if is_unrestricted:
            hotkey_disp = (self.config.hotkey_dictation or "win+space").upper()
            self.hud.show(
                f"MorocoVoice listo • Dictado: {hotkey_disp}",
                state=AppState.INJECTING,
                duration_ms=3000,
            )

    def _check_security_context(self) -> bool:
        """Warn loudly when Windows will deny the tray icon and/or the input hook.

        A Low-integrity process (or an AppContainer) cannot publish a tray icon
        or observe global keystrokes, yet it starts normally, paints its HUD and
        reports healthy threads - so the app looks fine while being completely
        unusable. Inspecting the token turns that invisible failure into a
        message the user can act on, instead of a silent, baffling dead app.
        """
        try:
            context = get_security_context()
        except Exception as exc:  # pragma: no cover - must never block startup
            logger.debug("Security context check skipped: %s", exc)
            return True

        logger.info(
            "Security context: integrity=%s (0x%04X), app_container=%s, elevated=%s",
            context.integrity_name,
            context.integrity_rid,
            context.is_app_container,
            context.is_elevated,
        )
        if context.supports_tray_and_hooks:
            return True

        app_folder = Path(__file__).resolve().parent.parent
        logger.error(describe_restriction(context, app_folder))
        self.hud.show(
            "Entorno restringido: ejecuta diagnostico.bat",
            state=AppState.ERROR,
            duration_ms=9000,
        )
        return False

    def toggle_dictation(self) -> None:
        """Toggle recording state on configured dictation shortcut press (default Win+Space)."""
        if self._is_shutting_down:
            return

        if self.recorder.is_recording:
            # Stop recording and process
            play_sound_pop()
            audio_buffer = self.recorder.stop()
            if len(audio_buffer) == 0:
                self.root.after(0, self.hud.hide)
                return

            self._dispatch_hud(AppState.PROCESSING, "Procesando audio...")
            self._enqueue_processing(audio_buffer, context_prompt=self._current_context_prompt)
        else:
            # Check UIPI elevation of target window before starting
            app_name, pid, is_target_elev = get_foreground_app_info()
            if is_target_elev and not is_current_process_elevated():
                logger.warning("Target app %s is elevated. UIPI prevents injection.", app_name)
                self._dispatch_uipi_alert()
                return

            try:
                win_ctx = get_foreground_window_context()
                self._current_context_prompt = build_asr_context_prompt(
                    window_title=win_ctx.get("window_title", ""),
                    process_name=win_ctx.get("process_name", app_name),
                    window_class=win_ctx.get("window_class", ""),
                )
            except Exception as ctx_exc:
                logger.debug("ASR context capture skipped: %s", ctx_exc)
                self._current_context_prompt = build_asr_context_prompt(process_name=app_name)

            play_sound_blip()
            self._dispatch_hud(AppState.RECORDING, "Escuchando...")
            try:
                self.recorder.start()
            except Exception as e:
                logger.error("Failed to start audio recording: %s", e)
                self._dispatch_hud(
                    AppState.ERROR,
                    "Error de micrófono: verifica que esté conectado",
                    duration_ms=2500,
                )

    def _on_max_recording_reached(self) -> None:
        """Callback when recording hits configured max duration hard limit."""
        logger.info("Auto-cutoff reached (max duration limit). Stopping recording.")
        play_sound_pop()
        audio_buffer = self.recorder.stop()
        if len(audio_buffer) == 0:
            self.root.after(0, self.hud.hide)
            return

        self._dispatch_hud(
            AppState.PROCESSING,
            f"Límite de {self.config.max_recording_seconds} s alcanzado; procesando...",
        )
        self._enqueue_processing(audio_buffer, context_prompt=self._current_context_prompt)

    def _on_silence_cutoff_reached(self) -> None:
        """Callback when VAD detects silence_threshold_seconds of silence after speech."""
        logger.info("VAD silence cutoff reached. Auto-stopping recording.")
        play_sound_pop()
        audio_buffer = self.recorder.stop()
        if len(audio_buffer) == 0:
            self.root.after(0, self.hud.hide)
            return

        self._dispatch_hud(AppState.PROCESSING, "Procesando...")
        self._enqueue_processing(audio_buffer, context_prompt=self._current_context_prompt)

    def _enqueue_processing(self, audio_buffer, context_prompt: str = "") -> None:
        """Queue worker thread for STT and text injection with LIFO replacement policy."""
        with self._worker_lock:
            self._active_job_id += 1
            current_job = self._active_job_id

        def _worker() -> None:
            if len(audio_buffer) == 0:
                self.root.after(0, self.hud.hide)
                return

            try:
                # Step 0: Optional lightweight DSP noise suppression (high-pass + STFT)
                processed_audio = process_audio(
                    audio_buffer,
                    sample_rate=self.config.sample_rate,
                    enabled=self.config.noise_suppression_enabled,
                    strength=self.config.noise_suppression_strength,
                )

                # Step 1: STT
                try:
                    transcription = self.engine_mgr.transcribe(
                        processed_audio, context_prompt=context_prompt
                    )
                except Exception as e:
                    logger.error("Transcription error in worker: %s", e)
                    self._dispatch_hud(
                        AppState.ERROR,
                        "Error de transcripción: revisa tu conexión o clave API",
                        duration_ms=2500,
                    )
                    return

                # Check if canceled by newer job
                with self._worker_lock:
                    if current_job != self._active_job_id:
                        logger.info("Discarding stale job %d in favor of newer request.", current_job)
                        self.root.after(0, self.hud.hide)
                        return

                raw_text = transcription.text.strip()
                if not raw_text:
                    logger.info("No speech detected or output suppressed by hallucination filter.")
                    self._dispatch_hud(AppState.IDLE, "No se detectó voz", duration_ms=1800)
                    return

                # Step 2: Contextual Semantic Refinement with graceful raw fallback
                app_name, _, _ = get_foreground_app_info()
                try:
                    refined_text = self.rewriter.refine_dictation(raw_text, app_name)
                except Exception as e:
                    logger.warning("Refinement failed, falling back to raw transcript: %s", e)
                    refined_text = raw_text

                # Step 3: Injection
                self._dispatch_hud(AppState.INJECTING, "Escribiendo...")
                try:
                    inject_text(refined_text, restore_delay_ms=self.config.clipboard_restore_delay_ms)
                except Exception as e:
                    logger.error("Injection error: %s", e)
                    self._dispatch_hud(AppState.ERROR, "No se pudo pegar el texto", duration_ms=2500)
                    return

                # Complete and hide HUD
                time.sleep(0.4)
                self.root.after(0, self.hud.hide)

            except Exception as unhandled_e:
                logger.error("Unhandled error in AudioWorker: %s", unhandled_e, exc_info=True)
                self._dispatch_hud(AppState.ERROR, "Error inesperado", duration_ms=2500)

        threading.Thread(target=_worker, daemon=True, name="AudioWorker").start()

    def trigger_rewrite(self) -> None:
        """Process contextual rewrite on Ctrl+Shift+Space."""
        if self._is_shutting_down:
            return

        app_name, pid, is_target_elev = get_foreground_app_info()
        if is_target_elev and not is_current_process_elevated():
            logger.warning("Target app %s is elevated. UIPI prevents rewrite.", app_name)
            self._dispatch_uipi_alert()
            return

        def _rewrite_pipeline() -> None:
            # 60ms grace pause ensures physical keypress release before synthetic Ctrl+C
            time.sleep(0.06)
            selected_text = get_selected_text()
            if not selected_text:
                logger.info("No text was selected for contextual rewrite.")
                self._dispatch_hud(AppState.ERROR, "Selecciona texto primero", duration_ms=2000)
                return

            play_sound_blip()
            self._dispatch_hud(AppState.PROCESSING, "Reescribiendo...")

            try:
                res = self.rewriter.rewrite_selection(selected_text, app_name)
                if res.success and res.rewritten_text:
                    self._dispatch_hud(AppState.INJECTING, "Reemplazando...")
                    play_sound_pop()
                    inject_text(res.rewritten_text, restore_delay_ms=self.config.clipboard_restore_delay_ms)
                    time.sleep(0.4)
                    self.root.after(0, self.hud.hide)
                else:
                    self._dispatch_hud(AppState.ERROR, "Error al reescribir", duration_ms=2500)
            except Exception as e:
                logger.error("Unhandled error in RewriteWorker: %s", e, exc_info=True)
                self._dispatch_hud(AppState.ERROR, "Error al reescribir", duration_ms=2500)

        threading.Thread(target=_rewrite_pipeline, daemon=True, name="RewritePipeline").start()

    def _dispatch_hud(
        self, state: AppState, text: str, duration_ms: int | None = None
    ) -> None:
        """Thread-safe HUD update routed to Tkinter main thread."""
        self.root.after(
            0, lambda: self.hud.show(text=text, state=state, duration_ms=duration_ms)
        )

    def _dispatch_uipi_alert(self) -> None:
        """Thread-safe UIPI alert display."""
        self.root.after(0, self.hud.show_uipi_alert)

    def shutdown_ordered(self) -> None:
        """Execute ordered graceful shutdown protocol with 2.0s watchdog."""
        if self._is_shutting_down:
            return
        self._is_shutting_down = True
        logger.info("Shutdown protocol initiated.")

        # Watchdog thread: force exit if process hangs after 2.0 seconds
        def _watchdog() -> None:
            time.sleep(2.0)
            logger.warning("Watchdog timer expired (2.0s). Forcing clean process exit.")
            os._exit(0)

        threading.Thread(target=_watchdog, daemon=True, name="ShutdownWatchdog").start()

        # Step 1: Emergency clipboard restoration
        emergency_restore()

        # Step 2: Stop global hotkey listener
        self.hotkeys.stop()

        # Step 3: Stop audio recording
        if self.recorder.is_recording:
            self.recorder.stop()

        # Step 4: Stop tray icon
        self.tray.stop()

        # Step 5: Release Win32 Mutex
        if self._mutex_handle:
            ctypes.windll.kernel32.ReleaseMutex(self._mutex_handle)
            ctypes.windll.kernel32.CloseHandle(self._mutex_handle)
            self._mutex_handle = None

        # Step 6: Quit Tkinter loop
        try:
            self.root.after(0, self.root.quit)
        except Exception:
            pass


# Backward compatibility alias
VoiceFlowApplication = MorocoVoiceApplication


def main() -> None:
    """Bootstrap MorocoVoice application."""
    config = load_config()

    root = tk.Tk()
    app = MorocoVoiceApplication(root, config)

    if not app.enforce_single_instance():
        sys.exit(0)

    app.start()
    # Show settings modal on first run if no valid API key is configured
    if not is_valid_groq_api_key(config.groq_api_key):
        app.open_settings()
    try:
        root.mainloop()
    except KeyboardInterrupt:
        app.shutdown_ordered()


if __name__ == "__main__":
    main()
