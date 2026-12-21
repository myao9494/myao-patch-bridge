# Myao Patch Bridge 仕様書

実装（`src/rep_patch/`、`frontend/src/`）を正として、機能と振る舞いをまとめた仕様書です。
機能を追加・変更したときは、この文書と関連する `docs/` を同じ変更の中で更新します。

## 1. 概要

インターネット未接続の会社PCへ、自宅で開発したGitリポジトリ（複数アプリ）およびObsidian設定の差分を、署名・検証付きパッチ（ZIP）として安全に転送・適用するためのオフラインファーストWeb/PWAアプリケーション。

自宅と会社のリポジトリはコミット履歴を共有しない（会社側は独自に `git init` されている）ため、履歴ではなく**ファイルの実体**を運びます。

---

## 2. アーキテクチャ・システム構成

- **バックエンド**: Python 3.14（`.python-version` = 3.14.9。会社・自宅とも同じ） / FastAPI / Uvicorn（既定 `127.0.0.1:17345`）
- **フロントエンド**: React 19 / TypeScript / Vite / Vanilla CSS（自宅でビルドした `frontend/dist` を静的ホスト、PWA対応）
- **アクセス制御**（全リクエスト共通）:
  - 接続元IP: ローカルループバックのみ。待受ホストを `127.0.0.1` / `localhost` / `::1` 以外にした場合に限り、`access.local.json` の `allowedClients`（既定は Tailscale `100.64.0.0/10`・`fd7a:115c:a1e0::/48`。ほかのアプリと同じ書き方）も許可。それ以外は 403
  - Hostヘッダー: このアプリを指す名前だけを許可（IPアドレス、`localhost`、ドットを含まないマシン名、待受ホストに設定した名前、このPC自身のホスト名、VPN許可時の `*.ts.net`、`access.local.json` の `extraHosts`）。それ以外は 403（DNSリバインディング対策）
  - 状態を変更するAPI: 起動ごとに発行するセッショントークン（`X-Rep-Patch-Token`）が必要
- **排他制御**: 設定やリポジトリを書き換えるAPIは1つずつ順番に実行する（同時に届いても直列化）
- **パッケージの正当性**:
  - HMAC-SHA-256 によるマニフェスト・インデックス署名検証（鍵はパスワードからPBKDF2で導出）
  - 分割パッチ・同梱ファイルの SHA-256 検証
  - ZIP を一括展開しない。パストラバーサル、絶対パス、`.git` 配下を指すパス、重複パスを拒否
- **文字コード**: 設定ファイル・マニフェスト・インデックスは UTF-8 BOM（`﻿`）付きでも読み込める

---

## 3. 動作モード

### 自宅モード (`home`)

- **リポジトリ管理**:
  - **自動検出**: アプリルート（`apps_root`）直下のGitリポジトリと Obsidian 設定（`obsidian_repo`）を登録（`POST /api/repositories/discover`）。Patch App 自身は除外。既存カードの設定は保持
  - **手動追加**: 任意のパスを指定してカードを追加（`POST /api/repositories`）。同じIDのカードが既にある場合は拒否（既存の公開済みコミット・連番を上書きしない）
  - **カード削除**: 管理対象から外す（`DELETE /api/repositories/{repo_id}`）※実リポジトリは保持
  - **設定の保存**: 有効/無効、固定ブランチ、初期導入地点（保存時に完全なコミットIDへ解決）、検証の除外パターン（`PUT /api/repositories/{repo_id}`）
  - **対象選択**: トグルスイッチまたは「すべて選択/すべて解除」でパッチ公開対象を選択
  - **パッチ履歴リセット**: パッチ専用リポジトリ（リモート含む）から該当リポジトリの全パッチとインデックス項目を削除・pushし、公開済みコミットをクリアして次回連番を `#000001` に戻す（`POST /api/repositories/{repo_id}/reset`、初期導入地点を現在のHEADへ更新するオプション付き）。パッチ専用リポジトリに未コミットの変更がある場合は実行しない
