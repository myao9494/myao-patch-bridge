"""
APIエンドポイントおよびPWA配信セキュリティのテスト

仕様:
- test_api_requires_session_token_for_mutation: 状態変更APIに対するセッショントークン検証
- test_pwa_is_served_with_local_only_security_headers: PWA静的ファイル配信とローカル専用セキュリティヘッダーの検証
- test_company_api_repositories_and_commit: 会社側リポジトリ一覧・個別コミットAPIの検証
- test_company_api_init_sequence: 会社側リポジトリ適用開始番号指定APIおよびstate.json生成の検証
- test_api_open_vscode: VS Code起動APIの検証（正常系・異常系・VS Code未検出）
- test_api_open_antigravity: Antigravity起動APIの検証（正常系・異常系・Antigravity未検出）
- test_company_api_delete_repository: 会社側リポジトリカードの削除（除外）APIおよび一覧からの非表示、実ディレクトリ保持の検証
- test_home_api_reset_repository: 自宅側リポジトリパッチ履歴リセットAPI（POST /api/repositories/{repo_id}/reset）の検証
- test_api_listen_host_update: 待受ホスト（listen_host）の更新とバリデーション検証
- test_api_vpn_access_permission: listen_hostに応じたVPN/プライベートIPおよびパブリックIPのアクセス制御検証
- test_settings_store_overrides: SettingsStoreの起動引数オーバーライド（実行時のみ有効）の検証
- test_detect_tailscale_dns_name: Tailscale MagicDNS検出処理の検証
- test_api_verify_repository / test_api_publish_blocked_by_verification_error / test_api_verify_with_clean_verify_ignore_patterns: 会社環境シミュレーション検証APIと公開前ガードの検証
- test_api_rejects_foreign_host_header: 無関係なドメイン名を指すHostヘッダー（DNSリバインディング）の遮断検証
- test_api_company_apply_flow: ZIP一覧・検証・一括適用・個別適用APIの通し検証（旧画面が送る correction 指定は無視）
- test_api_diagnostics: 環境診断APIが全項目成功を返す検証
- test_api_publish_requires_home_mode: 会社モードでは公開APIを拒否する検証
"""
from __future__ import annotations

import subprocess

import pytest

from helpers import auth_headers, commit_all, init_repo, make_client, make_patch_repo
from rep_patch.config import RepositoryConfig, Settings, SettingsStore


def test_api_requires_session_token_for_mutation(tmp_path) -> None:
    store = SettingsStore(tmp_path / "settings.local.json")
    client = make_client(store)
    assert client.get("/api/health").status_code == 200
    assert client.put("/api/settings", json={"values": {"mode": "home"}}).status_code == 403
    token = client.get("/api/session").json()["token"]
    response = client.put(
        "/api/settings",
        json={"values": {"mode": "home"}},
        headers={"X-Rep-Patch-Token": token},
    )
    assert response.status_code == 200
    assert response.json()["mode"] == "home"

    # github_token の設定・マスク・保持の検証
    res_update = client.put(
        "/api/settings",
        json={"values": {"github_token": "ghp_secret_12345", "github_repo": "user/repo"}},
        headers={"X-Rep-Patch-Token": token},
    )
    assert res_update.status_code == 200
    assert res_update.json()["github_token"] == "********"
    assert res_update.json()["github_token_configured"] is True
    assert res_update.json()["github_repo"] == "user/repo"

    # 実設定ファイルには平文で保存されていること
    assert store.load().github_token == "ghp_secret_12345"

    # ******** で更新しても元のトークンが維持されること
    res_keep = client.put(
        "/api/settings",
        json={"values": {"github_token": "********", "chunk_size_mib": 25}},
        headers={"X-Rep-Patch-Token": token},
    )
    assert res_keep.status_code == 200
    assert store.load().github_token == "ghp_secret_12345"
    assert store.load().chunk_size_mib == 25


