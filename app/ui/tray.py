"""System tray icon subsystem using pystray in a dedicated background thread.

Ensures non-blocking execution alongside Tkinter main loop with thread-safe callbacks.
"""

from __future__ import annotations

import atexit
import ctypes
import threading
import time
import tkinter as tk
from collections.abc import Callable

import pystray
from PIL import Image, ImageDraw

from app import __version__
from app.contracts import AudioEngineType, VADMode
from app.logging_setup import get_logger, open_log_in_notepad

logger = get_logger("tray")


def create_tray_icon_image() -> Image.Image:
    """Load the HD earthy vintage microphone icon for the system tray, with procedural fallback."""
    from pathlib import Path

    icon_png = Path(__file__).resolve().parent / "morocovoice_icon.png"
    if icon_png.exists():
        try:
            return Image.open(icon_png).convert("RGBA")
        except Exception:
            pass

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Fallback warm espresso & terracotta bronze badge
    draw.ellipse([2, 2, 62, 62], fill="#1B1714", outline="#C97A4B", width=3)
    draw.rounded_rectangle([25, 14, 39, 36], radius=7, fill="#E09A6C")
    draw.arc([18, 22, 46, 42], start=0, end=180, fill="#F3ECE4", width=3)
    draw.line([32, 42, 32, 52], fill="#F3ECE4", width=3)
    draw.line([22, 52, 42, 52], fill="#F3ECE4", width=3)
    return img


def _instrument_pystray() -> None:
    """Make both of pystray's silent Win32 failures visible, and non-fatal.

    1. ``ChangeWindowMessageFilterEx`` - pystray calls it while creating its
       hidden window, purely so an *elevated* process keeps receiving
       WM_TASKBARCREATED after an Explorer restart. On hardened /
       domain-managed machines it can fail with ``WinError 5 (Access Denied)``.
       pystray does not guard it, so the whole tray thread died and the app
       ended up with no tray icon and no way to reach its Settings menu. The
       opt-in is unnecessary for a non-elevated process, so the failure is
       downgraded to a warning instead of being fatal.

    2. ``Shell_NotifyIcon`` - pystray declares it WITHOUT an errcheck, so if
       Windows refuses to add the icon the call fails completely silently and
       ``icon.visible`` still reports True. We attach a reporting errcheck so a
       rejection is logged instead of leaving the user staring at an empty
       notification area.
    """
    try:
        from pystray._util import win32 as pystray_win32
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("pystray win32 backend unavailable, nothing to patch: %s", exc)
        return

    NIM_ADD = 0x00000000

    def _tolerant_errcheck(result, func, arguments):
        if not result:
            try:
                detail = str(ctypes.WinError())
            except Exception:
                detail = "WinError desconocido"
            logger.warning(
                "ChangeWindowMessageFilterEx was denied by Windows (%s). "
                "Continuing without the elevated-explorer-restart opt-in.",
                detail,
            )
        return result

    def _notify_errcheck(result, func, arguments):
        # Only NIM_ADD matters: NIM_DELETE legitimately fails for an icon that
        # was never added, and NIM_MODIFY is a best-effort cosmetic refresh.
        if not result and arguments and arguments[0] == NIM_ADD:
            try:
                detail = str(ctypes.WinError())
            except Exception:
                detail = "WinError desconocido"
            logger.error(
                "Shell_NotifyIcon(NIM_ADD) FAILED (%s). Windows rejected the tray "
                "icon, so it will NOT appear in the notification area. Dictation "
                "still works; run diagnostico.bat to inspect security context and logs. "
                "If the notification area is simply hiding the "
                "icon, enable it in Configuracion > Personalizacion > Barra de "
                "tareas > Otros iconos. See docs/TROUBLESHOOTING.md.",
                detail,
            )
        return result

    try:
        pystray_win32.ChangeWindowMessageFilterEx.errcheck = _tolerant_errcheck
        logger.debug("pystray UIPI opt-in failure made non-fatal.")
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Could not relax pystray errcheck: %s", exc)

    try:
        pystray_win32.Shell_NotifyIcon.errcheck = _notify_errcheck
        logger.debug("pystray Shell_NotifyIcon failures will now be reported.")
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Could not instrument Shell_NotifyIcon: %s", exc)

    try:
        import pystray._win32 as pystray_win32_icon

        WM_LBUTTONUP = 0x0202
        WM_LBUTTONDBLCLK = 0x0203

        orig_on_notify = getattr(pystray_win32_icon.Icon, "_on_notify", None)
        if orig_on_notify:
            def _patched_on_notify(self_icon, wparam, lparam):
                # Route both left double-click (WM_LBUTTONDBLCLK) and single click (WM_LBUTTONUP) to default action
                if lparam in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    self_icon()
                else:
                    orig_on_notify(self_icon, wparam, lparam)

            pystray_win32_icon.Icon._on_notify = _patched_on_notify
            logger.debug("pystray Win32 double-click and click handling instrumented successfully.")
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Could not patch pystray _on_notify: %s", exc)


