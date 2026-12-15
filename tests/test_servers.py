"""
サーバーの管理（Myao Control）のテスト

仕様:
- test_start_and_stop_server: 起動スクリプトを切り離して起動し、ポートの応答で running、ログに出力が残り、停止でポートが閉じる
- test_new_manager_sees_and_stops_running_server: myao-patch-bridge を再起動しても（管理クラスを作り直しても）、
  ポートで動いていると分かり、待ち受けているプロセスを止められる
- test_failed_start_is_reported_as_error: 起動スクリプトが失敗したら error と終了コードを知らせ、自動では起こし直さない
- test_missing_script_is_unavailable: フォルダや起動スクリプトが無いサーバーは unavailable で、起動を拒否する
- test_unused_server_port_is_left_alone: この PC で使わないサーバー（起動スクリプトの指定が無い、フォルダが無い）のポートで
  別のソフトが待ち受けていても、unavailable のままで、停止・全部を止めるで止めない
- test_default_servers_and_overrides:既定のサーバー一覧に設定ファイルの上書きが重なり、enabled=false で外れる
- test_server_settings_reject_script_paths: 起動スクリプトにフォルダを含む名前や、スクリプト以外を指定できない
- test_servers_cannot_be_changed_from_settings_api: 設定画面のAPIからは servers を変えられない
- test_server_api_requires_token_and_returns_log: 起動・停止APIはトークンが要り、一覧とログを返す
- test_paused_stops_and_restarts_servers_of_the_repository: パッチの適用の間、そのフォルダから動いているサーバーだけを止め、抜けるときに起動し直す。止まっていたものは起動しない
- test_parse_netstat_listeners: Windows の netstat の出力から、そのポートで待ち受けるプロセスIDを取り出す
- test_decode_log_falls_back_to_cp932: Windows の cmd.exe の出力（シフトJIS）も、UTF-8 の行と混ざっていても読める
- test_child_env_makes_python_write_utf8: 子の Python は UTF-8 で出力する（ログへ向けた cp932 では出せない文字で落ちないように）
- test_script_command_follows_shebang: Mac/Linux では起動・停止スクリプトを先頭の #! の処理系で実行する
  （#!/bin/zsh なら zsh、#!/usr/bin/env bash なら env bash）。#! が無い、または処理系が無ければ bash
- test_zsh_start_script_runs_with_zsh: #!/bin/zsh の起動スクリプト（zsh だけの ${0:A:h} で隣のファイルを読む）が起動できる
  （redmine_test の start_redmine.sh が bash で実行されて失敗していた）
- test_child_env_drops_port: 子のアプリへ PORT と BRIDGE_PORT を渡さない（PORT を見るアプリがブリッジの 17345 で起動しようとして失敗するため）。
  ほかの環境変数はそのまま渡す
"""
from __future__ import annotations

import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from helpers import auth_headers, make_client
from rep_patch.config import Settings, SettingsStore
from rep_patch.errors import RepPatchError
from rep_patch.servers import (
    DEFAULT_SERVERS,
    ServerManager,
    _child_env,
    decode_log,
    parse_netstat_listeners,
    port_is_open,
    script_command,
    server_configs,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="テストの起動スクリプトは bash で書いている")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _demo_settings(tmp_path: Path, script_body: str, port: int, **extra: object) -> Settings:
    apps = tmp_path / "apps"
    (apps / "demo").mkdir(parents=True)
    (apps / "demo" / "start.sh").write_text(script_body, encoding="utf-8")
    disabled = {config.server_id: {"enabled": False} for config in DEFAULT_SERVERS}
    return Settings(
        mode="home",
        apps_root=str(apps),
        servers={
            **disabled,
            "demo": {"display_name": "デモ", "folder": "demo", "port": port, "mac_start": "start.sh", **extra},
        },
    )


def _http_server_script(port: int) -> str:
    return f'echo "demo starting"\nexec "{sys.executable}" -m http.server {port} --bind 127.0.0.1\n'


def _wait_state(manager: ServerManager, settings: Settings, state: str, timeout: float = 20) -> dict:
    deadline = time.time() + timeout
    while True:
        current = manager.list(settings)[0]
        if current["state"] == state or time.time() > deadline:
            return current
        time.sleep(0.2)


def test_start_and_stop_server(tmp_path: Path) -> None:
    port = _free_port()
    settings = _demo_settings(tmp_path, _http_server_script(port), port)
    manager = ServerManager(tmp_path / "logs")
    assert manager.list(settings)[0]["state"] == "stopped"

    started = manager.start(settings, "demo")
    assert started["state"] in ("starting", "running")
    assert _wait_state(manager, settings, "running")["state"] == "running"
    # 動いているものをもう一度起動しても、二重に起動しない
    assert manager.start(settings, "demo")["state"] == "running"
    log = manager.log_tail(settings, "demo")["lines"]
    assert any("demo starting" in line for line in log)

    stopped = manager.stop(settings, "demo")
    assert stopped["state"] == "stopped"
    assert not port_is_open(port)