- **会社環境シミュレーション検証（事前クリーン検証）**（詳細: [clean-verification.md](clean-verification.md)）:
  - 固定ブランチのGit追跡ファイル（会社へ届くファイル）を基準に、ローカルにだけ存在する設定ファイル（`.json`, `.txt`, `.yaml` 等）を欠落エラーとして検知（`POST /api/repositories/{repo_id}/verify`、一括: `POST /api/home/verify-all`）
  - **テンプレート自動除外**: `.example` / `.sample` / `.template` / `.default` がGit追跡されている場合、対応する実ファイルは環境別設定として除外
  - **カスタム除外パターン**（`clean_verify_ignore_patterns`）: リポジトリごとにGlobパターンで除外
  - **差分の公開可否チェック**: 直前の公開地点が固定ブランチの祖先であること、差分に会社側が受け付けないパスやサブモジュール、会社PC（Windows）で作れない名前（予約名、使えない文字、大文字小文字だけが違う同名ファイル）が無いこと、パスが長すぎて会社PCで扱えなくならないこと（会社側のリポジトリまでを50文字と仮定し、退避先を含めて259文字以内）
  - **注意（warnings）**: 公開は止めずに知らせる。追跡されているのに `.gitignore` の対象でもあるファイル（会社側の同名ファイルを上書きする）、Git LFS のファイル（公開時に実体を取り出して同梱する。取得できなければ公開を中止）
- **パッチ公開**（`POST /api/home/publish`）:
  0. **リモート最新確認**: 有効な全リポジトリについて、リモート（ブランチの追跡先、無ければ `origin`）の同名ブランチの先頭を `git ls-remote` で調べ、手元に取り込んでいないコミットが無いか確認する（fetchなどで手元を書き換えない）。公開するとそのコミットがパッチから漏れ、連番だけが進むため。
     - 手元に無いコミット（fetch忘れ）、fetch済みだがブランチへ取り込まれていないコミット（pull忘れ）、手元との分岐がある場合は、何も作らずに中断する（`skip_remote_check: true` で省略可。画面では確認ダイアログで「このまま公開」を選べる）
     - 手元の方が進んでいる（未push）場合、リモートが未設定または同名ブランチが無い場合は何も言わない
     - リモートへ接続できず確認できなかった場合は中断せず、結果の `warnings` に載せる（接続のタイムアウトは20秒）
  1. パッチ専用リポジトリがクリーンであることを確認し、前回push失敗分があれば先にpush
  2. 有効な全リポジトリの差分範囲を確定（設定不備はここで検出し、何も書き出さない）
  3. 事前クリーン検証（`skip_verification: true` で省略可。画面ではエラー表示後に「検証をスキップして公開」を選べる）
  4. リポジトリごとにパッケージを生成: 差分のバイナリパッチ（既定20MiBで分割）、**新規追加・変更ファイルの実体**（`added_files/`、サイズとSHA-256を記録。`.bat` / `.cmd` と `eol=crlf` のファイルはCRLFにして同梱）、削除ファイル一覧（`deleted_files`）、署名付きマニフェスト
  5. **リポジトリ軽量化**: 過去のパッチディレクトリを削除し、今回分だけの署名付き `package-index.json` を書き出してコミット。パッケージ内のファイルは、同梱したアプリの `.gitignore` の対象であっても強制的にコミットへ含める
  6. **公開前リハーサル**: コミットした内容からGitHubの「Download ZIP」と同じZIPを作り、会社側と同じ検証・適用を一時フォルダで実行して、適用後の内容が公開先コミットと一致することを確認する。問題があればコミットを取り消して中断する（pushしない。省略不可）
  7. push。成功後に、自宅側設定の公開済みコミット（`published_commit`）と連番（`last_sequence`）を保存
  8. 今回分だけを収めた配布用ZIP（`myao_app_patch_YYYYMMDD_HHMMSS_ffffff.zip`）をダウンロードフォルダへ生成し、会社側と同じ検証を通ることを確認
  9. GitHubトークン設定時は GitHub Releases へリリースを作成し、ZIPをアセットとしてアップロード
  - 手順6までに失敗した場合、作りかけのパッケージとコミットを破棄してパッチ専用リポジトリを公開前のコミットへ戻す（次回の公開を妨げない）
  - 手順8・9の失敗は公開全体の失敗にしない（結果の `bundle_error` / `release_error` に理由を返す）
  - 結果の `warnings` に、上記の「注意」を `[表示名] 内容` の形で返す（画面は公開完了の通知に表示する）
  - **大文字小文字だけの名前変更**（`claude.md` → `CLAUDE.md`）では、古い名前を `deleted_files` に載せない（会社PCでは新旧が同じファイルを指すため）
  - **パッチ専用リポジトリのバイナリ保護**: `.gitattributes` に `packages/** binary` と `*.patch.part-* binary` を自動設定し、改行コード正規化による破損を防ぐ
  - **連番の継続**: 自宅側設定の `last_sequence` と、パッチ専用リポジトリに残る最新連番の大きい方から続ける
  - 公開に成功すると、取り戻し用に直近の公開の記録（`last_publish`: 公開前後のパッチ専用リポジトリのコミット、各リポジトリの公開前の `published_commit` / `last_sequence`、今回分ZIPのパス、作ったReleaseのIDとタグ）を自宅側設定へ保存する。設定画面（`PUT /api/settings`）からは変更できない
