# Microsoft Fabric のアイテム定義を別ワークスペースへ移行

Fabric REST API でアイテム定義を一括エクスポートし、移行先フォルダーに一括インポートします。コピー後にアイテムと配置を照合し、移行元と移行先のアイテム ID を移行記録 JSON ファイルに書き出します。移動する場合は、コピー先の動作を確認してから、同じファイルを使って移行元を削除します。

- `fabric_move.ipynb` は Papermill からコピー、移行元の削除、HTML レポートの生成を実行します。
- `run_fabric_copy_test.sh` は、上書き・追記の指定に応じて移行先フォルダー名を決め、Papermill のコピーを起動します。
- `fabric_move.py` は、Python 標準ライブラリで動作するコピー・削除用 CLI です。

対象はアイテム定義です。OneLake の実データ、資格情報、アクセス権、スケジュールは別途移行・再設定します。

## 準備

Python 3.10 以上と Azure CLI 2.54 以上を用意します。移行元と移行先のワークスペース ID、移行先フォルダーの名前または ID が必要です。

- 対象テナントにログインし、両ワークスペースで Contributor 以上のロールと、対象アイテムの操作に必要な読み取り・書き込み権限を用意します。
- Fabric アイテムを移行する場合は、両ワークスペースの Fabric 容量を `Active` にします。一括インポートで送信する定義パーツの合計上限は 128 MB です。

Papermill を使う場合は、リポジトリ直下で以下を実行します。`logs` がまだない場合は、所有者専用の一時ディレクトリへのシンボリックリンクを作成します。

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install papermill ipykernel
az login

mkdir -p work
if [ ! -e logs ] && [ ! -L logs ]; then
  fabric_logs_dir=$(mktemp -d /tmp/fabric-rest-XXXXXX)
  ln -s "$fabric_logs_dir" logs
fi
cd work
```

## Papermill でコピーする

`work/` で、次の値を対象のワークスペースとフォルダーに置き換えて設定します。

```bash
fabric_source_workspace=aaaaaaaa-0000-1111-2222-bbbbbbbbbbbb
fabric_target_workspace=bbbbbbbb-1111-2222-3333-cccccccccccc
fabric_source_folder=Sales
fabric_target_folder=Archive
```

この例では、`Sales/Monthly` のアイテム定義が `Archive/Monthly` に配置されます。移行元フォルダーを省略すると、ワークスペースのルートからの階層が移行先フォルダーの下に再現されます。コピーごとに移行記録の新しいパスを指定してください。

### 起動スクリプトを使う

```text
sh ../run_fabric_copy_test.sh [--overwrite | --append] TARGET_FOLDER INPUT_NOTEBOOK OUTPUT_NOTEBOOK [PAPERMILL_OPTIONS...]
```

| 指定 | `Archive` を渡した場合の移行先 |
| --- | --- |
| 省略、または `--overwrite` | `Archive` |
| `--append` | `Archive_yyyyMMddHHmmss`。起動時の UTC 時刻を付加 |

モードはフォルダー名の前に指定します。入力と出力のノートブックパスに続くオプションは Papermill に渡されます。`command=copy` と `target_folder` はスクリプトが設定します。

追記モードの例です。既定の上書きで実行する場合は `--append` を省略します。

```bash
fabric_run_dir=$(mktemp -d)
sh ../run_fabric_copy_test.sh --append "$fabric_target_folder" \
  ../fabric_move.ipynb "$fabric_run_dir/fabric_move.copy.executed.ipynb" \
  -r source_workspace "$fabric_source_workspace" \
  -r target_workspace "$fabric_target_workspace" \
  -r source_folder "$fabric_source_folder" \
  -r log_dir ../logs \
  -r receipt "$fabric_run_dir/migration.json"
```

既存アイテムの更新は Fabric が論理 ID の照合に基づいて判断します。別フォルダーでも、同じワークスペースに同名・同種のアイテムがある場合はインポートが拒否されることがあります。

### Papermill を直接使う

```bash
fabric_run_dir=$(mktemp -d)
python3 -m papermill ../fabric_move.ipynb "$fabric_run_dir/fabric_move.copy.executed.ipynb" \
  -r command copy \
  -r source_workspace "$fabric_source_workspace" \
  -r target_workspace "$fabric_target_workspace" \
  -r source_folder "$fabric_source_folder" \
  -r target_folder "$fabric_target_folder" \
  -r log_dir ../logs \
  -r receipt "$fabric_run_dir/migration.json"