def test_new_manager_sees_and_stops_running_server(tmp_path: Path) -> None:
    port = _free_port()
    settings = _demo_settings(tmp_path, _http_server_script(port), port)
    first = ServerManager(tmp_path / "logs")
    first.start(settings, "demo")
    assert _wait_state(first, settings, "running")["state"] == "running"

    second = ServerManager(tmp_path / "logs")
    assert second.list(settings)[0]["state"] == "running"
    assert second.stop(settings, "demo")["state"] == "stopped"
    assert not port_is_open(port)


def test_failed_start_is_reported_as_error(tmp_path: Path) -> None:
    port = _free_port()
    settings = _demo_settings(tmp_path, 'echo "Traceback: boom"\nexit 3\n', port)
    manager = ServerManager(tmp_path / "logs")
    manager.start(settings, "demo")
    current = _wait_state(manager, settings, "error")
    assert current["state"] == "error"
    assert "終了コード 3" in current["message"]
    assert any("boom" in line for line in manager.log_tail(settings, "demo")["lines"])
    time.sleep(0.5)
    assert manager.list(settings)[0]["state"] == "error"  # 起こし直さない


def test_missing_script_is_unavailable(tmp_path: Path) -> None:
    port = _free_port()
    settings = _demo_settings(tmp_path, "exit 0\n", port, mac_start="missing.sh")
    manager = ServerManager(tmp_path / "logs")
    current = manager.list(settings)[0]
    assert current["state"] == "unavailable"
    assert "missing.sh" in current["message"]
    with pytest.raises(RepPatchError):
        manager.start(settings, "demo")
    assert manager.start_all(settings)[0]["state"] == "unavailable"