- **パッチを取り戻す**（`GET /api/home/last-publish`、`POST /api/home/retract`）: 入れ忘れがあったときに、**直近1回の公開だけ**を取り消して公開前の状態へ戻す。画面の「パッチを取り戻す」ボタンは記録がある時だけ表示し、消すもの（パッチと連番、今回分ZIP、GitHub Releaseとタグ）を確認ダイアログに列挙する
  1. 記録が無い場合（この機能を入れる前の公開、取り戻し済み、パッチ履歴リセット後）は何もしない
  2. パッチ専用リポジトリがクリーンで、先頭が記録した公開直後のコミットのままであることを確認する（別の公開・リセット・手作業のコミットがあれば拒否）。公開時のpushが失敗していた分は先にpushする
  3. 履歴は書き換えず、公開前のコミットと同じ内容に戻す**新しいコミット**を作り、通常のpushで送る（force pushはしない）。前回までのパッケージと `package-index.json` も公開前の内容に戻る
  4. 各リポジトリの `published_commit` と `last_sequence` を公開前の値に戻し、記録を消す。次の公開は**同じ連番**で、入れ忘れた分も含めて作り直される
  5. 今回分ZIP（`myao_app_patch_*.zip` の名前のものだけ）を削除し、GitHub Releaseとそのタグを削除する（既に無ければ成功扱い）
  - 手順3のコミット前に失敗した場合はパッチ専用リポジトリを元に戻す。pushの失敗、ZIP・Releaseの削除の失敗は取り戻し自体の失敗にせず、結果の `push_error` / `bundle_error` / `release_error` に返す（pushは次回の公開時に再試行）
  - **会社側が取り込む前だけ使う**: 会社側は確定済み連番以下のパッチを読み飛ばすため、取り込み済みの番号を作り直しても適用されない。取り込み済みなら取り戻さず、入れ忘れた分を次のパッチとして公開する
- **エディタ連携**: 各カードからローカルの Antigravity を開く（`POST /api/open-antigravity`）

### 会社モード (`company`)

- **Node.js / npm 不要**: 同梱の `frontend/dist` を使用
- **Python 実行**: 常に `.venv` の Python で起動する（`start_patch_app.bat`）。会社PCには uv が無いので、`.venv` は `install_company.bat` が pip だけで作る
- **リポジトリの対応付け**: `company_repo_paths` の明示指定 → Obsidian設定（`company_obsidian_repo`） → 会社側アプリルート（`company_apps_root`）直下の同名フォルダ、の順に解決
  - `company_repo_paths` は設定画面の「場所を個別に指定するアプリ」で編集する（リポジトリID → フォルダ。`~` を使える）。指定したフォルダに `.git` が無ければ、親フォルダがリポジトリでも未管理として扱う
- **Gitの管理の開始**（`POST /api/company/repositories/{repo_id}/start`）: 個別に指定したフォルダに `.git` が無いとき、今の中身を最初のコミットにして、連番 000001 から適用できる状態にする（最初の一度だけ。ファイルは変えない）
  - `.gitignore` が無い、会社の設定や認証情報が入りうるファイル（`SECRET_FILE_PATTERNS`）が除外されていない、直下がリンクの集まりである、既に管理されている、のどれかなら断る。途中で止まったときは、作りかけの `.git` を消す
- **カード削除（除外）**: 管理対象から外す（`DELETE /api/company/repositories/{repo_id}`）※実リポジトリは保持。設定ドロワーから除外を解除できる。除外中のリポジトリは一括適用・一括コミットの対象外（個別適用は可能）
- **パッチ受信・検証**（`GET /api/company/downloads`、`POST /api/company/inspect`）:
  - ダウンロードフォルダ内の `myao_app_patch*.zip` を一覧表示。GitHubの「Code → Download ZIP」（`myao_app_patch-main.zip`）と、今回分ZIP（Releases / 手渡し）のどちらも同じ形式として扱う
  - 署名・SHA-256・同梱ファイル・会社側リポジトリとの対応を検証
  - **改行コード変換耐性**: 同梱ファイルの改行コードがLF↔CRLFに変換されていても、マニフェスト記載のハッシュに一致する元のバイト列へ復元して扱う