```

| コピー時のパラメーター | 指定内容 |
| --- | --- |
| `source_workspace`、`target_workspace` | 移行元と移行先のワークスペース ID |
| `source_folder` | ルート階層のフォルダー名、またはフォルダー ID。省略するとワークスペース全体 |
| `target_folder` | ルート階層のフォルダー名、またはフォルダー ID。名前で指定したフォルダーがなければ作成 |
| `item_ids` | アイテム ID のリスト。絞り込む場合は `-y 'item_ids: ["dddddddd-3333-4444-5555-eeeeeeeeeeee"]'` の形式で指定 |
| `receipt` | 配置の照合後に書き込む移行記録 JSON のパス |
| `operation_timeout` | 非同期処理ごとの待機上限。既定は 1,800 秒。変更例は `-p operation_timeout 3600` |
| `log_dir` | REST ログの保存先。既定はカーネルの作業ディレクトリを基準にした `logs` |

レポートとセマンティックモデルなど、相互参照するアイテムは同じコピーで指定してください。相対パスはカーネルの作業ディレクトリを基準に解決します。

### 移行記録の保存先

上の Papermill 実行例では、`mktemp -d` で作成した一時ディレクトリに `migration.json` を保存します。保存先のパスは、出力ノートブック `fabric_move.copy.executed.ipynb` の最後のコードセルの出力に表示されます。

```text
Verified 1 destination item(s). Receipt: /tmp/tmp.ABC123xyz0/migration.json
```

## 確認後に移行元を削除する

実行結果ノートブックと移行記録 JSON を確認し、移行先での動作と、元のアイテム ID を参照する外部システムなどへの影響を確認します。コピーから削除まで、移行対象の定義とデータの編集は避けてください。

移行元を削除する場合は、`work/` でコピー時の `fabric_run_dir` と移行記録を使って次を実行します。

```bash
python3 -m papermill ../fabric_move.ipynb "$fabric_run_dir/fabric_move.delete.executed.ipynb" \
  -r command delete-source \
  -r log_dir ../logs \
  -r receipt "$fabric_run_dir/migration.json"
```

`delete-source` は移行記録にある移行先アイテムと配置を再確認してから、対応する移行元アイテムを削除します。途中で失敗した場合は、原因を解消して同じ記録で再実行できます。削除済みのアイテムはスキップします。

## Python CLI で実行する

CLI のコマンドはリポジトリ直下で実行します。`az login` と Fabric の実行条件は Papermill 版と共通です。

```bash
python3 fabric_move.py copy \
  --source-workspace aaaaaaaa-0000-1111-2222-bbbbbbbbbbbb \
  --target-workspace bbbbbbbb-1111-2222-3333-cccccccccccc \
  --source-folder Sales \
  --target-folder Archive \
  --receipt migration.json
```

この CLI 実行例では、リポジトリ直下に `migration.json` を保存します。コピー完了時の標準出力に `Receipt: migration.json` と表示されます。

アイテムを限定する場合は `--item-id <GUID>` を対象ごとに指定します。ワークスペース全体を対象にすると、Fabric によってエクスポート対象から外れたアイテムが標準エラーに表示されます。ログ保存先を変える `--log-dir <ディレクトリ>` と、待機時間を変える `--operation-timeout <秒>` は、サブコマンドの前に指定します。

コピー先での確認が済んだら、`python3 fabric_move.py delete-source --receipt migration.json` で移行元を削除できます。移行記録の JSON 形式は Papermill 版と共通です。

## ログと HTML レポート

上記の実行例では、リポジトリ直下の `logs/` を保存先に指定します。Papermill 実行では詳細テキストログを保存し、そのログを読み直して HTML を生成します。実行結果ノートブックには保存先のパスが表示されます。

```text
logs/
├── fabric-rest-<実行時刻>-<識別子>.log
└── fabric-rest-<実行時刻>-<識別子>.log.report/
    └── fabric-migration-report.html
```

- **テキストログ**は UTF-8 です。リクエストと応答を番号で対応付け、URL、ヘッダー、ボディーを記録します。リクエストの認証ヘッダーは除外します。Papermill 版ではボディーを再整形せず、実行結果と照合済みアイテムも記録します。
- **HTML**はリポジトリ直下の `fabric-migration-report.html` の形式で表示します。冒頭で Papermill コマンドと作業ディレクトリを確認できます。API 呼び出しを開くと「リクエスト全文」を確認でき、応答は「応答ヘッダー」「応答本文」「応答全文」に分かれています。

全文ログと生成 HTML にはアイテム定義や接続設定が含まれます。Papermill では、指定したログディレクトリが他の利用者にも書き込み可能な場合、両ファイルを非公開の一時ディレクトリに保存します。CLI では書き込みを制限できる場所を `--log-dir` で指定できます。`logs` のリンク、仮想環境、生成ログなどは `.gitignore` の対象です。

### 保存済みのログから HTML を生成する

`work/` で `report_log` に既存の詳細ログを指定します。CLI で保存した詳細ログも読み込めます。この処理はローカルで完結します。

```bash
fabric_report_run_dir=$(mktemp -d)
python3 -m papermill ../fabric_move.ipynb "$fabric_report_run_dir/fabric_move.report.executed.ipynb" \
  -r command report \
  -r report_log ../logs/fabric-rest-YYYYMMDDTHHMMSSZ-xxxx.log
```

以前のログに元の実行情報がない場合は、`-r original_command '<元のコマンド全文>'` と `-r original_work_dir '<元の作業ディレクトリ>'` で補えます。

## Fabric REST API

- [Bulk Export Item Definitions](https://learn.microsoft.com/ja-jp/rest/api/fabric/core/items/bulk-export-item-definitions)
- [Bulk Import Item Definitions](https://learn.microsoft.com/ja-jp/rest/api/fabric/core/items/bulk-import-item-definitions)
- [Create Folder](https://learn.microsoft.com/ja-jp/rest/api/fabric/core/folders/create-folder)
- [Delete Item](https://learn.microsoft.com/ja-jp/rest/api/fabric/core/items/delete-item)
