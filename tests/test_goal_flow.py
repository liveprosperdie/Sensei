"""Unit tests for goal-flow branch: log redaction, local 8B -c 2048 context trimming."""

from __future__ import annotations

import os
from unittest.mock import patch

import memory_control
import tiered_classifier as tc


def test_memory_logs_omit_action_parameters_in_both_locations(tmp_path, monkeypatch):
    mem_dir = tmp_path / "memory"
    logs_dir = mem_dir / "logs"
    sec_dir = tmp_path / "secure_memory"
    sec_logs = sec_dir / "logs"
    monkeypatch.setattr(memory_control, "MEMORY_DIR", str(mem_dir))
    monkeypatch.setattr(memory_control, "LOGS_DIR", str(logs_dir))
    monkeypatch.setattr(memory_control, "SECURE_VAULT_MEMORY_DIR", str(sec_dir))
    monkeypatch.setattr(memory_control, "SECURE_LOGS_DIR", str(sec_logs))

    secret_param = "super_secret_file_path_12345.docx"
    memory_control.log_turn(
        user_text="open my file",
        assistant_response="Opened it.",
        actions=[
            {"action": "open_file", "parameter": secret_param},
            f"write_clipboard|{secret_param}",
        ],
    )

    for folder in (logs_dir, sec_logs):
        files = list(folder.glob("*.md"))
        assert len(files) == 1
        text = files[0].read_text(encoding="utf-8")
        assert "`open_file`" in text
        assert "`write_clipboard`" in text
        assert secret_param not in text


def test_fit_local_8b_context_trims_oldest_turns_and_keeps_current_utterance():
    sys_prompt = tc._build_local_8b_router_prompt()
    long_turns = ["[RECENT TURNS]"]
    for i in range(40):
        long_turns.append(f"User: old command number {i} " + ("x" * 180))
        long_turns.append(f"Akira: reply number {i} " + ("y" * 180))
    delta = "\n".join(long_turns) + "\n\n[PC STATE] Active: Desktop"
    current = "play lofi on youtube right now"

    fitted = tc._fit_local_8b_context(sys_prompt, current, delta, ctx_limit=2048, max_out=220)
    assert current in fitted
    assert "old command number 0 " not in fitted
    total_chars = len(sys_prompt) + len(fitted)
    assert total_chars <= int((2048 - 220 - 64) * 3.5) + len(current) + 32