- **パッチ適用**（一括: `POST /api/company/apply-all`、個別: `POST /api/company/retry`）。リポジトリごとに独立して次を実行:
  1. **自動事前コミット**: 未コミットの変更があれば `[myao-patch] アプリ名 update` としてコミット
  2. 連番の連続性を確認（欠けていれば適用しない）し、対象パスをバックアップ
  3. **ファイル直接削除・上書き配置**: `git apply` は使わず、削除対象を消去（空になったフォルダも片付ける）してから、同梱ファイル実体を上書き配置（会社側独自ファイルや改行コード差分と共存）。削除を先に行うので、大文字小文字だけの名前変更や、ファイルとフォルダの置き換えも適用できる
  4. **即時コミット確定**: `[myao-patch] アプリ名 patch-連番` としてコミット。内容が既に一致していて差分が無い場合は、コミットを作らず適用済みとして連番だけ進める
  5. 失敗した場合は、適用前のコミットとバックアップから復元（他のリポジトリは続行）
  - **Gitユーザー情報自動補完**: `user.name` / `user.email` が未設定でもコミットできる
- **手動変更のコミット**（`POST /api/company/commit-pending`）: 未コミットの変更を一括または個別にコミット
- **適用開始番号指定**（`POST /api/company/repositories/{repo_id}/sequence`、一括: `.../sequence-all`）: 次回適用したい連番を指定すると、直前まで確定済みとして `state.json` を作成
- **エディタ連携**: 各カードからローカルの VS Code を開く（`POST /api/open-vscode`、Windows `code.cmd` / macOS `code` 両対応）
- **環境診断**（`GET /api/diagnostics`）: Python、64bit、Git、ダウンロードフォルダ書き込み、待受アドレス、Gitでのファイル配置・削除・コミットを一時リポジトリで確認

### サーバーの管理（Myao Control、両モード共通）

画面のタイトルは「Myao Control」（リポジトリ名・`repo_id`・パッケージ形式は変えない）。画面の一番上に、自作アプリのサーバーの一覧を出す（`src/rep_patch/servers.py`、`frontend/src/components/ServersPanel.tsx`）。

- **登録するサーバー**: `servers.py` の `DEFAULT_SERVERS`（下表）。`data/settings.local.json` の `servers` にサーバーIDごとの値を書くと、その項目だけを上書きできる（`{"redmine_test": {"enabled": false}}` で外す、`path` でフォルダを直接指定、新しいIDで追加）。`servers` は `PUT /api/settings` からは変えられない（起動するスクリプトを画面やAPIから変えさせない）。スクリプトはアプリのフォルダ直下のファイル名（`.sh` / `.command` / `.bat` / `.cmd`）だけ

  | ID | ポート | macOS | Windows |
  | :--- | :--- | :--- | :--- |
  | `gantt_react_myao` | 8000 | `start_app.sh` | `start_app.bat` |
  | `local-fulltext-search` | 8079 | `start_dev.sh` | `start_windows.bat` |
  | `excalidraw_myao9494` | 3001 | `start_servers.sh` | `start_servers.bat` |
  | `file_manager` | 8001 | `start.sh` | `start_windows_prod.bat` |
  | `visual-diff-tool` | 8078 | `start_mac.sh` | `start_windows.bat` |
  | `spoon_feeder2` | 8077 | `start.sh` | `start.bat` |
  | `mail_adress_creater` | 8765 | `start_mac.command` | `start_windows.bat` |
  | `redmine_test` | 3000 | `start_redmine.sh`（停止は `stop_redmine.sh`） | なし |

