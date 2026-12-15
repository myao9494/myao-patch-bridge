"""
自作アプリのサーバーの起動・停止・状態確認（Myao Control）

仕様:
- 管理するサーバーは DEFAULT_SERVERS（各アプリの既定のポートと起動スクリプト）。設定ファイルの `servers` に
  サーバーIDごとの値を書くと、その項目だけを上書きできる（`enabled: false` で一覧から外す）。
  `servers` は設定画面のAPI（PUT /api/settings）からは変えられない。起動できるのは、登録した起動スクリプトだけ。
- アプリのフォルダは、`path` があればそれ、無ければ自宅モードは `apps_root`、会社モードは `company_apps_root` の下の `folder`。
- 起動スクリプトは、Windows は `windows_start`（cmd.exe）、それ以外は `mac_start`（先頭の `#!` の処理系。
  `#!/bin/zsh` なら zsh。`#!` が無い、または処理系が見つからなければ bash）。停止スクリプトも同じ。この PC 用のスクリプトが
  無いサーバーは「この PC では使わない」として表示だけする。
- 起動は切り離して行う（新しいプロセスグループ、標準入力は空、Windows は窓を出さない）。
  myao-patch-bridge を止めても、起動したサーバーは止まらない。
- 出力はサーバーごとのログファイル（設定ファイルの隣の server_logs/<ID>.log）に書く。起動のたびに作り直す。
- 状態はポートの応答で決める（myao-patch-bridge を再起動しても見失わない）:
  - running: ポートが応答する
  - starting: 起動スクリプトが動いている、または正常に終わってから起動待ちの時間内
  - error: 起動スクリプトが失敗した、または起動待ちの時間を過ぎてもポートが応答しない
  - stopped: それ以外
  - unavailable: フォルダや起動スクリプトが見つからない、この PC 用のスクリプトが無い
- 停止: 停止スクリプトがあれば実行し、自分が起動したプロセス（子孫も含む）と、そのポートで待ち受けているプロセスを止める。
  自分自身（myao-patch-bridge）のプロセスは止めない。
  この PC で使わないサーバー（この PC 用のスクリプトが無い、アプリのフォルダが無い）は、同じポートを別のソフトが
  使っていても unavailable のままにして、止めない。
- 落ちても自動では起こし直さない（状態を error にして知らせるだけ）。
- パッチの適用（会社側）: 適用するアプリのフォルダから動いているサーバーを、適用の前に止め、適用の後に起動し直す
  （適用に失敗して元に戻したときも起動し直す）。止まっていたサーバーは起動しない。
"""
from __future__ import annotations

import os
import platform
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .config import Settings
from .errors import RepPatchError

SCRIPT_SUFFIXES = (".sh", ".command", ".bat", ".cmd")
START_GRACE_SECONDS = 180  # 起動スクリプトが終わってから、ポートが開くまで待つ時間（ビルドを含むものがある）
STOP_WAIT_SECONDS = 10
LOG_TAIL_DEFAULT = 300
LOG_TAIL_MAX = 2000


@dataclass
class ServerConfig:
    server_id: str
    display_name: str
    folder: str
    port: int
    mac_start: str = ""
    windows_start: str = ""
    mac_stop: str = ""
    windows_stop: str = ""
    path: str = ""
    enabled: bool = True

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> ServerConfig:
        allowed = cls.__dataclass_fields__.keys()
        return cls(**{key: value[key] for key in allowed if key in value})


DEFAULT_SERVERS: tuple[ServerConfig, ...] = (
    ServerConfig("gantt_react_myao", "ガント（gantt_react_myao）", "gantt_react_myao", 8000, "start_app.sh", "start_app.bat"),
    ServerConfig(
        "local-fulltext-search",
        "全文検索（Local-fulltext-search）",
        "Local-fulltext-search",
        8079,
        "start_dev.sh",
        "start_windows.bat",
    ),
    ServerConfig(
        "excalidraw_myao9494",
        "Excalidraw（excalidraw_myao9494）",
        "excalidraw_myao9494",
        3001,
        "start_servers.sh",
        "start_servers.bat",
    ),
    ServerConfig("file_manager", "ファイル管理（file_manager）", "file_manager", 8001, "start.sh", "start_windows_prod.bat"),
    ServerConfig(
        "visual-diff-tool", "差分表示（visual-diff-tool）", "visual-diff-tool", 8078, "start_mac.sh", "start_windows.bat"
    ),
    ServerConfig("spoon_feeder2", "spoon_feeder2", "spoon_feeder2", 8077, "start.sh", "start.bat"),
    ServerConfig(
        "mail_adress_creater",
        "メールアドレス（mail_adress_creater）",
        "mail_adress_creater",
        8765,
        "start_mac.command",
        "start_windows.bat",
    ),
    ServerConfig(
        "redmine_test", "Redmine（redmine_test）", "redmine_test", 3000, "start_redmine.sh", "", mac_stop="stop_redmine.sh"
    ),
)


