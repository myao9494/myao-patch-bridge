"""
会社へ届けるファイルのバイト列を決める。

仕様:
- Gitに保存された中身（blob）は、.gitattributes の text / eol で改行がLFに正規化されている。
  `git cat-file --batch` はそのまま返すので、会社へはLFの .bat が届き、Windowsの cmd.exe が誤動作する。
- そこで、次のファイルは改行をCRLFにして届ける（会社側はこのバイト列をそのまま書き出す）:
  - .bat / .cmd（.gitattributes の設定が無くても、必ずCRLF）
  - .gitattributes で eol=crlf のファイル（公開先コミット時点の .gitattributes で判定する）
- NUL を含む中身はバイナリとみなし、変えない。
- Git LFS のポインタは、実体に置き換えてから判定する。
- 自宅側のパッチ作成とリハーサル（会社側と同じ適用の事前確認）の両方が、この関数で同じバイト列を作る。
"""
from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from .git import paths_with_attribute
from .lfs import parse_lfs_pointer, resolve_lfs_pointer

CRLF_SUFFIXES = (".bat", ".cmd")


def crlf_paths(repo: Path, paths: Iterable[str], revision: str) -> set[str]:
    """CRLFで届けるパス（.bat / .cmd と、revision 時点の .gitattributes で eol=crlf のもの）"""
    wanted = sorted(set(paths))
    forced = {path for path in wanted if path.lower().endswith(CRLF_SUFFIXES)}
    return forced | set(paths_with_attribute(repo, wanted, "eol", "crlf", source=revision))


def to_crlf(content: bytes) -> bytes:
    """改行をすべてCRLFにする（もともとCRLFの行は変えない）"""
    return content.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


def delivered_bytes(repo: Path, rel_path: str, content: bytes, crlf: bool) -> bytes:
    """blob の中身から、会社へ届けるバイト列を作る"""
    if parse_lfs_pointer(content) is not None:
        # 会社PCはオフラインでLFSの実体を取得できない。自宅側で実体を取り出して運ぶ
        content = resolve_lfs_pointer(repo, content, rel_path)
    if crlf and b"\0" not in content:
        content = to_crlf(content)
    return content
