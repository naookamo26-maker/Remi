# Remi(レミ)

Redmineのチケットを、チャットアプリのように監視・コメントできるWindows向けデスクトップアプリです。
画面はHTML/CSSで作り、Windows標準の WebView2 で表示します。

- 設計書: [docs/design.md](docs/design.md)
- 変更履歴: [CHANGELOG.md](CHANGELOG.md)

## 主な機能

- 複数の Redmine サーバーを登録し、担当・ウォッチ中のチケット(プロジェクトごとに、作成したチケットも)を監視する
- チケットの履歴を会話のように表示する(Markdown / Textile、画像の表示)。コメントの投稿・編集・削除、下書き、プライベートノート
- ステータス・担当者・優先度などの変更、ウォッチ、添付ファイル(画像の貼り付け)
- チケット一覧の検索・絞り込み・並べ替えと、その条件のプリセット
- プロジェクトのロードマップ(バージョン)とニュースの監視(プロジェクトごとに選ぶ。既定はオフ)
- 既読・未読の管理、Windows の通知、トレイ常駐、自動起動
- 未対応の機能は、Redmine のページを開いて操作する
- ダークモード、日本語・英語

## 開発環境

- Python 3.14
- pip(venv)
- Windows 10/11(WebView2 ランタイム)。画面の開発だけなら、どのOSでも `--browser` で動かせます

```powershell
py -3.14 -m venv .venv
.venv\Scripts\activate
pip install -r requirements-dev.txt
python -m remi               # 起動(WebView2のウィンドウ)
python -m remi --browser     # 開発モード: 既定のブラウザで画面を開く
python -m playwright install chromium   # 画面(E2E)のテスト用のブラウザ(初回のみ)
python -m pytest             # テスト(すべて)
python -m pytest --ignore=tests/test_e2e.py   # Python のテストだけ
python -m pytest tests/test_e2e.py            # 画面(E2E)のテストだけ
```

E2E テストは `playwright` と Chromium がないと、すべてスキップされます。スキップされていないことを確かめてください。

### 起動のオプション

| オプション | 内容 |
| --- | --- |
| `--browser` | 開発モード。既定のブラウザで画面を開く |
| `--background` | トレイに隠したまま起動する(自動起動で使う) |
| `--quit` | 起動中の Remi を終了させて終わる(起動していなければ何もしない) |
| `--version` | バージョンを表示する |

### デモ(偽の Redmine)

サンプルデータ入りの偽の Redmine につないだ画面を起動します。見た目の確認やスクリーンショットに使います。
データは一時フォルダに作り、終了すると消えます。

```powershell
python tools/demo.py                     # URLを表示して待つ(ブラウザで開く)
python tools/demo.py --unread --versions --news   # 未読・ロードマップ・ニュースのデータも入れる
```

ほかに `--port`・`--lang`(`ja` / `en`)・`--theme`・`--admin` があります。

## 配布物の作成

Windowsで次を実行すると、`dist/Remi/`(実行ファイル一式)と `dist/Remi-<バージョン>-win64.zip` ができます。

```powershell
python tools/build.py
```

- `Remi.exe` と同じ場所に、Remi のライセンス(`LICENSE.txt`)と、同梱するライブラリのライセンス一覧(`THIRD_PARTY_LICENSES.txt`)を置きます。
  一覧は `pyproject.toml` の依存からビルドのときに作ります(入っていないライブラリがあれば、ビルドの前に止まります)
- 定期的なタスクの設定(`src/remi/scheduled_tasks.json`)があれば、exe の中に埋め込みます(下の「定期的なタスク」)

## 配置先を SVN・Git で管理して更新する

ビルド済みのファイル(`dist/Remi/` の中身)を SVN や Git で管理している配置先では、`Remi-update.bat` で
「Remiの終了 → ファイルの更新(`svn update` / `git pull`)→ Remiの再起動」をまとめて行えます。
バッチは、ビルドすると `Remi.exe` と同じ場所(`dist/Remi/` と zip の中)にできます。配置先の `Remi.exe` の隣に置いて使います。

