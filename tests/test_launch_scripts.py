"""
起動・導入スクリプトの約束を固定するテスト。

仕様（CLAUDE.md「実機固有の事情」、README「会社側の導入」）:
- Python は 3.14（自宅の Mac・会社の Windows とも 3.14.9。.python-version）。アプリは常に .venv の Python で動かす。
- 会社の Windows には uv が無い。install_company.bat が Python 3.14 を py -3.14 → python の順に探し、
  .venv を作って（3.14 で動かない venv は作り直す）requirements.lock をハッシュ検証付きで入れる。
  システムの python へ直接入れることはしない。
- start_patch_app.bat は .venv の Python だけで起動し、.venv が無ければ install_company.bat を呼ぶ。
- .bat は ASCII のみ・CRLF（日本語コードページの cmd.exe が誤解釈しないように）。
- Mac の start_patch_app.command も .venv の Python で起動し、3.14 で動かなければ uv sync で作り直す。

Windows で実際に動くかはこの Mac では確かめられないので、ここでは内容の約束だけを確かめる。
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BATCH_FILES = ("install_company.bat", "start_patch_app.bat")


def _read_batch(name: str) -> str:
    raw = (ROOT / name).read_bytes()
    assert b"\n" not in raw.replace(b"\r\n", b""), f"{name} に LF だけの改行があります"
    raw.decode("ascii")  # ASCII 以外が入っていれば UnicodeDecodeError で落ちる
    return raw.decode("ascii")


def _assert_goto_targets_exist(script: str) -> None:
    labels = {line.strip()[1:].lower() for line in script.splitlines() if line.strip().startswith(":")}
    targets = {line.strip().split(":")[-1].lower() for line in script.splitlines() if "goto :" in line.lower()}
    assert targets <= labels


def test_batch_files_are_ascii_and_crlf() -> None:
    for name in BATCH_FILES:
        _read_batch(name)


def test_python_version_is_314() -> None:
    assert (ROOT / ".python-version").read_text(encoding="utf-8").strip() == "3.14.9"


def test_install_company_creates_python314_venv_and_installs_hashed_lock() -> None:
    script = _read_batch("install_company.bat")

    # Python 3.14 を py ランチャー → python の順に探し、uv には頼らない
    assert script.index("py -3.14") < script.index('set "PY_CMD=python"')
    assert "sys.version_info[:2] == (3, 14)" in script
    assert not re.search(r"^\s*uv\s", script, re.MULTILINE | re.IGNORECASE)

    # .venv を作り直してでも使い、システムの python へは入れない
    assert "%PY_CMD% -m venv --clear .venv" in script
    assert 'set "PYTHON_EXE=python"' not in script
    assert "Installing directly into system Python" not in script

    assert '"%VENV_PY%" -m pip install --require-hashes -r requirements.lock' in script
    assert "/nopause" in script
    _assert_goto_targets_exist(script)


def test_start_patch_app_uses_venv_only() -> None:
    script = _read_batch("start_patch_app.bat")

    assert 'set "PYTHON_EXE=%~dp0.venv\\Scripts\\python.exe"' in script
    assert 'call "%~dp0install_company.bat" /nopause' in script
    assert 'set "PYTHON_EXE=python"' not in script
    assert '"%PYTHON_EXE%" -m rep_patch %*' in script


def test_mac_command_rebuilds_non_314_venv_with_uv() -> None:
    script = (ROOT / "start_patch_app.command").read_text(encoding="utf-8")

    assert "sys.version_info[:2] == (3, 14)" in script
    assert "uv sync --frozen --extra dev" in script
    assert 'exec .venv/bin/python -m rep_patch "$@"' in script