def is_windows() -> bool:
    return platform.system() == "Windows"


def server_configs(settings: Settings) -> list[ServerConfig]:
    """既定のサーバーに設定ファイルの上書きを重ねた一覧（無効にしたものは除く）"""
    overrides = settings.servers or {}
    result: list[ServerConfig] = []
    known: set[str] = set()
    for default in DEFAULT_SERVERS:
        known.add(default.server_id)
        merged = {**asdict(default), **overrides.get(default.server_id, {}), "server_id": default.server_id}
        result.append(_checked(merged))
    for server_id, value in overrides.items():
        if server_id not in known:
            result.append(_checked({**value, "server_id": server_id}))
    return [config for config in result if config.enabled]


def _checked(value: dict[str, Any]) -> ServerConfig:
    try:
        config = ServerConfig.from_dict(value)
    except TypeError as exc:
        raise RepPatchError(f"サーバーの設定が不正です（{value.get('server_id')}）: {exc}") from exc
    if not config.display_name or not (config.folder or config.path):
        raise RepPatchError(f"サーバーの設定に表示名とフォルダが必要です: {config.server_id}")
    if not isinstance(config.port, int) or isinstance(config.port, bool) or not 1 <= config.port <= 65535:
        raise RepPatchError(f"サーバーのポート番号が不正です: {config.server_id}")
    for name in (config.mac_start, config.windows_start, config.mac_stop, config.windows_stop):
        if name and (Path(name).name != name or not name.lower().endswith(SCRIPT_SUFFIXES)):
            raise RepPatchError(
                f"起動・停止スクリプトは、アプリのフォルダ直下のファイル名（{' / '.join(SCRIPT_SUFFIXES)}）で指定してください: "
                f"{config.server_id} の {name}"
            )
    return config


def server_folder(settings: Settings, config: ServerConfig) -> Path | None:
    if config.path:
        return Path(config.path).expanduser()
    root = settings.company_apps_root if settings.mode == "company" else settings.apps_root
    if not root:
        return None
    return Path(root).expanduser() / config.folder


def _same_path_key(path: Path) -> str:
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        resolved = path.expanduser().absolute()
    return os.path.normcase(str(resolved))