```
Remi-update.bat            # 更新する(エラーのときは、キーを押すまで待つ)
Remi-update.bat /nopause   # 待たない(タスクスケジューラーなどから動かすとき)
```

- SVN か Git かは自動で見分けます。両方のときなどは、バッチの先頭の `VCS`(`git` / `svn` / `none`)で指定します
- 再起動のときにトレイに隠したまま起動するには、先頭の `START_ARGS` を `--background` にします
- 設定(`VCS`・`START_ARGS`・`WAIT_SECONDS`・`QUIT_ARGS`)は、環境変数で渡すこともできます(渡した値が優先されます)
- 終了は `Remi.exe --quit` で行います(×ではトレイに格納されるため)。Remiが起動していなければ、何もせず終わります
- 更新に失敗しても、いまのファイルでRemiを起動し直します(エラーの内容は画面に出ます)

配布物の Remi は、`Remi.exe` のフォルダが SVN・Git で管理されていると、起動したときと6時間ごと、「今すぐ同期」のときに
取り込んでいない更新があるかを確かめます(ファイルは書き換えません)。あれば画面の上部に帯を出し、
「更新して再起動」で `Remi-update.bat` を動かします。

## 定期的なタスク

Remi が動いている間だけ、決まった間隔でコマンドを実行できます。設定するのは開発者だけです(画面からは変えられません)。

- `src/remi/scheduled_tasks.sample.json` を、同じフォルダに `scheduled_tasks.json` という名前でコピーして書き換えます
  (書き方は見本の中に説明があります)。`scheduled_tasks.json` がなければ、何も実行しません。このファイルは Git の管理から外してあります
- 開発中(`python -m remi`)はファイルを読み、配布物ではビルドが exe の中に埋め込みます(配布フォルダには置きません)
- 実行されないときは、起動したときのログに、設定の有無と、タスクごとの前回の実行時刻・次の予定が出ます

## 構成

| 場所 | 内容 |
| --- | --- |
| `src/remi/api/` | Redmine REST APIクライアント、接続テスト |
| `src/remi/store/` | SQLiteへの保存(キャッシュ、既読、下書き、設定、ロードマップ、ニュース) |
| `src/remi/sync/` | 差分同期エンジンと、サーバーごとの同期スレッド |
| `src/remi/render/` | 本文(Markdown / Textile)のレンダリング、変更履歴の文章化 |
| `src/remi/server/` | 画面向けのローカルAPIサーバー(RPC、SSE) |
| `src/remi/web/` | 画面(HTML / CSS / JavaScript)。バックエンドとの間のデータの形は `js/types.js` |
| `src/remi/i18n/` | 翻訳カタログ(`en.json` / `ja.json`) |
| `src/remi/system/` | Windows固有の処理、トレイ、通知、多重起動の防止、更新の確認、定期的なタスク |
| `src/remi/link_schemes.json` | 本文の中で自動でリンクにするURIスキーム(http / https / mailto 以外) |
| `src/remi/scheduled_tasks.sample.json` | 定期的なタスクの設定の見本 |
| `packaging/` | 配布用のファイル(PyInstallerのフック、更新用のバッチ `Remi-update.bat`) |
| `tools/` | デモ(`demo.py`)、配布物の作成(`build.py`) |
| `tests/` | テスト。偽の Redmine(`fake_redmine.py`)、画面のテスト(`test_e2e.py`) |
| `docs/design.md` | 設計書 |

## 翻訳

翻訳はキー方式のJSONカタログ(`src/remi/i18n/en.json`、`ja.json`)で管理します。
画面とPythonで同じカタログを使います。キーを追加したら、両方のファイルに追加してください
(キーのそろい具合と差し込み値の一致はテストで確認します)。

## バージョン

[セマンティックバージョニング](https://semver.org/lang/ja/)に従います。バージョンは
`src/remi/__init__.py` の `__version__` だけで定義します。ひとまずの完成までは `0.y.z` です。
機能の追加・変更ではマイナー、不具合の修正だけならパッチを上げ、[CHANGELOG.md](CHANGELOG.md) に同じバージョンの見出しで変更点を書きます。