def test_pwa_is_served_with_local_only_security_headers(tmp_path) -> None:
    client = make_client(SettingsStore(tmp_path / "settings.local.json"))
    response = client.get("/")
    assert response.status_code == 200
    assert "Myao Control" in response.text
    assert response.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in response.headers["content-security-policy"]
    manifest = client.get("/manifest.webmanifest")
    assert manifest.status_code == 200
    assert '"display": "standalone"' in manifest.text


def test_company_api_repositories_and_commit(tmp_path, git_helpers) -> None:
    git, init_repo = git_helpers
    company_root = tmp_path / "company-apps"
    app_repo = init_repo(company_root / "my-app")
    (app_repo / "main.py").write_text("print('hello')\n", encoding="utf-8")
    git(app_repo, "add", "-A")
    git(app_repo, "commit", "-m", "init")

    store = SettingsStore(tmp_path / "settings.local.json")
    store.update({"mode": "company", "company_apps_root": str(company_root)})
    client = make_client(store)

    # 一覧取得
    res = client.get("/api/company/repositories")
    assert res.status_code == 200
    repos = res.json()["repositories"]
    assert len(repos) == 1
    assert repos[0]["repo_id"] == "my-app"
    assert repos[0]["clean"] is True

    # 変更を作成
    (app_repo / "main.py").write_text("print('hello updated')\n", encoding="utf-8")

    # 個別コミット実行
    token = client.get("/api/session").json()["token"]
    commit_res = client.post(
        "/api/company/commit-pending",
        json={"repo_id": "my-app"},
        headers={"X-Rep-Patch-Token": token},
    )
    assert commit_res.status_code == 200
    results = commit_res.json()["results"]
    assert len(results) == 1
    assert results[0]["status"] == "committed"


