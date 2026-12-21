"""
会社側で、アプリルートの外にあるフォルダ（OpenCode のハーネスなど）を初めてパッチの対象にするときのテスト

GitHub の ZIP を展開しただけのフォルダには .git が無い。そのままでは適用できないので、
設定（company_repo_paths）で場所を指定し、画面から一度だけ Git の管理を始める。

仕様:
- test_mapped_folder_without_git_is_listed_as_needs_init: 場所を指定したフォルダに .git が無ければ、理由つきで一覧に出る
- test_start_then_apply_first_patch: 管理を始めた後、起点から作った最初のパッチ（000001）がそのまま適用できる
- test_start_does_not_commit_ignored_files: .gitignore の対象（会社の設定）は履歴に入れず、適用でも消さない
- test_start_refuses_secrets_and_leaves_no_git: 秘密が入りうるファイルが除外されていなければ、何も残さず止まる
- test_start_refuses_unsafe_targets: 未指定・フォルダ無し・管理済み・.gitignore 無し・リンクの集まりは断る
- test_folder_inside_another_repository_is_not_treated_as_managed: 親フォルダのリポジトリへ適用しない
- test_api_saves_mapping_and_starts_management: 設定の保存から管理の開始までを API で行える（トークン必須）
"""
from __future__ import annotations

from pathlib import Path

import pytest

import rep_patch.company as company_module
from rep_patch.company import (
    apply_archive,
    inspect_archive,
    list_company_repositories,
    start_company_repository,
)
from rep_patch.config import RepositoryConfig, Settings, SettingsStore
from rep_patch.errors import RepPatchError
from rep_patch.home import publish
from helpers import auth_headers, commit_all, git, init_repo, make_client, make_patch_repo

PASSWORD = "test-password"
REPO_ID = "opencode_gpt_myao"
IGNORE = "opencode.json*\n*.local.json\n/service.json\n"


def _company_folder(root: Path) -> Path:
    """GitHub の ZIP を展開し、会社の設定を足した状態（.git は無い）"""
    folder = root / "company-home" / ".config" / "opencode"
    folder.mkdir(parents=True)
    (folder / ".gitignore").write_text(IGNORE, encoding="utf-8")
    (folder / "AGENTS.md").write_text("v1\n", encoding="utf-8")
    (folder / "old.md").write_text("old\n", encoding="utf-8")
    (folder / "opencode.json").write_text('{"apiKey": "company"}\n', encoding="utf-8")
    return folder


def _settings(folder: Path, **values) -> Settings:
    return Settings(
        mode="company",
        company_repo_paths={REPO_ID: str(folder)},
        patch_password=PASSWORD,
        **values,
    )


def test_mapped_folder_without_git_is_listed_as_needs_init(tmp_path: Path) -> None:
    folder = _company_folder(tmp_path)
    [item] = list_company_repositories(_settings(folder))
    assert item["repo_id"] == REPO_ID
    assert item["needs_init"] is True
    assert "Gitの管理" in item["error"]


def test_start_then_apply_first_patch(tmp_path: Path) -> None:
    home = init_repo(tmp_path / "home" / REPO_ID)
    (home / ".gitignore").write_text(IGNORE, encoding="utf-8")
    (home / "AGENTS.md").write_text("v1\n", encoding="utf-8")
    (home / "old.md").write_text("old\n", encoding="utf-8")
    baseline = commit_all(home, "GitHub で運んだ版")
    (home / "AGENTS.md").write_text("v2\n", encoding="utf-8")
    (home / "old.md").unlink()
    (home / "skills").mkdir()
    (home / "skills" / "new.md").write_text("new\n", encoding="utf-8")
    commit_all(home, "次回の版")

    downloads = tmp_path / "downloads"
    downloads.mkdir()
    store = SettingsStore(tmp_path / "home-settings.json")
    home_settings = Settings(
        mode="home",
        patch_repo=str(make_patch_repo(tmp_path / "patches")),
        patch_password=PASSWORD,
        download_dir=str(downloads),
        repositories={
            REPO_ID: RepositoryConfig(REPO_ID, REPO_ID, str(home), branch="main", baseline_commit=baseline)
        },
    )
    store.save(home_settings)
    published = publish(home_settings, store)
    zip_path = published["bundle_path"]

    folder = _company_folder(tmp_path)
    settings = _settings(folder, download_dir=str(downloads))
    [before] = inspect_archive(settings, zip_path)["repositories"]
    assert "Gitの管理" in before["mapping_error"]
    assert start_company_repository(settings, REPO_ID)["repo_id"] == REPO_ID

    outcome = apply_archive(settings, zip_path)
    assert [item["status"] for item in outcome["results"]] == ["applied"]
    assert (folder / "AGENTS.md").read_text(encoding="utf-8") == "v2\n"
    assert (folder / "skills" / "new.md").is_file()
    assert not (folder / "old.md").exists()
    assert "company" in (folder / "opencode.json").read_text(encoding="utf-8")