- **フォルダ**: `path` が無ければ、自宅モードは `apps_root`、会社モードは `company_apps_root` の下の `folder`
- **起動**: Windows は `cmd.exe /d /c`（窓を出さない）、macOS はスクリプト先頭の `#!` の処理系（`#!/bin/zsh` なら zsh、`#!/usr/bin/env bash` なら env bash。`#!` が無い、または処理系が見つからなければ `bash`。停止スクリプトも同じ）。新しいプロセスグループで切り離し、標準入力は空にする。Myao Control を止めても、起動したサーバーは止まらない。出力は `data/server_logs/<ID>.log`（起動のたびに作り直す）。子プロセスの環境変数からは Myao Control 自身の仮想環境を外す。`PORT`（と、ブリッジ自身のポートの変数 `BRIDGE_PORT`）も外す。子のアプリの多くは `PORT` があればそのポートで待ち受けるため、渡すと 17345 で起動しようとして失敗する。`PYTHONIOENCODING=utf-8` を渡し（指定が無いとき）、ログの画面は行ごとに UTF-8 / シフトJIS を判定する（ログへ向けた Windows の Python は cp932 で書くため、cp932 に無い文字の出力で落ちないように）
- **状態**: ポートの応答で決める（Myao Control を再起動しても見失わない）。`running`（応答する）、`starting`（起動スクリプトが動いている、または正常に終わって180秒以内）、`error`（スクリプトが失敗した、または180秒を過ぎても応答しない）、`stopped`、`unavailable`（フォルダ・スクリプトが無い、この PC 用のスクリプトが無い）
- **停止**: 停止スクリプトがあれば実行し、自分が起動したプロセス（グループごと）と、そのポートで待ち受けているプロセス（macOS は `lsof`、Windows は `netstat -ano` と `taskkill /T /F`）を止める。Myao Control 自身は止めない
- **この PC で使わないサーバー**（この PC 用のスクリプトの指定が無い、アプリのフォルダが無い）: 同じポートを別のソフトが使っていても `unavailable` のままにし、「全部を止める」でも止めない
- 落ちても自動では起こし直さない（`error` と表示するだけ）
- **パッチの適用（会社モード）**: 新しいパッチがあるアプリは、そのフォルダから動いているサーバー（`running`・`starting`）を適用の前に止め、適用の後に起動し直す。適用に失敗して元に戻したときも起動し直す。止まっていたサーバーは起動しない。結果は処理結果のメッセージ（と `servers`）に出す。止められなかったときは、そのまま適用して知らせる
- 画面は3秒ごとに一覧を更新する。ログは最後の300行を表示し、エラーらしい行に色を付ける

---

## 4. 起動スクリプトとCLI

- **`start_patch_app.bat`**（Windows）:
  - `.venv\Scripts\python.exe` だけを使う（システムの `python` は使わない）。`.venv` が無ければ先に `install_company.bat /nopause` を実行する
  - ポート `17345` の既存プロセスを停止して起動（`taskkill /T` は使わない。前の Myao Control が起動したサーバーを巻き込まないため）
  - 引数（`%*`）をそのまま `rep_patch` へ渡す
  - cmd.exe が日本語コードページで誤解釈しないよう、ファイル全体をASCIIのみで記述する
- **`start_patch_app.command`**（macOS）: `.venv` の Python で起動する。`.venv` が無い・Python 3.14 で動かないときは `uv sync --frozen --extra dev` で作り直す。ポート `17345` の既存プロセスを停止して起動。引数（`"$@"`）をそのまま渡す
- **`install_company.bat`**: Python 3.14 を `py -3.14` → `python` の順に探し（無ければ中止）、`.venv` を作成（3.14 で動かない既存の `.venv` は `--clear` で作り直す）して `requirements.lock`（ハッシュ検証付き）をインストール。システム環境へは入れない。`/nopause` で最後の一時停止を省く。ASCIIのみ
- 2つの `.bat` の約束（ASCIIのみ・CRLF・`.venv` だけを使う）は `tests/test_launch_scripts.py` が確かめる。Windows上での実行はこのMacでは確認できない
- **CLI オプション**（この起動の間だけ有効。設定ファイルには保存しない）:
  - `--host`: 待受ホスト（例: `0.0.0.0` でVPN/LAN全体へ公開）
  - `--port`: 待受ポート番号
  - `--allow-vpn`（`--vpn`）: VPN/プライベートネットワーク許可（`--host 0.0.0.0` と同等）
  - `--no-browser`: ブラウザ自動起動を無効化
- 待受ホストにホスト名（FQDN / MagicDNS）を指定した場合は、全インターフェース（`0.0.0.0`）へバインドする

---

## 5. API仕様一覧

`GET` 以外はセッショントークン（`X-Rep-Patch-Token`）が必要。エラーは HTTP 400 と `{"detail": "理由"}`、アクセス制御による拒否は HTTP 403。