def test_company_api_init_sequence(tmp_path, git_helpers) -> None:
    """会社側リポジトリの適用開始番号指定APIおよびstate.json生成のテスト"""
    git, init_repo = git_helpers
    company_root = tmp_path / "company-apps"
    app_repo = init_repo(company_root / "my-app")
    (app_repo / "main.py").write_text("print('hello')\n", encoding="utf-8")
    git(app_repo, "add", "-A")
    git(app_repo, "commit", "-m", "init")

    store = SettingsStore(tmp_path / "settings.local.json")
    store.update({"mode": "company", "company_apps_root": str(company_root)})
    client = make_client(store)

    token = client.get("/api/session").json()["token"]

    # 1. 個別リポジトリの開始番号設定（start_sequence=2）
    res = client.post(
        "/api/company/repositories/my-app/sequence",
        json={"start_sequence": 2},
        headers={"X-Rep-Patch-Token": token},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["repo_id"] == "my-app"
    assert data["start_sequence"] == 2
    assert data["confirmed_sequence"] == 1

    # state.json が実際に生成されていることを確認
    state_file = app_repo / ".git" / "rep-patch" / "state.json"
    assert state_file.is_file()

    # 2. 一覧APIに反映されているか確認
    repos_res = client.get("/api/company/repositories")
    assert repos_res.status_code == 200
    target_repo = next(r for r in repos_res.json()["repositories"] if r["repo_id"] == "my-app")
    assert target_repo["confirmed_sequence"] == 1

    # 3. 全リポジトリ一括の開始番号設定（start_sequence=5）
    res_all = client.post(
        "/api/company/repositories/sequence-all",
        json={"start_sequence": 5},
        headers={"X-Rep-Patch-Token": token},
    )
    assert res_all.status_code == 200
    results_all = res_all.json()["results"]
    assert len(results_all) == 1
    assert results_all[0]["confirmed_sequence"] == 4


def test_api_open_vscode(tmp_path, monkeypatch) -> None:
    """VS Code起動APIのテスト（正常系・存在しないパス・VS Code未検出）"""
    store = SettingsStore(tmp_path / "settings.local.json")
    client = make_client(store)
    token = client.get("/api/session").json()["token"]

    target_dir = tmp_path / "sample-app"
    target_dir.mkdir()

    # 1. 正常系: code コマンドが見つかり、Popen が呼び出される
    calls = []

    def fake_which(cmd):
        return "/usr/local/bin/code" if cmd == "code" else None

    def fake_popen(cmd):
        calls.append(cmd)

    import shutil
    import subprocess

    monkeypatch.setattr(shutil, "which", fake_which)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    res = client.post(
        "/api/open-vscode",
        json={"path": str(target_dir)},
        headers={"X-Rep-Patch-Token": token},
    )
    assert res.status_code == 200
    assert res.json()["status"] == "ok"
    assert len(calls) == 1
    assert calls[0] == ["/usr/local/bin/code", str(target_dir)]

    # 2. 異常系: 存在しないパス
    res_missing = client.post(
        "/api/open-vscode",
        json={"path": str(tmp_path / "not-exist")},
        headers={"X-Rep-Patch-Token": token},
    )
    assert res_missing.status_code == 400
    assert "見つかりません" in res_missing.json()["detail"] or "存在しません" in res_missing.json()["detail"]

    # 3. 異常系: VS Code がインストールされていない（which が None を返す）
    monkeypatch.setattr(shutil, "which", lambda cmd: None)
    res_no_code = client.post(
        "/api/open-vscode",
        json={"path": str(target_dir)},
        headers={"X-Rep-Patch-Token": token},
    )
    assert res_no_code.status_code == 400
    assert "VS Code" in res_no_code.json()["detail"]


def test_api_open_antigravity(tmp_path, monkeypatch) -> None:
    """Antigravity起動APIのテスト（正常系・存在しないパス・Antigravity未検出）"""
    store = SettingsStore(tmp_path / "settings.local.json")
    client = make_client(store)
    token = client.get("/api/session").json()["token"]

    target_dir = tmp_path / "sample-app"
    target_dir.mkdir()

    # 1. 正常系: antigravity-ide コマンドが見つかり、Popen が呼び出される
    calls = []

    def fake_which(cmd):
        return "/usr/local/bin/antigravity-ide" if cmd in ("antigravity-ide", "antigravity") else None

    def fake_popen(cmd):
        calls.append(cmd)

    import shutil
    import subprocess

    monkeypatch.setattr(shutil, "which", fake_which)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    res = client.post(
        "/api/open-antigravity",
        json={"path": str(target_dir)},
        headers={"X-Rep-Patch-Token": token},
    )
    assert res.status_code == 200
    assert res.json()["status"] == "ok"
    assert len(calls) == 1
    assert calls[0] == ["/usr/local/bin/antigravity-ide", str(target_dir)]

    # 2. 異常系: 存在しないパス
    res_missing = client.post(
        "/api/open-antigravity",
        json={"path": str(tmp_path / "not-exist")},
        headers={"X-Rep-Patch-Token": token},
    )
    assert res_missing.status_code == 400
    assert "見つかりません" in res_missing.json()["detail"] or "存在しません" in res_missing.json()["detail"]

    # 3. 異常系: Antigravity がインストールされていない
    monkeypatch.setattr(shutil, "which", lambda cmd: None)
    # 既知のインストール先へのフォールバックも見つからない状態にする
    monkeypatch.setattr("rep_patch.editors.find_antigravity_command", lambda: None)
    res_no_app = client.post(
        "/api/open-antigravity",
        json={"path": str(target_dir)},
        headers={"X-Rep-Patch-Token": token},
    )
    assert res_no_app.status_code == 400
    assert "Antigravity" in res_no_app.json()["detail"]



def test_company_api_delete_repository(tmp_path, git_helpers) -> None:
    """会社側リポジトリカードの削除（除外）APIのテスト"""
    git, init_repo = git_helpers
    company_root = tmp_path / "company-apps"
    repo1 = init_repo(company_root / "app-one")
    (repo1 / "main.py").write_text("print('one')\n", encoding="utf-8")
    git(repo1, "add", "-A")
    git(repo1, "commit", "-m", "init one")

    repo2 = init_repo(company_root / "app-two")
    (repo2 / "main.py").write_text("print('two')\n", encoding="utf-8")
    git(repo2, "add", "-A")
    git(repo2, "commit", "-m", "init two")

    store = SettingsStore(tmp_path / "settings.local.json")
    store.update({"mode": "company", "company_apps_root": str(company_root)})
    client = make_client(store)

    # 初期状態で2つのリポジトリが検出される
    res = client.get("/api/company/repositories")
    assert res.status_code == 200
    repos = res.json()["repositories"]
    assert len(repos) == 2
    repo_ids = [r["repo_id"] for r in repos]
    assert "app-one" in repo_ids
    assert "app-two" in repo_ids

    # トークンなしでの削除は403
    res_no_token = client.delete("/api/company/repositories/app-one")
    assert res_no_token.status_code == 403

    # トークンありで app-one のカードを削除
    token = client.get("/api/session").json()["token"]
    del_res = client.delete(
        "/api/company/repositories/app-one",
        headers={"X-Rep-Patch-Token": token},
    )
    assert del_res.status_code == 200
    assert del_res.json() == {"deleted": True, "repo_id": "app-one"}

    # 削除後、一覧から app-one が除外され app-two のみになる
    res_after = client.get("/api/company/repositories")
    assert res_after.status_code == 200
    repos_after = res_after.json()["repositories"]
    assert len(repos_after) == 1
    assert repos_after[0]["repo_id"] == "app-two"

    # 実ディレクトリおよびファイル・Git履歴は保持されている
    assert (repo1 / "main.py").exists()
    assert (repo1 / ".git").is_dir()
    assert (repo1 / "main.py").read_text(encoding="utf-8") == "print('one')\n"

    # 設定ファイルに除外IDが保存されている
    loaded = store.load()
    assert "app-one" in loaded.company_excluded_repo_ids


def test_home_api_reset_repository(tmp_path, git_helpers) -> None:
    git, init_repo = git_helpers
    source = init_repo(tmp_path / "source" / "sample-app")
    git(source, "branch", "-M", "main")
    (source / "app.txt").write_text("base\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "base")
    baseline = git(source, "rev-parse", "HEAD").decode().strip()

    (source / "app.txt").write_text("change 1\n", encoding="utf-8")
    git(source, "add", "-A")
    git(source, "commit", "-m", "commit 1")

    remote = tmp_path / "patch-remote.git"
    remote.mkdir()
    git(remote, "init", "--bare")
    patch_repo = init_repo(tmp_path / "myao_app_patch")
    git(patch_repo, "branch", "-M", "main")
    (patch_repo / "README.md").write_text("patches\n", encoding="utf-8")
    git(patch_repo, "add", "-A")
    git(patch_repo, "commit", "-m", "initial")
    git(patch_repo, "remote", "add", "origin", str(remote))
    git(patch_repo, "push", "-u", "origin", "main")

    from rep_patch.config import RepositoryConfig, Settings
    from rep_patch.home import publish

    settings_path = tmp_path / "settings.local.json"
    store = SettingsStore(settings_path)
    settings = Settings(
        mode="home",
        patch_repo=str(patch_repo),
        patch_password="test-password",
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
    store.save(settings)

    # パッチを公開
    publish(settings, store)
    assert (patch_repo / "packages" / "sample-app" / "000001").exists()
    assert store.load().repositories["sample-app"].published_commit != ""

    client = make_client(store)

    # トークンなしのリセット要求は403
    res_no_token = client.post("/api/repositories/sample-app/reset", json={})
    assert res_no_token.status_code == 403

    # トークンありでリセット要求
    token = client.get("/api/session").json()["token"]
    res = client.post(
        "/api/repositories/sample-app/reset",
        json={},
        headers={"X-Rep-Patch-Token": token},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["reset"] is True
    assert data["repo_id"] == "sample-app"
    assert not (patch_repo / "packages" / "sample-app").exists()
    assert store.load().repositories["sample-app"].published_commit == ""


def test_api_listen_host_update(tmp_path) -> None:
    store = SettingsStore(tmp_path / "settings.local.json")
    client = make_client(store)
    token = client.get("/api/session").json()["token"]

    # 0.0.0.0 やプライベートIPへの更新が成功すること
    res = client.put(
        "/api/settings",
        json={"values": {"listen_host": "0.0.0.0"}},
        headers={"X-Rep-Patch-Token": token},
    )
    assert res.status_code == 200
    assert res.json()["listen_host"] == "0.0.0.0"
    assert store.load().listen_host == "0.0.0.0"

    # Tailscale等のFQDN/ホスト名への更新も成功すること
    res_hostname = client.put(
        "/api/settings",
        json={"values": {"listen_host": "mineomacbook-air.taild3cb7c.ts.net"}},
        headers={"X-Rep-Patch-Token": token},
    )
    assert res_hostname.status_code == 200
    assert res_hostname.json()["listen_host"] == "mineomacbook-air.taild3cb7c.ts.net"
    assert store.load().listen_host == "mineomacbook-air.taild3cb7c.ts.net"

    # 不正なホスト（スペースや不正文字）は400エラー
    res_err = client.put(
        "/api/settings",
        json={"values": {"listen_host": "invalid host name"}},
        headers={"X-Rep-Patch-Token": token},
    )
    assert res_err.status_code == 400


def test_api_vpn_access_permission(tmp_path) -> None:
    store = SettingsStore(tmp_path / "settings.local.json")

    # 1. デフォルト (listen_host="127.0.0.1") の場合
    # プライベートIP / VPN (192.168.1.50) からのアクセスは403
    assert make_client(store, "192.168.1.50").get("/api/health").status_code == 403

    # 2. listen_host="0.0.0.0" の場合
    store.update({"listen_host": "0.0.0.0"})

    # Tailscale IP (100.64.0.5) からのアクセスは200
    assert make_client(store, "100.64.0.5").get("/api/health").status_code == 200

    # 家の LAN（プライベートIP）は、access.local.json に書かなければ403
    response = make_client(store, "192.168.1.50").get("/api/health")
    assert response.status_code == 403
    assert "access.local.json" in response.json()["detail"]

    # パブリックIP (8.8.8.8) からのアクセスは403で遮断
    assert make_client(store, "8.8.8.8").get("/api/health").status_code == 403

    # 3. 起動引数（--allow-vpn 相当）で一時的に許可した場合も、保存済み設定を変えずに許可される
    local_store = SettingsStore(tmp_path / "local-only.json")
    assert make_client(local_store, "100.64.0.5").get("/api/health").status_code == 403
    overridden = SettingsStore(tmp_path / "local-only.json", overrides={"listen_host": "0.0.0.0"})
    assert make_client(overridden, "100.64.0.5").get("/api/health").status_code == 200


def test_api_access_file_allows_lan_and_extra_hosts(tmp_path, monkeypatch) -> None:
    """access.local.json（ほかのアプリと同じ書き方）で、家の LAN やホスト名を足せる。書き換えると次のリクエストから効く"""
    access = tmp_path / "access.local.json"
    monkeypatch.setenv("MYAO_ACCESS_FILE", str(access))
    store = SettingsStore(tmp_path / "settings.local.json")
    store.update({"listen_host": "0.0.0.0"})
    client = make_client(store, "192.168.1.50")
    assert client.get("/api/health").status_code == 403
    access.write_text('{"allowedClients": ["127.0.0.1", "::1", "192.168.1.0/24"], "extraHosts": ["patch.corp.example"]}',
                      encoding="utf-8")
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/health", headers={"host": "patch.corp.example:17345"}).status_code == 200
    assert client.get("/api/health", headers={"host": "evil.example.com"}).status_code == 403


def test_settings_store_overrides(tmp_path) -> None:
    path = tmp_path / "settings.local.json"
    store = SettingsStore(path, overrides={"listen_host": "0.0.0.0", "listen_port": 18000})
    settings = store.load_effective()
    assert settings.listen_host == "0.0.0.0"
    assert settings.listen_port == 18000


def test_detect_tailscale_dns_name(monkeypatch) -> None:
    from rep_patch.main import detect_tailscale_dns_name

    # 正常系: status --json で Self.DNSName が取得できる場合
    dummy_json = '{"Self": {"DNSName": "my-pc.tail12345.ts.net."}}'

    class DummyCompletedProcess:
        returncode = 0
        stdout = dummy_json

    monkeypatch.setattr("shutil.which", lambda _: "/usr/local/bin/tailscale")
    monkeypatch.setattr("subprocess.run", lambda *args, **kwargs: DummyCompletedProcess())
    assert detect_tailscale_dns_name() == "my-pc.tail12345.ts.net"

    # 異常系: tailscale コマンドが存在しない場合
    monkeypatch.setattr("shutil.which", lambda _: None)
    monkeypatch.setattr("pathlib.Path.is_file", lambda _: False)
    assert detect_tailscale_dns_name() is None


def test_api_verify_repository(tmp_path) -> None:
    from rep_patch.config import RepositoryConfig

    repo = tmp_path / "my_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    (repo / "main.py").write_text("print('ok')", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True)

    store = SettingsStore(tmp_path / "settings.local.json")
    settings = store.load()
    settings.repositories["my_repo"] = RepositoryConfig(repo_id="my_repo", display_name="My Repo", path=str(repo))
    store.save(settings)

    client = make_client(store)
    token = client.get("/api/session").json()["token"]

    # 単一リポジトリ検証
    res = client.post("/api/repositories/my_repo/verify", headers={"X-Rep-Patch-Token": token})
    assert res.status_code == 200
    data = res.json()
    assert data["valid"] is True
    assert data["repo_id"] == "my_repo"

    # 全リポジトリ一括検証
    res_all = client.post("/api/home/verify-all", headers={"X-Rep-Patch-Token": token})
    assert res_all.status_code == 200
    data_all = res_all.json()
    assert data_all["all_valid"] is True
    assert "my_repo" in data_all["results"]


def test_api_publish_blocked_by_verification_error(tmp_path) -> None:
    from rep_patch.config import RepositoryConfig

    remote_bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(remote_bare)], check=True, capture_output=True)

    patch_repo = tmp_path / "patch_repo"
    patch_repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=patch_repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=patch_repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=patch_repo, check=True)
    subprocess.run(["git", "remote", "add", "origin", str(remote_bare)], cwd=patch_repo, check=True)
    (patch_repo / "README.md").write_text("patch repo", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=patch_repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=patch_repo, check=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=patch_repo, check=True)

    app_repo = tmp_path / "app_repo"
    app_repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=app_repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=app_repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=app_repo, check=True)
    (app_repo / ".gitignore").write_text("data/\n", encoding="utf-8")
    (app_repo / "main.py").write_text("print('v1')", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=app_repo, check=True)
    subprocess.run(["git", "commit", "-m", "v1"], cwd=app_repo, check=True)
    b_commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=app_repo, check=True, capture_output=True, text=True).stdout.strip()

    (app_repo / "main.py").write_text("print('v2')", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=app_repo, check=True)
    subprocess.run(["git", "commit", "-m", "v2"], cwd=app_repo, check=True)

    # 未追跡の設定ファイルを作成（検証エラーを起こす）
    data_dir = app_repo / "data"
    data_dir.mkdir()
    (data_dir / "config.json").write_text('{"key": "val"}', encoding="utf-8")

    store = SettingsStore(tmp_path / "settings.local.json")
    settings = store.load()
    settings.mode = "home"
    settings.patch_repo = str(patch_repo)
    settings.patch_password = "password"
    settings.repositories["app_repo"] = RepositoryConfig(
        repo_id="app_repo",
        display_name="App Repo",
        path=str(app_repo),
        baseline_commit=b_commit,
    )
    store.save(settings)

    client = make_client(store)
    token = client.get("/api/session").json()["token"]

    # 検証なし指定でない場合、検証エラーで公開が失敗すること
    res_fail = client.post("/api/home/publish", json={"skip_verification": False}, headers={"X-Rep-Patch-Token": token})
    assert res_fail.status_code == 400
    assert "会社環境検証" in res_fail.json()["detail"] or "検証" in res_fail.json()["detail"]

    # skip_verification=True の場合は公開が進むこと（エラーで中断されない）
    res_skip = client.post("/api/home/publish", json={"skip_verification": True}, headers={"X-Rep-Patch-Token": token})
    assert res_skip.status_code == 200
    assert res_skip.json()["published"] is True


