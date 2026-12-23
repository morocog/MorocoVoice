"""Unit tests for EngineManager, hallucination filters, and vocabulary limits."""

import json
from pathlib import Path

from app.engine.engine_manager import MAX_VOCABULARY_TERMS, load_and_truncate_vocabulary
from app.engine.stt_local import detect_repetitive_loops, is_hallucination


def test_vocabulary_truncation(tmp_path: Path):
    """Verify vocabulary loader strictly enforces the 30-term maximum limit."""
    vocab_file = tmp_path / "vocab_test.json"
    # Create 45 dummy terms
    terms = [f"Term_{i}" for i in range(45)]
    vocab_file.write_text(json.dumps(terms), encoding="utf-8")

    prompt = load_and_truncate_vocabulary(vocab_file)
    extracted = [t.strip() for t in prompt.split(",") if t.strip()]

    assert len(extracted) == MAX_VOCABULARY_TERMS
    assert extracted[0] == "Term_0"
    assert extracted[-1] == "Term_29"


def test_hallucination_fuzzy_blocklist():
    """Verify blocklist matches known subtitle credits."""
    assert is_hallucination("Gracias por ver el video!")
    assert is_hallucination("Subtítulos por la comunidad de amara.org")
    assert is_hallucination("Thank you for watching")
    assert not is_hallucination("Por favor agenda la reunión de operaciones a las 4 pm")


def test_repetitive_loop_detection():
    """Verify repetitive n-gram detection flags looping text."""
    # 4 words repeated 3 times
    loop_text = "esto es una prueba esto es una prueba esto es una prueba"
    assert detect_repetitive_loops(loop_text, min_words=4, min_repeats=3)

    normal_text = "El reporte de operaciones y Workforce Management fue completado exitosamente."
    assert not detect_repetitive_loops(normal_text, min_words=4, min_repeats=3)


def test_vocabulary_post_processing_corrections():
    """Verify deterministic vocabulary post-processor corrects known phonetic slips."""
    from app.engine.engine_manager import apply_vocabulary_post_processing

    vocab = ["GitHub", "Workforce Management", "Antigravity", "Python", "MorocoVoice"]

    # 1. Hard phonetic homophone: gitcop -> GitHub
    raw_1 = "acabo de dictar gitcop y funcionó"
    assert apply_vocabulary_post_processing(raw_1, vocab) == "acabo de dictar GitHub y funcionó"

    # 2. Case normalization
    raw_2 = "sube el repositorio a github"
    assert apply_vocabulary_post_processing(raw_2, vocab) == "sube el repositorio a GitHub"

    # 3. Multi-word phrase matching
    raw_3 = "analizando el área de workforce management en tiempo real"
    assert (
        apply_vocabulary_post_processing(raw_3, vocab)
        == "analizando el área de Workforce Management en tiempo real"
    )

    # 4. Preserve common Spanish words without false positives
    raw_4 = "este reporte es para el equipo"
    assert apply_vocabulary_post_processing(raw_4, vocab) == "este reporte es para el equipo"


def test_engine_manager_compose_initial_prompt():
    """Verify EngineManager merges custom vocabulary and active-window ASR priming context."""
    from unittest.mock import MagicMock

    import numpy as np

    from app.contracts import AppConfig, AudioEngineType, TranscriptionResult
    from app.engine.engine_manager import EngineManager

    cfg = AppConfig(engine=AudioEngineType.LOCAL, groq_api_key="")
    mgr = EngineManager(cfg)
    mgr.initial_prompt = "MorocoVoice, GitHub"

    assert mgr._compose_initial_prompt() == "MorocoVoice, GitHub"
    assert (
        mgr._compose_initial_prompt("Contexto: code - main.py")
        == "MorocoVoice, GitHub. Contexto: code - main.py"
    )

    mgr.initial_prompt = ""
    assert mgr._compose_initial_prompt("Contexto: code - main.py") == "Contexto: code - main.py"

    mgr.initial_prompt = "MorocoVoice"
    mgr.local_engine = MagicMock()
    mgr.local_engine.transcribe.return_value = TranscriptionResult(
        text="hola", language="es", duration_ms=10.0, confidence=1.0, engine=AudioEngineType.LOCAL
    )
    mgr.transcribe(np.zeros(512, dtype=np.float32), context_prompt="Contexto: outlook - Correo")
    mgr.local_engine.transcribe.assert_called_once()
    _, kwargs = mgr.local_engine.transcribe.call_args
    assert kwargs["initial_prompt"] == "MorocoVoice. Contexto: outlook - Correo"