| メソッド | パス | 説明 |
| :--- | :--- | :--- |
| `GET` | `/api/health` | サーバーヘルスチェック・モード取得 |
| `GET` | `/api/session` | セッショントークン発行 |
| `GET` | `/api/settings` | 設定取得（パスワード・トークンは伏せ字。起動引数を反映した実際の待受設定を `effective_listen_host` / `effective_listen_port` として付加） |
| `PUT` | `/api/settings` | 設定更新（`repositories` は対象外。リポジトリ登録は下記の専用APIで変更する） |
| `GET` | `/api/repositories` | 登録リポジトリ一覧・状態取得（自宅側） |
| `POST` | `/api/repositories` | リポジトリ手動追加 |
| `PUT` | `/api/repositories/{repo_id}` | リポジトリ設定更新 |
| `DELETE` | `/api/repositories/{repo_id}` | リポジトリ登録削除（自宅側） |
| `POST` | `/api/repositories/{repo_id}/verify` | 単一リポジトリの会社環境シミュレーション検証 |
| `POST` | `/api/home/verify-all` | 全リポジトリ一括の会社環境シミュレーション検証 |
| `POST` | `/api/repositories/{repo_id}/reset` | 単一リポジトリのパッチ履歴リセット・リモート削除・#000001再開 |
| `POST` | `/api/repositories/discover` | アプリルートからのリポジトリ自動再検出 |
| `POST` | `/api/home/publish` | 自宅側パッチ作成・署名・公開（事前クリーン検証ガード付き、自宅モードのみ） |
| `GET` | `/api/home/last-publish` | 取り戻せる直近の公開の内容（無ければ `null`） |
| `POST` | `/api/home/retract` | 直近1回の公開を取り戻す（パッチ専用リポジトリ・連番を公開前へ戻し、今回分ZIPとGitHub Releaseを削除） |
| `GET` | `/api/company/repositories` | 会社側リポジトリ一覧・状態取得 |
| `DELETE` | `/api/company/repositories/{repo_id}` | 会社側リポジトリカード削除（除外設定） |
| `POST` | `/api/company/repositories/{repo_id}/start` | 個別に場所を指定したフォルダの Git の管理を始める（最初の一度だけ） |
| `GET` | `/api/company/downloads` | 会社側パッチZIP一覧取得 |
| `POST` | `/api/company/inspect` | パッチZIPの署名・内容検証 |
| `POST` | `/api/company/apply-all` | 全リポジトリへのパッチ適用 |
| `POST` | `/api/company/retry` | 単一リポジトリへのパッチ適用（個別適用・再試行） |
| `POST` | `/api/company/commit-pending` | 未コミット変更のGitコミット（一括または個別） |
| `POST` | `/api/company/repositories/{repo_id}/sequence` | 単一リポジトリの次回適用開始番号指定・state.json生成 |
| `POST` | `/api/company/repositories/sequence-all` | 全リポジトリ一括の次回適用開始番号指定・state.json生成 |
| `POST` | `/api/open-vscode` | 指定ディレクトリをローカルVS Codeで開く（会社側） |
| `POST` | `/api/open-antigravity` | 指定ディレクトリをローカルAntigravityで開く（自宅側） |
| `GET` | `/api/diagnostics` | 環境診断実行 |
| `GET` | `/api/servers` | サーバーの一覧と状態 |
| `POST` | `/api/servers/start-all` | 使えるサーバーを全部起動（動いているものはそのまま） |
| `POST` | `/api/servers/stop-all` | 全部のサーバーを停止 |
| `POST` | `/api/servers/{server_id}/start` | 1つを起動 |
| `POST` | `/api/servers/{server_id}/stop` | 1つを停止 |
| `POST` | `/api/servers/{server_id}/restart` | 1つを再起動 |
| `GET` | `/api/servers/{server_id}/log` | ログの最後の行（`lines`、既定300、最大2000） |

`/api/company/apply-all` と `/api/company/retry` は、旧バージョンの画面が送っていた `correction` を受け取るが無視する（現在は常に即時コミットするため、「修正パッチを重ねる」操作は存在しない）。

---

## 6. データ保存場所

- 設定ファイル: `data/settings.local.json`（Git管理外。パスワードとGitHubトークンを平文で含む）
- サーバーのログ: `data/server_logs/<サーバーID>.log`（設定ファイルの隣）
- 会社側適用状態ファイル: `<各リポジトリ>/.git/rep-patch/state.json`（確定済み連番 `confirmed_sequence`）
- 会社側の適用中バックアップ: `<各リポジトリ>/.git/rep-patch/backups/`（適用の成否にかかわらず終了時に削除）
- パッケージ形式: [package-format.md](package-format.md)