def test_api_verify_with_clean_verify_ignore_patterns(tmp_path) -> None:
    """clean_verify_ignore_patterns を設定した場合、APIの検証エンドポイントで正しく合格すること"""
    from rep_patch.config import RepositoryConfig

    app_repo = tmp_path / "app_repo"
    app_repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=app_repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=app_repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=app_repo, check=True)
    (app_repo / ".gitignore").write_text("backend/data/\n", encoding="utf-8")
    (app_repo / "main.py").write_text("print('v1')", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=app_repo, check=True)
    subprocess.run(["git", "commit", "-m", "v1"], cwd=app_repo, check=True)

    data_dir = app_repo / "backend" / "data"
    data_dir.mkdir(parents=True)
    (data_dir / "config.json").write_text('{"key": "val"}', encoding="utf-8")

    store = SettingsStore(tmp_path / "settings.local.json")
    settings = store.load()
    settings.mode = "home"
    settings.repositories["app_repo"] = RepositoryConfig(
        repo_id="app_repo",
        display_name="App Repo",
        path=str(app_repo),
        clean_verify_ignore_patterns=["backend/data/*"],
    )
    store.save(settings)

    client = make_client(store)
    token = client.get("/api/session").json()["token"]

    res = client.post("/api/repositories/app_repo/verify", headers={"X-Rep-Patch-Token": token})
    assert res.status_code == 200
    data = res.json()
    assert data["valid"] is True
    assert len(data["errors"]) == 0