def port_is_open(port: int, host: str = "127.0.0.1", timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


_CHILD_ENV_EXCLUDED = ("PORT", "BRIDGE_PORT")


def script_command(script: Path) -> list[str]:
    """
    Mac/Linux で起動・停止スクリプトを実行するコマンド。先頭の `#!` の処理系で実行する
    （zsh 用のスクリプトを bash で実行すると、`${0:A:h}` などが働かずに失敗する）。
    実行権限が無くても動くよう、スクリプトを直接は実行せず処理系に渡す。
    """
    try:
        with script.open("rb") as handle:
            first = handle.readline(512)
    except OSError:
        first = b""
    if first.startswith(b"#!"):
        parts = first[2:].decode("utf-8", errors="replace").strip().split()
        if parts and Path(parts[0]).is_file():
            return [*parts, str(script)]
    return ["/bin/bash", str(script)]


def _child_env() -> dict[str, str]:
    """起動スクリプトへ渡す環境変数。myao-patch-bridge 自身の仮想環境は外す（各アプリは自分の .venv を使う）

    PORT も外す。多くのアプリは PORT があればそのポートで待ち受けるので、外から入った PORT
    （旧版の start_patch_app.bat がブリッジ自身の 17345 を入れていた）が渡ると、子のアプリが
    17345 で起動しようとして「既に使われている」で失敗する。ブリッジ自身のポートの変数 BRIDGE_PORT も渡さない。

    出力はログファイルへ向くので、そのままだと Windows の Python は cp932 で書き、cp932 に無い文字（〜 など）の
    print で例外になる。ダブルクリックで起動したとき（窓へは何でも出せる）と同じように動くよう、UTF-8 にする。
    """
    env = dict(os.environ)
    for name in _CHILD_ENV_EXCLUDED:
        env.pop(name, None)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    venv = env.pop("VIRTUAL_ENV", "")
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    own_bins = {str(Path(sys.executable).parent)}
    if venv:
        own_bins.add(str(Path(venv) / ("Scripts" if is_windows() else "bin")))
    env["PATH"] = os.pathsep.join(item for item in env.get("PATH", "").split(os.pathsep) if item not in own_bins)
    return env


def decode_log(data: bytes) -> str:
    """ログのバイト列を文字列にする。

    Windows では1つのログに、cmd.exe のシフトJISと Python などの UTF-8 が混ざるので、行ごとに判定する。
    """
    return "\n".join(_decode_line(line) for line in data.split(b"\n"))


def _decode_line(line: bytes) -> str:
    for encoding in ("utf-8", "cp932"):
        try:
            return line.decode(encoding)
        except UnicodeDecodeError:
            continue
    return line.decode("utf-8", errors="replace")


def listening_pids(port: int) -> set[int]:
    """そのポートで待ち受けているプロセスID"""
    try:
        if is_windows():
            output = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"], capture_output=True, timeout=15, check=False
            ).stdout.decode("ascii", errors="replace")
            output += subprocess.run(
                ["netstat", "-ano", "-p", "TCPv6"], capture_output=True, timeout=15, check=False
            ).stdout.decode("ascii", errors="replace")
            return parse_netstat_listeners(output, port)
        output = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], capture_output=True, timeout=15, check=False
        ).stdout.decode("ascii", errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return set()
    return {int(item) for item in output.split() if item.isdigit()}


def parse_netstat_listeners(output: str, port: int) -> set[int]:
    """`netstat -ano` の出力から、そのポートで LISTENING のプロセスIDを取り出す"""
    pids: set[int] = set()
    for line in output.splitlines():
        fields = line.split()
        if len(fields) >= 5 and fields[0].upper() == "TCP" and fields[3].upper() == "LISTENING":
            if fields[1].rsplit(":", 1)[-1] == str(port) and fields[4].isdigit():
                pids.add(int(fields[4]))
    return pids


def _kill_tree(pid: int) -> None:
    """プロセスと子孫を止める"""
    if pid <= 0 or pid == os.getpid():
        return
    if is_windows():
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=30, check=False)
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return


def _force_kill(pid: int) -> None:
    if pid <= 0 or pid == os.getpid() or is_windows():
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


@dataclass
class _Launch:
    process: subprocess.Popen[bytes]
    started_at: float
    stopping: bool = False


