"""
公開前のリモート最新確認（fetch忘れ・取り込み忘れの検出）のテスト

実際に起きた不具合: 別のPCで進めたコミットを手元へ取り込まないまま公開し、最新コミットがパッチから漏れた。

仕様:
- リモートに手元へ未取得のコミットがある（fetch忘れ）と、公開は何も作らずに中断する
- fetch済みでも、手元のブランチへ取り込まれていない（pull忘れ・分岐）場合も同じく中断する
- 手元の方が進んでいる（未push）、手元と一致、リモート未設定の場合は何も言わない
- リモートへ接続できず確認できない場合は、公開を止めず結果の warnings に載せる
- 確認は何も書き換えない（fetchはしない）。skip_remote_check で省略できる
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from helpers import auth_headers, commit_all, git, init_repo, make_client, make_patch_repo
from rep_patch.config import RepositoryConfig, Settings, SettingsStore
from rep_patch.errors import RepPatchError
from rep_patch.home import check_remote_freshness, publish

PASSWORD = "test-password"


def _home(tmp_path: Path) -> tuple[SettingsStore, Path, Path]:
    """リモート（bare）付きの自宅側リポジトリ。baseline の後に未公開コミットを1つ持つ"""
    patch_repo = make_patch_repo(tmp_path)
    remote = tmp_path / "source-remote.git"
    remote.mkdir()
    git(remote, "init", "--bare")
    source = init_repo(tmp_path / "source" / "sample-app")
    (source / "app.txt").write_text("v1\n", encoding="utf-8")
    baseline = commit_all(source, "v1")
    git(source, "remote", "add", "origin", str(remote))
    git(source, "push", "-u", "origin", "main")
    (source / "app.txt").write_text("v2\n", encoding="utf-8")
    commit_all(source, "v2")
    git(source, "push", "origin", "main")
    store = SettingsStore(tmp_path / "data" / "settings.local.json")
    store.save(
        Settings(
            mode="home",
            patch_repo=str(patch_repo),
            patch_password=PASSWORD,
            download_dir=str(tmp_path / "bundles"),
            repositories={
                "sample-app": RepositoryConfig(
                    repo_id="sample-app",
                    display_name="sample-app",
                    path=str(source),
                    branch="main",
                    baseline_commit=baseline,
                )
            },
        )
    )
    return store, patch_repo, source


def _push_from_elsewhere(tmp_path: Path, remote: Path) -> str:
    """別のPCに見立てた複製からコミットをpushする。手元のリポジトリは何も知らない"""
    other = tmp_path / "other" / "sample-app"
    subprocess.run(["git", "clone", str(remote), str(other)], check=True, capture_output=True)
    git(other, "config", "user.name", "Other")
    git(other, "config", "user.email", "other@example.invalid")
    (other / "late.txt").write_text("from another pc\n", encoding="utf-8")
    commit_all(other, "late commit")
    git(other, "push", "origin", "main")
    return git(other, "rev-parse", "HEAD").decode().strip()


def test_unfetched_remote_commit_stops_publish_before_anything_is_created(tmp_path: Path) -> None:
    store, patch_repo, source = _home(tmp_path)
    late = _push_from_elsewhere(tmp_path, tmp_path / "source-remote.git")
    # 前提: そのコミットは手元のリポジトリにまだ無い
    assert subprocess.run(["git", "-C", str(source), "cat-file", "-e", late], capture_output=True).returncode != 0
    patch_head = git(patch_repo, "rev-parse", "HEAD")
    tracking_before = git(source, "rev-parse", "origin/main")

    with pytest.raises(RepPatchError, match="(?s)リモートの最新を取り込んでいない.*sample-app.*git fetch") as error:
        publish(store.load(), store)

    assert "origin/main" in str(error.value)
    # 何も作らず、パッチ専用リポジトリもpushもそのまま。確認のためにfetchもしていない
    assert git(patch_repo, "rev-parse", "HEAD") == patch_head
    assert not (patch_repo / "packages").exists()
    assert git(source, "rev-parse", "origin/main") == tracking_before
    assert subprocess.run(["git", "-C", str(source), "cat-file", "-e", late], capture_output=True).returncode != 0
    config = store.load().repositories["sample-app"]
    assert (config.published_commit, config.last_sequence) == ("", 0)


def test_fetched_but_not_merged_commit_also_stops_publish(tmp_path: Path) -> None:
    store, _, source = _home(tmp_path)
    _push_from_elsewhere(tmp_path, tmp_path / "source-remote.git")
    git(source, "fetch", "origin")

    with pytest.raises(RepPatchError, match="(?s)リモートの最新を取り込んでいない.*git pull"):
        publish(store.load(), store)


def test_diverged_branch_stops_publish(tmp_path: Path) -> None:
    store, _, source = _home(tmp_path)
    _push_from_elsewhere(tmp_path, tmp_path / "source-remote.git")
    git(source, "fetch", "origin")
    (source / "mine.txt").write_text("local only\n", encoding="utf-8")
    commit_all(source, "local only")

    with pytest.raises(RepPatchError, match="分かれています"):
        publish(store.load(), store)


def test_skip_remote_check_lets_publish_continue(tmp_path: Path) -> None:
    store, _, _ = _home(tmp_path)
    _push_from_elsewhere(tmp_path, tmp_path / "source-remote.git")

    result = publish(store.load(), store, skip_remote_check=True)

    assert result["published"] is True


def test_in_sync_and_unpushed_local_commits_are_not_reported(tmp_path: Path) -> None:
    store, _, source = _home(tmp_path)
    assert check_remote_freshness(store.load()) == {"stale": [], "unknown": []}

    (source / "app.txt").write_text("v3\n", encoding="utf-8")
    commit_all(source, "v3 not pushed yet")
    assert check_remote_freshness(store.load()) == {"stale": [], "unknown": []}

    result = publish(store.load(), store)
    assert result["published"] is True
    assert result["warnings"] == []


def test_repository_without_remote_is_ignored(tmp_path: Path) -> None:
    store, _, source = _home(tmp_path)
    git(source, "remote", "remove", "origin")

    assert check_remote_freshness(store.load()) == {"stale": [], "unknown": []}


def test_disabled_repository_is_not_checked(tmp_path: Path) -> None:
    store, _, _ = _home(tmp_path)
    _push_from_elsewhere(tmp_path, tmp_path / "source-remote.git")
    settings = store.load()
    settings.repositories["sample-app"].enabled = False

    assert check_remote_freshness(settings) == {"stale": [], "unknown": []}


def test_unreachable_remote_is_reported_as_warning_without_stopping_publish(tmp_path: Path) -> None:
    store, _, source = _home(tmp_path)
    git(source, "remote", "set-url", "origin", str(tmp_path / "missing-remote.git"))

    check = check_remote_freshness(store.load())
    assert check["stale"] == []
    assert len(check["unknown"]) == 1 and "確認できませんでした" in check["unknown"][0]

    result = publish(store.load(), store)
    assert result["published"] is True
    assert any("sample-app" in warning and "確認できませんでした" in warning for warning in result["warnings"])


def test_api_publish_reports_stale_remote_and_accepts_skip(tmp_path: Path) -> None:
    store, _, _ = _home(tmp_path)
    _push_from_elsewhere(tmp_path, tmp_path / "source-remote.git")
    client = make_client(store)
    headers = auth_headers(client)

    blocked = client.post("/api/home/publish", json={}, headers=headers)
    assert blocked.status_code == 400
    assert "リモートの最新を取り込んでいない" in blocked.json()["detail"]

    forced = client.post("/api/home/publish", json={"skip_remote_check": True}, headers=headers)
    assert forced.status_code == 200
    assert forced.json()["published"] is True