def test_start_does_not_commit_ignored_files(tmp_path: Path) -> None:
    folder = _company_folder(tmp_path)
    settings = _settings(folder)
    start_company_repository(settings, REPO_ID)
    assert git(folder, "ls-files").decode().split() == [".gitignore", "AGENTS.md", "old.md"]
    [item] = list_company_repositories(settings)
    assert (item["needs_init"], item["clean"], item["confirmed_sequence"], item["error"]) == (False, True, 0, "")
    assert item["branch"] == "main"


@pytest.mark.parametrize("name", ["service.json", "opencode.json.bak", ".env", "skills/x/config.local.json"])
def test_start_refuses_secrets_and_leaves_no_git(tmp_path: Path, name: str) -> None:
    folder = _company_folder(tmp_path)
    (folder / ".gitignore").write_text("opencode.json\n", encoding="utf-8")
    secret = folder / name
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text("secret\n", encoding="utf-8")
    with pytest.raises(RepPatchError, match=Path(name).name):
        start_company_repository(_settings(folder), REPO_ID)
    assert not (folder / ".git").exists()
    assert secret.is_file()


def test_start_refuses_unsafe_targets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _company_folder(tmp_path)
    with pytest.raises(RepPatchError, match="場所が指定されていません"):
        start_company_repository(Settings(mode="company"), REPO_ID)
    with pytest.raises(RepPatchError, match="見つかりません"):
        start_company_repository(_settings(tmp_path / "missing"), REPO_ID)

    monkeypatch.setattr(company_module, "_is_link", lambda path: path.name == "AGENTS.md")
    with pytest.raises(RepPatchError, match="リンク"):
        start_company_repository(_settings(folder), REPO_ID)
    monkeypatch.undo()

    (folder / ".gitignore").unlink()
    with pytest.raises(RepPatchError, match=".gitignore"):
        start_company_repository(_settings(folder), REPO_ID)
    assert not (folder / ".git").exists()

    (folder / ".gitignore").write_text(IGNORE, encoding="utf-8")
    start_company_repository(_settings(folder), REPO_ID)
    with pytest.raises(RepPatchError, match="既に"):
        start_company_repository(_settings(folder), REPO_ID)


def test_folder_inside_another_repository_is_not_treated_as_managed(tmp_path: Path) -> None:
    folder = _company_folder(tmp_path)
    git(tmp_path / "company-home", "init")
    [item] = list_company_repositories(_settings(folder))
    assert item["needs_init"] is True
    with pytest.raises(RepPatchError, match="Gitの管理"):
        company_module.resolve_company_repo_by_id(_settings(folder), REPO_ID)


def test_api_saves_mapping_and_starts_management(tmp_path: Path) -> None:
    folder = _company_folder(tmp_path)
    store = SettingsStore(tmp_path / "settings.json")
    store.save(Settings(mode="company"))
    client = make_client(store)
    url = f"/api/company/repositories/{REPO_ID}/start"
    assert client.post(url).status_code == 403
    headers = auth_headers(client)
    saved = client.put("/api/settings", json={"values": {"company_repo_paths": {REPO_ID: str(folder)}}}, headers=headers)
    assert saved.json()["company_repo_paths"] == {REPO_ID: str(folder)}
    assert client.post(url, headers=headers).status_code == 200
    [item] = client.get("/api/company/repositories").json()["repositories"]
    assert item["needs_init"] is False