def test_api_rejects_foreign_host_header(tmp_path) -> None:
    """悪意あるWebページが自分のドメインをこのPCへ向け直しても、APIもトークンも渡さない"""
    store = SettingsStore(tmp_path / "settings.local.json")
    client = make_client(store)

    for host in ("127.0.0.1:17345", "localhost:17345", "[::1]:17345"):
        assert client.get("/api/session", headers={"Host": host}).status_code == 200

    blocked = client.get("/api/session", headers={"Host": "attacker.example.com:17345"})
    assert blocked.status_code == 403
    assert "token" not in blocked.json()
    assert client.get("/", headers={"Host": "attacker.example.com"}).status_code == 403

    # 待受ホストとして設定した名前、VPN許可時のTailscale名は通す
    store.update({"listen_host": "pc123.corp.example.com"})
    assert client.get("/api/health", headers={"Host": "pc123.corp.example.com:17345"}).status_code == 200
    assert client.get("/api/health", headers={"Host": "my-pc.tail1234.ts.net:17345"}).status_code == 200
    assert client.get("/api/health", headers={"Host": "attacker.example.com"}).status_code == 403


def test_api_company_apply_flow(tmp_path) -> None:
    patch_repo = make_patch_repo(tmp_path)
    source = init_repo(tmp_path / "source" / "sample-app")
    (source / "app.txt").write_text("v1\n", encoding="utf-8")
    baseline = commit_all(source, "v1")
    (source / "app.txt").write_text("v2\n", encoding="utf-8")
    commit_all(source, "v2")
    downloads = tmp_path / "downloads"

    home_store = SettingsStore(tmp_path / "home.json")
    home_store.save(
        Settings(
            mode="home",
            patch_repo=str(patch_repo),
            patch_password="shared-password",
            download_dir=str(downloads),
            repositories={
                "sample-app": RepositoryConfig(
                    repo_id="sample-app", display_name="sample-app", path=str(source), baseline_commit=baseline
                )
            },
        )
    )
    home_client = make_client(home_store)
    published = home_client.post("/api/home/publish", json={}, headers=auth_headers(home_client))
    assert published.status_code == 200
    assert published.json()["published"] is True
    assert published.json()["bundle_error"] == ""

    company = init_repo(tmp_path / "company-apps" / "sample-app")
    (company / "app.txt").write_text("v1\n", encoding="utf-8")
    commit_all(company, "company base")
    company_store = SettingsStore(tmp_path / "company.json")
    company_store.save(
        Settings(
            mode="company",
            company_apps_root=str(tmp_path / "company-apps"),
            patch_password="shared-password",
            download_dir=str(downloads),
        )
    )
    client = make_client(company_store)
    headers = auth_headers(client)

    packages = client.get("/api/company/downloads").json()["packages"]
    assert [item["name"] for item in packages] == [published.json()["bundle_name"]]
    zip_path = packages[0]["path"]

    inspected = client.post("/api/company/inspect", json={"zip_path": zip_path}, headers=headers)
    assert inspected.status_code == 200
    assert inspected.json()["repositories"][0]["company_path"] == str(company)

    # 旧バージョンの画面が送っていた correction 指定は受け取るが、動作は通常の適用と同じ
    applied = client.post(
        "/api/company/apply-all", json={"zip_path": zip_path, "correction": True}, headers=headers
    )
    assert applied.status_code == 200
    assert applied.json()["failed"] == 0
    assert (company / "app.txt").read_text(encoding="utf-8") == "v2\n"

    retried = client.post(
        "/api/company/retry", json={"zip_path": zip_path, "repo_id": "sample-app"}, headers=headers
    )
    assert retried.json()["results"][0]["status"] == "unchanged"

    # パスワードが違えば検証の時点で拒否される
    company_store.update({"patch_password": "wrong-password"})
    rejected = client.post("/api/company/inspect", json={"zip_path": zip_path}, headers=headers)
    assert rejected.status_code == 400
    assert "パスワードが異なる" in rejected.json()["detail"]


