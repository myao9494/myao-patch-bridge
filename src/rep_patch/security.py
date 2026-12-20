"""
パッチパッケージの署名生成・検証、パス検証、および接続元検証を行うセキュリティモジュール

仕様:
- sha256_bytes: ハッシュ計算
- sign_document / verify_document: HMAC-SHA256 によるマニフェスト・インデックス署名検証
  - 鍵はパスワードからPBKDF2で導出し、同じパスワードの導出結果はプロセス内でキャッシュする
- safe_relative_path / safe_repo_path: パストラバーサル防止および安全な相対パス解決
  - Gitの管理領域（.git 配下）を指すパスは拒否する
- is_allowed_client_ip: 接続元IPの検証（ループバックは常に。待受がループバックでなければ、access.local.json の
  allowedClients。既定は Tailscale（100.64.0.0/10・fd7a:115c:a1e0::/48）だけ）
- load_client_policy / ClientPolicyStore: リポジトリの直下の access.local.json（Git に入れない。例は access.example.json）。
  gantt・excalidraw・file_manager・Local-fulltext-search の access_control.py と同じ書き方（allowedClients・extraHosts）
- is_allowed_host_header: Hostヘッダーの検証（DNSリバインディング対策）
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import socket
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

from .errors import PackageValidationError, RepPatchError

SIGNATURE_SALT = b"myao-rep-patch-manifest-v1"
PBKDF2_ROUNDS = 200_000
_TAILSCALE_DNS_SUFFIX = ".ts.net"

logger = logging.getLogger(__name__)

ACCESS_FILE_NAME = "access.local.json"
# テストで設定ファイルの場所を差し替える（ほかのアプリと同じ名前）
ACCESS_FILE_ENV = "MYAO_ACCESS_FILE"
DEFAULT_ALLOWED_CLIENTS = ("127.0.0.1", "::1", "100.64.0.0/10", "fd7a:115c:a1e0::/48")

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def _networks(values: Iterable[Any]) -> tuple[IPNetwork, ...]:
    found = []
    for value in values:
        try:
            found.append(ipaddress.ip_network(str(value).strip(), strict=False))
        except ValueError as exc:
            raise RepPatchError(f"allowedClients の「{value}」は IP アドレスか範囲（例: 100.64.0.0/10）ではありません") from exc
    return tuple(found)


_DEFAULT_NETWORKS = _networks(DEFAULT_ALLOWED_CLIENTS)


@dataclass(frozen=True)
class ClientPolicy:
    """使ってよい接続元（待受がループバックでないとき）と、足すホスト名"""

    networks: tuple[IPNetwork, ...] = _DEFAULT_NETWORKS
    extra_hosts: frozenset[str] = field(default_factory=frozenset)


def load_client_policy(path: Path | None, data: Any = None) -> ClientPolicy:
    """access.local.json を読む（data を渡せばそれを使う）。無ければ既定。形が違えば RepPatchError"""
    if data is None:
        if path is None or not path.exists():
            return ClientPolicy()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RepPatchError(f"{path.name} を JSON として読めません: {exc}") from exc
    if not isinstance(data, dict):
        raise RepPatchError(f"{ACCESS_FILE_NAME} は {{...}} の形にしてください")
    clients = data.get("allowedClients")
    if clients is not None and (not isinstance(clients, list) or not clients):
        raise RepPatchError("allowedClients は IP アドレス・範囲の一覧にしてください（空にはできません）")
    hosts = data.get("extraHosts")
    if hosts is not None and (not isinstance(hosts, list) or not all(isinstance(h, str) for h in hosts)):
        raise RepPatchError("extraHosts は文字列の一覧にしてください")
    return ClientPolicy(
        networks=_networks(clients) if clients is not None else _DEFAULT_NETWORKS,
        extra_hosts=frozenset(h.strip().lower().rstrip(".") for h in hosts or [] if h.strip()),
    )


class ClientPolicyStore:
    """access.local.json を、変わったときだけ読み直す。読めなければ既定（いちばん狭い）を使い、理由をログに出す"""

    def __init__(self, default_path: Path):
        self.default_path = default_path
        self._lock = threading.Lock()
        self._key: tuple[str, float | None] | None = None
        self._policy = ClientPolicy()

    def current(self) -> ClientPolicy:
        override = os.environ.get(ACCESS_FILE_ENV, "").strip()
        path = Path(override) if override else self.default_path
        try:
            mtime: float | None = path.stat().st_mtime
        except OSError:
            mtime = None
        key = (str(path), mtime)
        with self._lock:
            if key != self._key:
                try:
                    self._policy = load_client_policy(path)
                except RepPatchError as exc:
                    logger.warning("接続元の設定を読めないので、既定（この PC と Tailscale だけ）にします: %s", exc)
                    self._policy = ClientPolicy()
                self._key = key
            return self._policy


_OWN_TTL = 60.0  # IP は DHCP・VPN でかわるので、ときどき調べ直す
_own_cache: tuple[float, frozenset] = (0.0, frozenset())


def _own_addresses() -> frozenset:
    """この PC 自身の IP アドレス（ホスト名の解決と、外へ向かうときに使う IP）。パケットは送らない"""
    global _own_cache
    now = time.monotonic()
    if now - _own_cache[0] < _OWN_TTL:
        return _own_cache[1]
    found: set = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            found.add(ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]))
    except (OSError, ValueError):
        pass
    for family, target in ((socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "2001:db8::1")):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as probe:
                probe.connect((target, 9))  # UDP の connect は経路を選ぶだけで送らない
                address = ipaddress.ip_address(str(probe.getsockname()[0]).split("%", 1)[0])
                if not address.is_unspecified:
                    found.add(address)
        except (OSError, ValueError):
            pass
    _own_cache = (now, frozenset(found))
    return _own_cache[1]


def is_allowed_client_ip(
    client_host: str, allow_vpn: bool = False, networks: tuple[IPNetwork, ...] = _DEFAULT_NETWORKS
) -> bool:
    """
    接続元クライアントIPが許可されているかを検証する。

    仕様:
    - ループバック（127.0.0.0/8, ::1, localhost）は常に許可
    - allow_vpn が True（待受がループバックでない）の場合: networks（access.local.json の allowedClients。
      既定はこの PC と Tailscale（100.64.0.0/10・fd7a:115c:a1e0::/48））の中の IP を許可。
      家の LAN（192.168.x など）は、allowedClients に書いたときだけ。この PC 自身の IP（自分の LAN の IP など）は許可
    - パブリックIPや不正なホスト文字列は拒否
    """
    if not client_host:
        return False
    if client_host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(client_host)
    except ValueError:
        return False
    # IPv6ソケットで受けたIPv4接続（::ffff:a.b.c.d）はIPv4として判定する
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped

    if ip.is_loopback:
        return True

    if allow_vpn:
        return any(ip in network for network in networks) or ip in _own_addresses()

    return False


def _host_without_port(host_header: str) -> str:
    value = host_header.strip().lower()
    if value.startswith("["):
        end = value.find("]")
        return value[1:end] if end > 0 else ""
    if value.count(":") == 1:
        value = value.split(":", 1)[0]
    return value.rstrip(".")


def is_allowed_host_header(
    host_header: str,
    *,
    allow_vpn: bool = False,
    configured_host: str = "",
    known_names: Iterable[str] = (),
) -> bool:
    """
    リクエストのHostヘッダーが、このアプリを指す名前として妥当かを検証する。

    悪意あるWebページが自分のドメインをこのPCのアドレスへ向け直し、同一オリジンとして
    APIを呼び出す攻撃（DNSリバインディング）を防ぐ。攻撃者が用意できるのは公開ドメイン名だけ
    なので、次のいずれかに当てはまるHostだけを受け付ける。

    - IPアドレスそのもの（接続元IPは is_allowed_client_ip で別途検証する）
    - localhost / *.localhost
    - ドットを含まない名前（LAN内のマシン名やMagicDNSの短縮名）
    - 待受ホストとして設定された名前、およびこのPC自身のホスト名（known_names）
    - allow_vpn が True の場合の Tailscale MagicDNS 名（*.ts.net）
    """
    host = _host_without_port(host_header)
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if host == "localhost" or host.endswith(".localhost"):
        return True
    if "." not in host:
        return True
    accepted = {name.strip().lower().rstrip(".") for name in known_names if name}
    if configured_host:
        accepted.add(configured_host.strip().lower().rstrip("."))
    if host in accepted:
        return True
    return allow_vpn and host.endswith(_TAILSCALE_DNS_SUFFIX)


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def canonical_json(value: dict[str, Any]) -> bytes:
    unsigned = {key: item for key, item in value.items() if key != "signature"}
    return json.dumps(
        unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


@lru_cache(maxsize=8)
def _derive_hmac_key_cached(password: str) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), SIGNATURE_SALT, PBKDF2_ROUNDS)


def derive_hmac_key(password: str) -> bytes:
    if not password:
        raise RepPatchError("パッチ検証用パスワードが設定されていません")
    return _derive_hmac_key_cached(password)


def _signature(value: dict[str, Any], password: str) -> str:
    return hmac.new(derive_hmac_key(password), canonical_json(value), hashlib.sha256).hexdigest()


def sign_document(value: dict[str, Any], password: str) -> dict[str, Any]:
    signed = dict(value)
    signed["signature"] = _signature(value, password)
    return signed


def verify_document(value: dict[str, Any], password: str) -> None:
    signature = value.get("signature")
    if not isinstance(signature, str):
        raise PackageValidationError("署名がありません")
    if not hmac.compare_digest(signature, _signature(value, password)):
        raise PackageValidationError("パスワードが異なるか、パッケージが改変されています")


def _is_git_metadata_part(part: str) -> bool:
    # Windowsは末尾の空白・ドットを無視し、8.3形式の短縮名（GIT~1）でも .git を開けてしまう
    normalized = part.rstrip(" .").lower()
    return normalized in {".git", "git~1"}


def safe_relative_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value.replace("\\", "/"))
    if path.is_absolute() or not path.parts or ".." in path.parts or "." in path.parts:
        raise PackageValidationError(f"安全でないパスです: {value}")
    if ":" in path.parts[0]:
        raise PackageValidationError(f"安全でないパスです: {value}")
    if any(_is_git_metadata_part(part) for part in path.parts):
        raise PackageValidationError(f"Gitの管理領域を指すパスは使用できません: {value}")
    return path


def safe_repo_path(root: Path, relative: str) -> Path:
    safe = safe_relative_path(relative)
    root_resolved = root.resolve()
    target = root.joinpath(*safe.parts)
    # シンボリックリンクをすべてたどった先が、リポジトリの中に収まっていること
    resolved = target.resolve(strict=False)
    if not resolved.is_relative_to(root_resolved):
        inside = [part for part in (target, *target.parents) if part.is_relative_to(root) and part != root]
        if any(part.is_symlink() for part in inside):
            raise PackageValidationError(f"リポジトリ外を指すシンボリックリンクです: {relative}")
        raise PackageValidationError(f"リポジトリ外のパスです: {relative}")
    return target