class SystemTrayManager:
    """Manages pystray icon lifecycle in a dedicated thread."""

    def __init__(
        self,
        root: tk.Tk,
        on_shutdown: Callable[[], None],
        on_open_settings: Callable[[], None] | None = None,
        engine_type: AudioEngineType = AudioEngineType.CLOUD,
        vad_mode: VADMode = VADMode.SILERO,
        hotkey_dictation: str = "win+space",
        hotkey_settings: str = "",
    ) -> None:
        self.root = root
        self.on_shutdown = on_shutdown
        self.on_open_settings = on_open_settings
        self.engine_type = engine_type
        self.vad_mode = vad_mode
        self.hotkey_dictation = hotkey_dictation
        self.hotkey_settings = hotkey_settings

        self.icon: pystray.Icon | None = None
        self._thread: threading.Thread | None = None
        self._last_settings_open_time = 0.0

    def start(self) -> None:
        """Launch the system tray icon loop inside a daemon thread."""
        _instrument_pystray()

        image = create_tray_icon_image()
        menu = pystray.Menu(
            pystray.MenuItem(f"MorocoVoice v{__version__}", None, enabled=False),
            pystray.MenuItem(self._get_engine_label, None, enabled=False),
            pystray.MenuItem(self._get_vad_label, None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("⚙️ Configuración...", self._on_settings_clicked, default=True),
            pystray.MenuItem("Abrir registro (logs)", self._on_open_logs),
            pystray.MenuItem("Salir", self._on_exit_clicked),
        )

        self.icon = pystray.Icon(
            name="MorocoVoice",
            icon=image,
            title=f"MorocoVoice: Dictado ({self.hotkey_dictation})",
            menu=menu,
        )

        def _run_tray() -> None:
            def _on_ready(icon: pystray.Icon) -> None:
                # CRITICAL: pystray only performs its default setup (which sets
                # visible = True) when NO custom setup callback is given. Since we
                # pass one, we must publish the icon ourselves or it never shows.
                try:
                    icon.visible = True
                except Exception as exc:
                    logger.error("Could not publish the tray icon: %s", exc, exc_info=True)
                    return
                logger.info(
                    "System tray icon is now visible in the notification area (visible=%s).",
                    icon.visible,
                )

            try:
                self.icon.run(setup=_on_ready)
            except Exception as exc:
                logger.error(
                    "System tray icon FAILED and is now unavailable (no Settings/Exit "
                    "menu next to the clock). The application keeps working for dictation; "
                    "run diagnostico.bat or edit config.json directly. Cause: %s",
                    exc,
                    exc_info=True,
                )

        self._thread = threading.Thread(target=_run_tray, daemon=True, name="TrayThread")
        self._thread.start()
        atexit.register(self.stop)
        logger.info("System tray icon started in daemon thread with atexit ghost protection.")

        def _send_welcome_toast() -> None:
            time.sleep(1.0)
            if self.icon:
                try:
                    self.icon.notify(
                        title="MorocoVoice listo 🎙️",
                        message=f"Presiona {self.hotkey_dictation} para dictar o haz clic en el icono para abrir Configuración.",
                    )
                except Exception:
                    pass

        threading.Thread(target=_send_welcome_toast, daemon=True, name="WelcomeToast").start()

    def _get_engine_label(self, item: pystray.MenuItem) -> str:
        return f"Motor: {self.engine_type.value}"

    def _get_vad_label(self, item: pystray.MenuItem) -> str:
        if self.vad_mode == VADMode.SILERO:
            return "VAD: Silero (ONNX)"
        return "VAD: RMS (degradado)"

    def update_status(self, engine: AudioEngineType, vad: VADMode, hotkey_dictation: str | None = None) -> None:
        """Update displayed menu status labels and shortcuts."""
        self.engine_type = engine
        self.vad_mode = vad
        if hotkey_dictation:
            self.hotkey_dictation = hotkey_dictation
        if self.icon:
            self.icon.title = f"MorocoVoice: Dictado ({self.hotkey_dictation})"
            self.icon.update_menu()

    def _on_settings_clicked(self, icon: pystray.Icon, item: pystray.MenuItem) -> None:
        now = time.perf_counter()
        if now - self._last_settings_open_time < 0.35:
            return
        self._last_settings_open_time = now
        if self.on_open_settings:
            self.root.after(0, self.on_open_settings)

    def _on_open_logs(self, icon: pystray.Icon, item: pystray.MenuItem) -> None:
        open_log_in_notepad()

    def _on_exit_clicked(self, icon: pystray.Icon, item: pystray.MenuItem) -> None:
        # Tkinter thread-safe dispatch
        self.root.after(0, self.on_shutdown)

    def stop(self) -> None:
        """Stop tray icon and purge from Windows notification area."""
        icon = self.icon
        self.icon = None
        if icon:
            try:
                icon.stop()
                logger.info("System tray icon stopped and unregistered from notification area.")
            except Exception as e:
                logger.warning("Error stopping tray icon: %s", e)