def test_api_diagnostics(tmp_path) -> None:
    store = SettingsStore(tmp_path / "settings.local.json")
    store.save(Settings(mode="company", download_dir=str(tmp_path / "downloads")))
    result = make_client(store).get("/api/diagnostics").json()

    assert result["passed"] is True, result["checks"]
    assert [item["name"] for item in result["checks"]] == [
        "Python",
        "64-bit環境",
        "Git",
        "Downloads書き込み",
        "ローカルポート",
        "Git同期互換性",
    ]

    # 待受ホストがホスト名（MagicDNS等）でも、ポート診断は失敗扱いにならない
    store.update({"listen_host": "my-pc.tail1234.ts.net"})
    client = make_client(store)
    checks = {item["name"]: item for item in client.get("/api/diagnostics").json()["checks"]}
    assert checks["ローカルポート"]["status"] == "ok"

    # 書き込めないダウンロードフォルダは失敗として報告される
    (tmp_path / "blocked").write_text("file, not a directory", encoding="utf-8")
    store.update({"download_dir": str(tmp_path / "blocked" / "sub")})
    result = client.get("/api/diagnostics").json()
    assert result["passed"] is False
    assert {item["name"] for item in result["checks"] if item["status"] == "failed"} == {"Downloads書き込み"}


@pytest.mark.parametrize("mode", ["company"])
def test_api_publish_requires_home_mode(tmp_path, mode: str) -> None:
    store = SettingsStore(tmp_path / "settings.local.json")
    store.save(Settings(mode=mode, patch_password="pw"))
    client = make_client(store)
    response = client.post("/api/home/publish", json={}, headers=auth_headers(client))
    assert response.status_code == 400
    assert "自宅モード" in response.json()["detail"]
