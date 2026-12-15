"""
直近の公開を取り戻す（retract_last_publish / POST /api/home/retract）のテスト

仕様:
- test_retract_restores_patch_repo_and_settings: 取り戻すとパッチ専用リポジトリが公開前の内容に戻り（新しいコミットでpush）、
  published_commit と last_sequence が公開前の値に戻る。今回分ZIPも消える
- test_republish_after_retract_reuses_sequence_and_includes_new_change: 取り戻した後の再公開は同じ連番で、入れ忘れた変更も含む
- test_retract_keeps_previous_packages: 2回目の公開を取り戻すと、1回目のパッケージとインデックスが戻る
- test_retract_only_once_and_requires_record: 記録が無ければ（2回目の取り戻しも）拒否する
- test_retract_refuses_when_patch_repo_changed: 公開後にパッチ専用リポジトリへ別のコミットがあれば拒否する
- test_retract_deletes_github_release_and_tag: GitHub Release とタグを削除する。削除の失敗は取り戻し自体を失敗にしない
- test_last_publish_api_and_retract_api: GET /api/home/last-publish で確認内容を返し、POST /api/home/retract で取り戻す
- test_reset_clears_last_publish_record: パッチ履歴リセット後は取り戻せない
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import rep_patch.home as home_module
from helpers import auth_headers, commit_all, git, init_repo, make_client, make_patch_repo
from rep_patch.config import RepositoryConfig, Settings, SettingsStore
from rep_patch.errors import RepPatchError
from rep_patch.home import publish, reset_repository_patches, retract_last_publish


def _setup(tmp_path: Path, **extra) -> tuple[Path, Path, SettingsStore, Settings, str]:
    source = init_repo(tmp_path / "source" / "sample-app")
    (source / "app.txt").write_text("v1\n", encoding="utf-8")
    baseline = commit_all(source, "v1")
    patch_repo = make_patch_repo(tmp_path / "patch")
    download_dir = tmp_path / "downloads"
    download_dir.mkdir()
    store = SettingsStore(tmp_path / "data" / "settings.local.json")
    settings = Settings(
        mode="home",
        patch_repo=str(patch_repo),
        patch_password="test-password",
        download_dir=str(download_dir),
        repositories={
            "sample-app": RepositoryConfig(
                repo_id="sample-app",
                display_name="sample-app",
                path=str(source),
                branch="main",
                baseline_commit=baseline,
            )
        },
        **extra,
    )
    store.save(settings)
    return source, patch_repo, store, settings, baseline


def _change(source: Path, name: str, text: str) -> str:
    (source / name).write_text(text, encoding="utf-8")
    return commit_all(source, f"change {name}")


def _tracked_files(repo: Path) -> list[str]:
    return sorted(git(repo, "ls-files").decode().splitlines())


def test_retract_restores_patch_repo_and_settings(tmp_path: Path) -> None:
    source, patch_repo, store, settings, baseline = _setup(tmp_path)
    files_before = _tracked_files(patch_repo)
    _change(source, "app.txt", "v2\n")

    result = publish(store.load(), store)
    assert result["published"] is True
    bundle_path = Path(result["bundle_path"])
    assert bundle_path.exists()
    published_head = git(patch_repo, "rev-parse", "HEAD").decode().strip()

    summary = home_module.last_publish_summary(store.load())
    assert summary is not None
    assert [(p["repo_id"], p["sequence"]) for p in summary["packages"]] == [("sample-app", 1)]
    assert summary["bundle_path"] == str(bundle_path)

    retracted = retract_last_publish(store.load(), store)
    assert retracted["retracted"] is True
    assert retracted["bundle_deleted"] is True

    # 新しいコミットとして公開前の内容に戻し、通常の push で送る（履歴は書き換えない）
    assert git(patch_repo, "rev-parse", "HEAD~1").decode().strip() == published_head
    assert _tracked_files(patch_repo) == files_before
    assert not (patch_repo / "packages").exists()
    assert git(patch_repo, "status", "--porcelain").decode() == ""
    assert git(patch_repo, "rev-list", "--count", "@{u}..HEAD").decode().strip() == "0"

    saved = store.load()
    assert saved.repositories["sample-app"].published_commit == ""
    assert saved.repositories["sample-app"].last_sequence == 0
    assert saved.last_publish == {}
    assert not bundle_path.exists()


def test_republish_after_retract_reuses_sequence_and_includes_new_change(tmp_path: Path) -> None:
    source, patch_repo, store, settings, baseline = _setup(tmp_path)
    _change(source, "app.txt", "v2\n")
    publish(store.load(), store)
    retract_last_publish(store.load(), store)

    target = _change(source, "forgotten.txt", "forgotten\n")
    result = publish(store.load(), store)
    assert result["published"] is True
    manifest = result["packages"][0]
    assert manifest["sequence"] == 1
    assert manifest["source_from_commit"] == baseline
    assert manifest["source_to_commit"] == target
    added = {item["path"] for item in manifest["added_files"]}
    assert {"app.txt", "forgotten.txt"} <= added
    assert store.load().repositories["sample-app"].last_sequence == 1


def test_retract_keeps_previous_packages(tmp_path: Path) -> None:
    source, patch_repo, store, settings, baseline = _setup(tmp_path)
    first_target = _change(source, "app.txt", "v2\n")
    publish(store.load(), store)
    files_after_first = _tracked_files(patch_repo)
    index_after_first = (patch_repo / "package-index.json").read_text(encoding="utf-8")

    _change(source, "app.txt", "v3\n")
    publish(store.load(), store)
    assert (patch_repo / "packages" / "sample-app" / "000002").exists()

    retract_last_publish(store.load(), store)
    assert _tracked_files(patch_repo) == files_after_first
    assert (patch_repo / "package-index.json").read_text(encoding="utf-8") == index_after_first
    config = store.load().repositories["sample-app"]
    assert config.published_commit == first_target
    assert config.last_sequence == 1

    # 取り戻した後の公開は #000002 を作り直す
    result = publish(store.load(), store)
    assert result["packages"][0]["sequence"] == 2
    assert result["packages"][0]["source_from_commit"] == first_target


def test_retract_only_once_and_requires_record(tmp_path: Path) -> None:
    source, patch_repo, store, settings, baseline = _setup(tmp_path)
    with pytest.raises(RepPatchError, match="取り戻せる公開がありません"):
        retract_last_publish(store.load(), store)

    _change(source, "app.txt", "v2\n")
    publish(store.load(), store)
    retract_last_publish(store.load(), store)
    with pytest.raises(RepPatchError, match="取り戻せる公開がありません"):
        retract_last_publish(store.load(), store)


def test_retract_refuses_when_patch_repo_changed(tmp_path: Path) -> None:
    source, patch_repo, store, settings, baseline = _setup(tmp_path)
    _change(source, "app.txt", "v2\n")
    publish(store.load(), store)
    (patch_repo / "README.md").write_text("edited\n", encoding="utf-8")
    other = commit_all(patch_repo, "manual edit")

    with pytest.raises(RepPatchError, match="パッチ専用リポジトリが公開後に変わっている"):
        retract_last_publish(store.load(), store)
    assert git(patch_repo, "rev-parse", "HEAD").decode().strip() == other
    assert store.load().repositories["sample-app"].last_sequence == 1


def test_retract_deletes_github_release_and_tag(tmp_path: Path, monkeypatch) -> None:
    source, patch_repo, store, settings, baseline = _setup(
        tmp_path, github_token="fake-token", github_repo="owner/patches"
    )
    monkeypatch.setattr(
        home_module,
        "create_github_release",
        MagicMock(return_value={"id": 999, "html_url": "https://example.invalid/r/999", "upload_url": ""}),
    )
    _change(source, "app.txt", "v2\n")
    result = publish(store.load(), store)
    assert result["release_url"] == "https://example.invalid/r/999"

    summary = home_module.last_publish_summary(store.load())
    assert summary["release"]["release_id"] == 999
    assert summary["release"]["html_url"] == "https://example.invalid/r/999"
    tag_name = summary["release"]["tag_name"]
    assert tag_name.startswith("v")

    delete_mock = MagicMock(side_effect=home_module.GitHubApiError("タグ削除エラー"))
    monkeypatch.setattr(home_module, "delete_github_release", delete_mock)
    retracted = retract_last_publish(store.load(), store)
    delete_mock.assert_called_once_with(
        token="fake-token", repo_slug="owner/patches", release_id=999, tag_name=tag_name
    )
    # Release の削除に失敗しても、パッチ専用リポジトリと設定は戻す
    assert retracted["retracted"] is True
    assert retracted["release_deleted"] is False
    assert "タグ削除エラー" in retracted["release_error"]
    assert store.load().repositories["sample-app"].last_sequence == 0


def test_last_publish_api_and_retract_api(tmp_path: Path) -> None:
    source, patch_repo, store, settings, baseline = _setup(tmp_path)
    client = make_client(store)
    assert client.get("/api/home/last-publish").json() == {"last_publish": None}

    _change(source, "app.txt", "v2\n")
    headers = auth_headers(client)
    assert client.post("/api/home/publish", headers=headers, json={"skip_remote_check": True}).status_code == 200
    summary = client.get("/api/home/last-publish").json()["last_publish"]
    assert summary["packages"][0]["display_name"] == "sample-app"
    assert summary["packages"][0]["sequence"] == 1

    assert client.post("/api/home/retract").status_code in (401, 403)
    response = client.post("/api/home/retract", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["retracted"] is True
    assert client.get("/api/home/last-publish").json() == {"last_publish": None}


def test_reset_clears_last_publish_record(tmp_path: Path) -> None:
    source, patch_repo, store, settings, baseline = _setup(tmp_path)
    _change(source, "app.txt", "v2\n")
    publish(store.load(), store)
    reset_repository_patches(store.load(), store, "sample-app")
    assert store.load().last_publish == {}
    with pytest.raises(RepPatchError, match="取り戻せる公開がありません"):
        retract_last_publish(store.load(), store)


def test_settings_update_does_not_touch_last_publish(tmp_path: Path) -> None:
    source, patch_repo, store, settings, baseline = _setup(tmp_path)
    _change(source, "app.txt", "v2\n")
    publish(store.load(), store)
    record = store.load().last_publish
    assert record
    store.update({"last_publish": {}, "download_dir": str(tmp_path / "downloads")})
    assert store.load().last_publish == record