class ServerManager:
    """サーバーの起動・停止・状態。起動したプロセスはこのアプリが動いている間だけ覚えている"""

    def __init__(self, log_dir: Path):
        self.log_dir = log_dir
        self._launches: dict[str, _Launch] = {}
        self._lock = threading.RLock()

    # ---- 状態 ----

    def log_path(self, server_id: str) -> Path:
        return self.log_dir / f"{server_id}.log"

    def _script(self, config: ServerConfig, stop: bool = False) -> str:
        if is_windows():
            return config.windows_stop if stop else config.windows_start
        return config.mac_stop if stop else config.mac_start

    def _in_use(self, settings: Settings, config: ServerConfig) -> bool:
        """この PC で使うサーバーか（この PC 用の起動スクリプトの指定があり、アプリのフォルダもある）

        使わないサーバーのポートで何かが待ち受けていても、それは別のソフトなので、状態に数えず止めもしない。
        """
        folder = server_folder(settings, config)
        return bool(self._script(config)) and folder is not None and folder.is_dir()

    def _unavailable_reason(self, settings: Settings, config: ServerConfig) -> str:
        script = self._script(config)
        if not script:
            return "この PC 用の起動スクリプトがありません"
        folder = server_folder(settings, config)
        if folder is None:
            return "アプリのフォルダ（設定のアプリのルート）が未設定です"
        if not folder.is_dir():
            return f"アプリのフォルダがありません: {folder}"
        if not (folder / script).is_file():
            return f"起動スクリプトがありません: {folder / script}"
        return ""

    def describe(self, settings: Settings, config: ServerConfig) -> dict[str, Any]:
        folder = server_folder(settings, config)
        reason = self._unavailable_reason(settings, config)
        message = ""
        with self._lock:
            launch = self._launches.get(config.server_id)
        if (launch is not None or self._in_use(settings, config)) and port_is_open(config.port):
            state = "running"
        elif reason:
            state = "unavailable"
            message = reason
        elif launch is None or launch.stopping:
            state = "stopped"
        else:
            code = launch.process.poll()
            if code is None:
                state = "starting"
            elif code != 0:
                state = "error"
                message = f"起動スクリプトが失敗しました（終了コード {code}）。ログを見てください"
            elif time.time() - launch.started_at < START_GRACE_SECONDS:
                state = "starting"
            else:
                state = "error"
                message = "起動スクリプトは終わりましたが、ポートが応答しません。ログを見てください"
        log = self.log_path(config.server_id)
        return {
            "server_id": config.server_id,
            "display_name": config.display_name,
            "port": config.port,
            "url": f"http://localhost:{config.port}/",
            "folder": str(folder) if folder else "",
            "script": self._script(config),
            "state": state,
            "message": message,
            "started_at": launch.started_at if launch else None,
            "has_log": log.is_file(),
        }

    def list(self, settings: Settings) -> list[dict[str, Any]]:
        return [self.describe(settings, config) for config in server_configs(settings)]

    def _config(self, settings: Settings, server_id: str) -> ServerConfig:
        for config in server_configs(settings):
            if config.server_id == server_id:
                return config
        raise RepPatchError(f"登録されていないサーバーです: {server_id}")

    # ---- 起動・停止 ----

    def start(self, settings: Settings, server_id: str) -> dict[str, Any]:
        config = self._config(settings, server_id)
        with self._lock:
            current = self.describe(settings, config)
            if current["state"] in ("running", "starting"):
                return current
            reason = self._unavailable_reason(settings, config)
            if reason:
                raise RepPatchError(f"{config.display_name} を起動できません: {reason}")
            folder = server_folder(settings, config)
            assert folder is not None
            script = folder / self._script(config)
            self.log_dir.mkdir(parents=True, exist_ok=True)
            with self.log_path(server_id).open("wb") as log:
                log.write(f"=== {time.strftime('%Y-%m-%d %H:%M:%S')} 起動: {script} ===\n".encode())
                log.flush()
                process = self._spawn(script, folder, log)
            self._launches[server_id] = _Launch(process=process, started_at=time.time())
            return self.describe(settings, config)

    def _spawn(self, script: Path, folder: Path, log: Any) -> subprocess.Popen[bytes]:
        options: dict[str, Any] = {
            "cwd": str(folder),
            "stdin": subprocess.DEVNULL,
            "stdout": log,
            "stderr": subprocess.STDOUT,
            "env": _child_env(),
        }
        if is_windows():
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            command = ["cmd.exe", "/d", "/c", str(script)]
            options["creationflags"] = flags
        else:
            command = script_command(script)
            options["start_new_session"] = True
        try:
            return subprocess.Popen(command, **options)
        except OSError as exc:
            raise RepPatchError(f"起動スクリプトを実行できません: {script}: {exc}") from exc

    def stop(self, settings: Settings, server_id: str) -> dict[str, Any]:
        config = self._config(settings, server_id)
        with self._lock:
            launch = self._launches.get(server_id)
            if launch is None and not self._in_use(settings, config):
                return self.describe(settings, config)
            if launch is not None:
                launch.stopping = True
            self._run_stop_script(settings, config)
            targets: set[int] = set()
            if launch is not None and launch.process.poll() is None:
                targets.add(launch.process.pid)
                if not is_windows():
                    self._signal_group(launch.process.pid, signal.SIGTERM)
            targets |= listening_pids(config.port)
            for pid in targets:
                _kill_tree(pid)
            deadline = time.time() + STOP_WAIT_SECONDS
            while time.time() < deadline and port_is_open(config.port):
                time.sleep(0.2)
            if port_is_open(config.port):
                for pid in listening_pids(config.port) | targets:
                    _force_kill(pid)
                if launch is not None and not is_windows():
                    self._signal_group(launch.process.pid, signal.SIGKILL)
                time.sleep(0.5)
            if launch is not None:
                try:
                    launch.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            result = self.describe(settings, config)
            if result["state"] == "running":
                raise RepPatchError(f"{config.display_name} を止められませんでした（ポート {config.port} が応答しています）")
            return result

    @staticmethod
    def _signal_group(pid: int, sig: int) -> None:
        try:
            group = os.getpgid(pid)
        except OSError:
            return
        if group == os.getpgid(0):
            return  # 自分と同じグループには送らない
        try:
            os.killpg(group, sig)
        except OSError:
            pass

    def _run_stop_script(self, settings: Settings, config: ServerConfig) -> None:
        name = self._script(config, stop=True)
        folder = server_folder(settings, config)
        if not name or folder is None or not (folder / name).is_file():
            return
        command = ["cmd.exe", "/d", "/c", str(folder / name)] if is_windows() else script_command(folder / name)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        with self.log_path(config.server_id).open("ab") as log:
            log.write(f"=== {time.strftime('%Y-%m-%d %H:%M:%S')} 停止: {folder / name} ===\n".encode())
            log.flush()
            try:
                subprocess.run(
                    command,
                    cwd=str(folder),
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    env=_child_env(),
                    timeout=60,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                log.write(f"停止スクリプトが終わりませんでした: {exc}\n".encode())

    def restart(self, settings: Settings, server_id: str) -> dict[str, Any]:
        self.stop(settings, server_id)
        return self.start(settings, server_id)

    def start_all(self, settings: Settings) -> list[dict[str, Any]]:
        results = []
        for config in server_configs(settings):
            try:
                if self._unavailable_reason(settings, config):
                    results.append(self.describe(settings, config))
                else:
                    results.append(self.start(settings, config.server_id))
            except RepPatchError as exc:
                results.append({**self.describe(settings, config), "state": "error", "message": str(exc)})
        return results

    def stop_all(self, settings: Settings) -> list[dict[str, Any]]:
        results = []
        for config in server_configs(settings):
            try:
                results.append(self.stop(settings, config.server_id))
            except RepPatchError as exc:
                results.append({**self.describe(settings, config), "state": "error", "message": str(exc)})
        return results

    # ---- パッチの適用の前後 ----

    def running_in(self, settings: Settings, repo: Path) -> list[ServerConfig]:
        """repo のフォルダから動いている（起動中も含む）サーバー。"""
        target = _same_path_key(repo)
        found = []
        for config in server_configs(settings):
            folder = server_folder(settings, config)
            if folder is None or _same_path_key(folder) != target:
                continue
            if self.describe(settings, config)["state"] in ("running", "starting"):
                found.append(config)
        return found

    @contextmanager
    def paused(self, settings: Settings, repo: Path) -> Iterator[list[dict[str, Any]]]:
        """repo のサーバーを止めて、抜けるときに（失敗しても）起動し直す。結果の記録を返す。"""
        records: list[dict[str, Any]] = []
        stopped: list[tuple[ServerConfig, dict[str, Any]]] = []
        for config in self.running_in(settings, repo):
            record = {"server_id": config.server_id, "display_name": config.display_name}
            try:
                self.stop(settings, config.server_id)
                stopped.append((config, record))
                record["stopped"] = True
            except RepPatchError as exc:
                record.update(stopped=False, message=str(exc))
            records.append(record)
        try:
            yield records
        finally:
            for config, record in stopped:
                try:
                    record["state"] = self.start(settings, config.server_id)["state"]
                except RepPatchError as exc:
                    record.update(state="error", message=str(exc))


    # ---- ログ ----

    def log_tail(self, settings: Settings, server_id: str, lines: int = LOG_TAIL_DEFAULT) -> dict[str, Any]:
        config = self._config(settings, server_id)
        lines = max(1, min(int(lines), LOG_TAIL_MAX))
        path = self.log_path(config.server_id)
        if not path.is_file():
            return {"server_id": server_id, "lines": [], "path": str(path)}
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 512 * 1024))
            data = handle.read()
        text = decode_log(data).replace("\r\n", "\n").replace("\r", "\n")
        return {"server_id": server_id, "lines": text.split("\n")[-lines:], "path": str(path)}
