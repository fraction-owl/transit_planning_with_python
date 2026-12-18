"""Regression tests for the helper audit's choice of canonical definitions."""

from pathlib import Path

import pytest

from dev_tools import audit_helper_functions as audit


def test_duplicate_names_stop_before_auto_fix(tmp_path: Path, monkeypatch, caplog) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(audit, "AUTO_FIX", True)
    utils = tmp_path / "utils"
    utils.mkdir()
    (utils / "first.py").write_text("def shared(): return 1\n", encoding="utf-8")
    (utils / "second.py").write_text("def shared(): return 2\n", encoding="utf-8")
    script = tmp_path / "script.py"
    original = "def shared(): return 3\n"
    script.write_text(original, encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        audit.main()

    assert exc.value.code == 2
    assert "shared" in caplog.text
    assert "first.py" in caplog.text
    assert "second.py" in caplog.text
    assert script.read_text(encoding="utf-8") == original
    assert not script.with_suffix(".py.bak").exists()


def test_distinct_canonical_names_are_collected(tmp_path: Path) -> None:
    first = tmp_path / "first.py"
    second = tmp_path / "second.py"
    first.write_text("def one(): return 1\n", encoding="utf-8")
    second.write_text("def two(): return 2\n", encoding="utf-8")

    funcs, files = audit._collect_canonical_funcs(tmp_path)

    assert set(funcs) == {"one", "two"}
    assert files == {first, second}
