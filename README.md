# cmux DevKit

公式の cmux に、SSH 上の画像・動画を再ダウンロードせずに開くプレビューと、現在の作業ツリーに対応する Git Graph を追加する macOS 用コンパニオンです。

## インストール

Mac に cmux と Xcode Command Line Tools、SSH 接続先に Python 3.8 以降・Git・Nix が必要です。開発コンテナ内の成果物をクリックで見る場合は、後述のコンテナ用リンクを設定します。接続先、ユーザー、鍵、ポートは各自の `~/.ssh/config` に設定します。鍵や SSH 設定の登録先は各自の Mac です。

```sh
git clone https://github.com/hiroyaiyori/cmux-devkit.git
cd cmux-devkit
./setup my-dev
```

`my-dev` を普段の SSH 接続名に置き換えてください。cmux が未導入の Mac は Homebrew で公式 cask をインストールします。セットアップは `~/Applications/cmux DevKit.app` を起動し、cmux に二つのアクションを登録し、SSH 先のユーザー領域に [gg](https://github.com/hiroyaiyori/gg) の検証済みコミットと呼び出し用コマンドを配置します。別の接続名を追加するときも同じ手順です。更新はこのクローンで `git pull --ff-only` の後、同じセットアップを実行します。

Mac に再ログインしたら cmux DevKit を開いてください。毎回使う場合は、macOS のシステム設定でログイン項目に追加できます。

## 使う

Mac の cmux で `cmux ssh my-dev` を開きます。

| やりたいこと | 操作 |
|---|---|
| 画像や動画をすぐ確認したい | SSH ターミナルで `~/.local/share/cmux-devkit/action preview ./video.mp4`。現在のディレクトリを基準にし、同じワークスペースの cmux プレビューを開きます。パスに空白を含む場合は引用符で囲んでください。 |
| エージェントの作業中にプレビューしたい | Mac の DevKit メニューから「キャッシュでプレビュー…」でパスを入力します。cmux のパレットにも「キャッシュでプレビュー」を登録します。テキスト選択に対応するアプリでは macOS の「サービス」から選択範囲を渡せます。 |
| 最新版を取り直したい | DevKit メニューの「再取得してプレビュー…」を使います。 |
| 今の作業ツリーの履歴と差分を見たい | SSH ターミナルで `~/.local/share/cmux-devkit/action graph`。エージェント作業中は DevKit メニュー、または cmux のパレットで「Git Graph」を選びます。確認したいディレクトリをコマンドの引数に明示することもできます。 |
| 標準の ⌘クリックを使いたい | cmux 標準プレビューが開きます。DevKit が転送の受信量を表示します。キャッシュの再利用を使うときは上記の DevKit アクションを選びます。 |
| ワークスペースの × を隠したい | Mac の cmux ターミナルで、このクローンの `./workspace-sidebar` を実行します。公式の Workspaces テンプレートから行の × を外し、右クリックの Close とキーボード操作を残します。元の一覧には Settings → Custom Sidebars から戻せます。 |

キャッシュ用アクションを選んだ時点で「確認中」を表示し、転送中は受信量、取得済みなら「キャッシュから表示」を出します。ファイル転送の完了と、WebKit や macOS がその動画コーデックを再生できるかどうかは別です。

Git Graph は初めて必要になったときに起動し、ワークスペースと作業ツリーに対応するループバックのプロセスとブラウザタブを再利用します。通常の Mac のブラウザでリモートの localhost を開くためのポート転送は構成しません。DevKit では同じリモートワークスペース内のブラウザを使います。

## コンテナ内のファイルをクリックで見る

### DevKit 版 cmux の ⌘クリック

herdr に表示された `tmp/reports/result.md`、`/usr/src/app/output/full_vid.mp4`、`./output/` を **⌘クリック**すると、クリック元の cmux ペインにブラウザタブが開きます。herdr がマウスを捕捉する場合は **⌘⇧クリック**を使います。相対パスは登録したコンテナディレクトリが基準です。動画は必要なバイト範囲から読み込みます。Mac のアクセシビリティ許可、OCR、Claude の設定は不要です。

1. Apple Silicon Mac では、GitHub Actions の「Build native path preview」で成功した実行を開き、Artifacts の `cmux-devkit-arm64` をダウンロードします。展開先で `shasum -a 256 -c cmux-devkit-arm64.sha256` を実行し、内側の ZIP から `cmux DEV devkit-preview.app` を取り出して開きます。ソースから作る場合は Xcode（Metal Toolchain を含む）、Zig、Rust を用意し、クローンで `bash scripts/build-cmux` を実行します。
2. **開いた DevKit 版 cmux の Mac ローカルタブ**で、DevKit のクローンに移動して以下を実行します。`my-dev` は SSH 接続名、`backend` はコンテナ名か ID、`/app` はコンテナ内のプロジェクトルートに置き換えます。

   ```sh
   python3 container-links my-dev backend --connect --click-root /app --native-only
   ```

`--connect` は同じウインドウの該当 SSH ワークスペースを再利用し、初回は作成します。同じ接続先が複数ある場合は `cmux --json --id-format uuids list-workspaces` で一覧を見て、`--connect` を `--workspace UUID` に置き換えてください。コンテナを作り直したときは手順 2 を繰り返します。登録先でパスが見つからないと、開いたタブに 404 が表示されます。

### cmux-link で開く

Mac のクローンで、Docker を操作できる SSH 接続名と実行中のコンテナ名を指定します。SSH ホストとコンテナには Python 3 が必要です。

```sh
./container-links my-dev backend
```

Claude Code の回答に自動でリンクを添える場合は、上のコマンドに `--claude-root /path/to/project` を付けます。指定ディレクトリ内の `.claude/rules/cmux-container-previews.md` に、閲覧を頼まれたファイルをリンクにする指示を追加します。ほかのエージェントには「成果物を見せるときはコンテナ内で `cmux-link -- ファイル` を実行し、表示された URL を返して」と伝えてください。

コンテナ内で実行すると、現在のディレクトリを基準に、ファイルまたは指定ディレクトリ専用の URL が出ます。cmux の同じ SSH 接続先のターミナルで URL を **⌘クリック**すると、cmux 内蔵ブラウザで開きます。Markdown とログはテキストで表示します。対応メディアでは部分取得とシークが使えます。

```sh
cmux-link -- tmp/reviews/result.md
cmux-link -- './output/preview video.mp4'
cmux-link -- ./output/
```

ディレクトリを指定すると、その中の一覧を開き、サブフォルダ・画像・動画へ移動できます。フォルダは先頭に並び、100件ずつ表示します。隠しファイルとシンボリックリンクは一覧・直接アクセスの両方から除きます。単一ファイルのリンクから隣のファイルや親フォルダへは移動できません。

リンクは発行から7日間有効です。同じパスで再発行すると期限が延び、再読み込み時はそのパスの最新版を表示します。SSH ホストのループバックで起動する小さなサーバーが、リンクで選んだファイルやフォルダの一覧をコンテナで読んで転送します。リンクを知り、このループバックに接続できる人は有効期間中に閲覧できます。Mac のブラウザに直接貼ると Mac 側の localhost を指すため、cmux の対象 SSH ワークスペースで開いてください。

動画データはブラウザが必要な範囲を取得します。ブラウザのキャッシュには再検証用の ETag を使います。次節の 5 GB の管理対象は「キャッシュでプレビュー」で取得したコピーです。SSH ホストの再起動後、またはコンテナを作り直した後は同じセットアップを実行してください。コンテナを作り直した場合はリンクも再発行します。デフォルトのコンテナユーザーが root のときは `/usr/local/bin/cmux-link`、それ以外はそのユーザーの `~/.local/bin/cmux-link` に配置します。

## キャッシュ

キャッシュは `~/Library/Caches/cmux-devkit` に置きます。接続名、リモートの絶対パス、実行ユーザー、ファイルシステム情報、サイズ、更新時刻を照合します。再生成された同名ファイルは新しい版として保存し、開いたままの古いタブもそのまま再生できます。再転送を強制する操作も用意しています。同じファイルへの同時要求は一回の転送を共有します。

- 完了時、起動時、起動中の約30秒ごとに整理します。
- 最後の利用から7日経過したファイルを削除します。合計5 GBを超えると古い順に4 GBまで整理します。
- 開いているプレビューと転送途中のファイルを保護します。5 GBを超える単体ファイルは、最後のタブを閉じた後の整理で削除します。cmux のタブ一覧を取得できない間は、使用中として記録したファイルを保護します。
- 対象は DevKit が作ったキャッシュ内のコピーです。SSH 先の原本、Downloads、cmux 標準プレビューの一時フォルダは掃除の対象外です。

Mac のヘルパーは登録した接続先ごとにアイドル時の SSH 接続を1本使い、リモートのコマンドを受け取ります。通信が切れたら再接続します。リモート側の受付はユーザー専用ディレクトリの Unix ソケットです。複数の Mac が同じホストに接続している場合、パレットはこの Mac の ID を指定します。手動コマンドで接続先の Mac が曖昧なときは `action --client ID preview FILE` を使ってください。ID は各 Mac の `~/Library/Application Support/cmux-devkit/client` にあります。

## 開発時の確認

```sh
python3 -m unittest discover -s tests -v
./build-macos /tmp/devkit-apps
```

DevKit は公式 cmux 用の独立したツールです。
