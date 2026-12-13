"""
起動・導入スクリプトの約束を固定するテスト。

仕様（CLAUDE.md「実機固有の事情」、README「会社側の導入」）:
- Python は 3.14（自宅の Mac・会社の Windows とも 3.14.9。.python-version）。アプリは常に .venv の Python で動かす。
- 会社の Windows には uv が無い。install_company.bat が Python 3.14 を py -3.14 → python の順に探し、
  .venv を作って（3.14 で動かない venv は作り直す）requirements.lock をハッシュ検証付きで入れる。
  システムの python へ直接入れることはしない。
- start_patch_app.bat は .venv の Python だけで起動し、.venv が無ければ install_company.bat を呼ぶ。
- .bat は ASCII のみ・CRLF（日本語コードページの cmd.exe が誤解釈しないように）。
- 起動スクリプトはブリッジ自身のポートを PORT ではなく BRIDGE_PORT に入れる（PORT は子のアプリへ引き継がれ、
  PORT を見るアプリがブリッジの 17345 で起動しようとして失敗するため）。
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
    # 前のブリッジを止めるときに、そこから起動したアプリのサーバーを巻き込まない
    assert "taskkill /PID %%P /F" in script
    assert not re.search(r"^\s*taskkill\b.*\s/T\b", script, re.MULTILINE | re.IGNORECASE)


def test_mac_command_rebuilds_non_314_venv_with_uv() -> None:
    script = (ROOT / "start_patch_app.command").read_text(encoding="utf-8")

    assert "sys.version_info[:2] == (3, 14)" in script
    assert "uv sync --frozen --extra dev" in script
    assert 'exec .venv/bin/python -m rep_patch "$@"' in script


def _runtime_packages_from_uv_lock() -> dict[str, dict]:
    """uv.lock から、本体の実行時依存（dev を除く）を全プラットフォーム分たどる。"""
    import tomllib

    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    packages = {p["name"]: p for p in lock["package"]}
    project = packages["myao-patch-bridge"]
    found: dict[str, dict] = {}
    pending = [d["name"] for d in project.get("dependencies", [])]
    while pending:
        name = pending.pop()
        if name in found:
            continue
        found[name] = packages[name]
        pending.extend(d["name"] for d in packages[name].get("dependencies", []))
    return found


def _requirements_lock_entries() -> dict[str, tuple[str, str, set[str]]]:
    text = (ROOT / "requirements.lock").read_text(encoding="utf-8")
    entries: dict[str, tuple[str, str, set[str]]] = {}
    for block in re.split(r"\n(?=[A-Za-z0-9])", text):
        head = re.match(r"([A-Za-z0-9_.-]+)==(\S+)(?:\s*;\s*([^\\\n]+?))?\s*\\", block)
        if head:
            name = head.group(1).lower()
            entries[name] = (head.group(2), (head.group(3) or "").strip(), set(re.findall(r"sha256:([0-9a-f]{64})", block)))
    return entries


def test_requirements_lock_covers_every_platform_in_uv_lock() -> None:
    """Mac で作ったロックでも、Windows でだけ要る依存（click の colorama など）が抜けないこと。

    抜けると会社の Windows で install_company.bat の pip install --require-hashes が止まる。
    requirements.lock は `uv pip compile ... --universal` で作る（docs/development.md）。
    """
    expected = _runtime_packages_from_uv_lock()
    entries = _requirements_lock_entries()

    assert set(entries) == set(expected)
    for name, package in expected.items():
        version, _marker, hashes = entries[name]
        assert version == package["version"], name
        lock_hashes = {a["hash"].removeprefix("sha256:") for a in package.get("wheels", [])}
        if "sdist" in package:
            lock_hashes.add(package["sdist"]["hash"].removeprefix("sha256:"))
        assert lock_hashes <= hashes, name

    assert entries["colorama"][1] == "sys_platform == 'win32'"


def test_launchers_do_not_set_port_variable() -> None:
    bat = _read_batch("start_patch_app.bat")
    command = (ROOT / "start_patch_app.command").read_text(encoding="utf-8")

    assert 'set "BRIDGE_PORT=17345"' in bat
    assert not re.search(r'set\s+"?PORT=', bat, re.IGNORECASE)
    assert "%PORT%" not in bat
    assert "BRIDGE_PORT=17345" in command
    assert not re.search(r"^\s*(export\s+)?PORT=", command, re.MULTILINE)
    assert not re.search(r"\$\{?PORT\b", command)