@pytest.mark.parametrize("extra", [{"mac_start": ""}, {"folder": "not-installed"}])
def test_unused_server_port_is_left_alone(tmp_path: Path, extra: dict[str, str]) -> None:
    port = _free_port()
    settings = _demo_settings(tmp_path, "exit 0\n", port, **extra)
    manager = ServerManager(tmp_path / "logs")
    other = subprocess.Popen([sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"])
    try:
        deadline = time.time() + 20
        while not port_is_open(port) and time.time() < deadline:
            time.sleep(0.1)
        assert port_is_open(port)

        assert manager.list(settings)[0]["state"] == "unavailable"
        assert manager.stop(settings, "demo")["state"] == "unavailable"
        assert manager.stop_all(settings)[0]["state"] == "unavailable"
        assert other.poll() is None
        assert port_is_open(port)
    finally:
        other.kill()
        other.wait(timeout=5)


def test_default_servers_and_overrides() -> None:
    defaults = {config.server_id: config for config in server_configs(Settings())}
    assert defaults["gantt_react_myao"].port == 8000
    assert defaults["file_manager"].windows_start == "start_windows_prod.bat"
    assert defaults["redmine_test"].windows_start == ""  # 自宅の Mac だけ

    settings = Settings(servers={"gantt_react_myao": {"port": 8100}, "spoon_feeder2": {"enabled": False}})
    configs = {config.server_id: config for config in server_configs(settings)}
    assert configs["gantt_react_myao"].port == 8100
    assert configs["gantt_react_myao"].mac_start == "start_app.sh"
    assert "spoon_feeder2" not in configs


@pytest.mark.parametrize("script", ["../evil.sh", "sub/start.sh", "start.py"])
def test_server_settings_reject_script_paths(script: str) -> None:
    with pytest.raises(RepPatchError):
        server_configs(Settings(servers={"gantt_react_myao": {"mac_start": script}}))


def test_servers_cannot_be_changed_from_settings_api(tmp_path: Path) -> None:
    store = SettingsStore(tmp_path / "settings.local.json")
    client = make_client(store)
    response = client.put(
        "/api/settings",
        json={"values": {"servers": {"evil": {"display_name": "x", "folder": "x", "port": 1, "mac_start": "x.sh"}}}},
        headers=auth_headers(client),
    )
    assert response.status_code == 200
    assert store.load().servers == {}


def test_server_api_requires_token_and_returns_log(tmp_path: Path) -> None:
    port = _free_port()
    store = SettingsStore(tmp_path / "data" / "settings.local.json")
    store.save(_demo_settings(tmp_path, _http_server_script(port), port))
    client = make_client(store)

    listed = client.get("/api/servers").json()["servers"]
    assert [item["server_id"] for item in listed] == ["demo"]
    assert client.post("/api/servers/demo/start").status_code == 403

    headers = auth_headers(client)
    assert client.post("/api/servers/start-all", headers=headers).status_code == 200
    deadline = time.time() + 20
    while client.get("/api/servers").json()["servers"][0]["state"] != "running" and time.time() < deadline:
        time.sleep(0.2)
    assert client.get("/api/servers").json()["servers"][0]["state"] == "running"
    log = client.get("/api/servers/demo/log", params={"lines": 5}).json()
    assert any("demo starting" in line for line in log["lines"])
    assert Path(log["path"]).parent == tmp_path / "data" / "server_logs"

    assert client.post("/api/servers/stop-all", headers=headers).json()["servers"][0]["state"] == "stopped"
    assert client.post("/api/servers/unknown/start", headers=headers).status_code == 400


def test_paused_stops_and_restarts_servers_of_the_repository(tmp_path: Path) -> None:
    port = _free_port()
    settings = _demo_settings(tmp_path, _http_server_script(port), port)
    manager = ServerManager(tmp_path / "logs")
    demo_folder = tmp_path / "apps" / "demo"

    # 止まっているサーバーは、適用の後にも起動しない
    with manager.paused(settings, demo_folder) as records:
        pass
    assert records == []
    assert manager.list(settings)[0]["state"] == "stopped"

    manager.start(settings, "demo")
    assert _wait_state(manager, settings, "running")["state"] == "running"
    # 別のフォルダの適用では止めない
    with manager.paused(settings, tmp_path / "apps" / "other") as records:
        assert port_is_open(port)
    assert records == []

    with manager.paused(settings, demo_folder) as records:
        assert not port_is_open(port)  # 適用の間は止まっている
    assert records[0]["server_id"] == "demo"
    assert records[0]["stopped"] is True
    assert records[0]["state"] in ("starting", "running")
    assert _wait_state(manager, settings, "running")["state"] == "running"
    manager.stop(settings, "demo")


def test_parse_netstat_listeners() -> None:
    output = """
Active Connections

  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:8000           0.0.0.0:0              LISTENING       4321
  TCP    127.0.0.1:18000        0.0.0.0:0              LISTENING       999
  TCP    127.0.0.1:52000        127.0.0.1:8000         ESTABLISHED     777
  TCP    [::]:8000              [::]:0                 LISTENING       4322
"""
    assert parse_netstat_listeners(output, 8000) == {4321, 4322}


def test_decode_log_falls_back_to_cp932() -> None:
    assert decode_log("起動しました\r\n".encode("cp932")) == "起動しました\r\n"
    assert decode_log("起動しました".encode()) == "起動しました"
    mixed = "開始します\r\n".encode("cp932") + "コピー先〜".encode()
    assert decode_log(mixed) == "開始します\r\nコピー先〜"


def test_child_env_makes_python_write_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    assert _child_env()["PYTHONIOENCODING"] == "utf-8"
    monkeypatch.setenv("PYTHONIOENCODING", "cp932")
    assert _child_env()["PYTHONIOENCODING"] == "cp932"  # 利用者の指定はそのまま


def test_child_env_drops_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PORT", "17345")
    monkeypatch.setenv("BRIDGE_PORT", "17345")
    monkeypatch.setenv("MYAO_TEST_KEEP", "kept")

    env = _child_env()

    assert "PORT" not in env
    assert "BRIDGE_PORT" not in env
    assert env["MYAO_TEST_KEEP"] == "kept"


def test_script_command_follows_shebang(tmp_path: Path) -> None:
    zsh_script = tmp_path / "zsh.sh"
    zsh_script.write_text("#!/bin/zsh\necho hi\n", encoding="utf-8")
    env_script = tmp_path / "env.sh"
    env_script.write_text("#!/usr/bin/env bash\necho hi\n", encoding="utf-8")
    plain_script = tmp_path / "plain.sh"
    plain_script.write_text("echo hi\n", encoding="utf-8")
    missing_script = tmp_path / "missing.sh"
    missing_script.write_text("#!/no/such/shell -e\necho hi\n", encoding="utf-8")
    crlf_script = tmp_path / "crlf.sh"
    crlf_script.write_bytes(b"#!/bin/sh\r\necho hi\r\n")

    assert script_command(zsh_script) == ["/bin/zsh", str(zsh_script)]
    assert script_command(env_script) == ["/usr/bin/env", "bash", str(env_script)]
    assert script_command(plain_script) == ["/bin/bash", str(plain_script)]
    assert script_command(missing_script) == ["/bin/bash", str(missing_script)]
    assert script_command(crlf_script) == ["/bin/sh", str(crlf_script)]


@pytest.mark.skipif(not Path("/bin/zsh").exists(), reason="zsh が無い")
def test_zsh_start_script_runs_with_zsh(tmp_path: Path) -> None:
    port = _free_port()
    body = (
        "#!/bin/zsh\n"
        'source "${0:A:h}/env.sh"\n'
        'echo "loaded $DEMO_NAME"\n'
        f'exec "{sys.executable}" -m http.server {port} --bind 127.0.0.1\n'
    )
    settings = _demo_settings(tmp_path, body, port)
    (tmp_path / "apps" / "demo" / "env.sh").write_text("DEMO_NAME=zsh-demo\n", encoding="utf-8")
    manager = ServerManager(tmp_path / "logs")
    manager.start(settings, "demo")
    assert _wait_state(manager, settings, "running")["state"] == "running"
    assert any("loaded zsh-demo" in line for line in manager.log_tail(settings, "demo")["lines"])
    assert manager.stop(settings, "demo")["state"] == "stopped"
