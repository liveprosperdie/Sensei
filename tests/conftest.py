"""Shared test fixtures.

Every test gets its own private memory folder (notes, daily logs and the
secure-vault copies) so nothing in the suite can read, migrate, write or delete
the user's real memory/.
"""
import os

import pytest


@pytest.fixture(autouse=True)
def _isolated_memory_dir(tmp_path, monkeypatch):
    base = tmp_path / "memory"
    secure = tmp_path / "secure_vault" / "memory"
    monkeypatch.setenv("AKIRA_MEMORY_DIR", str(base))
    try:
        import memory_control
        monkeypatch.setattr(memory_control, "MEMORY_DIR", str(base))
        monkeypatch.setattr(memory_control, "LOGS_DIR", str(base / "logs"))
        monkeypatch.setattr(memory_control, "SECURE_VAULT_MEMORY_DIR", str(secure))
        monkeypatch.setattr(memory_control, "SECURE_LOGS_DIR", str(secure / "logs"))
    except Exception:
        pass
    yield
