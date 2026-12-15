from __future__ import annotations

import ast
from pathlib import Path


def test_phase_12_5_chat_lifecycle_acceptance_script_parses():
    root = Path(__file__).resolve().parents[1]
    source = root / "scripts" / "acceptance" / "phase_12_5_chat_lifecycle.py"
    ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
