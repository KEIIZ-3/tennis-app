# Tennis-App Codex自動化

## 概要

デスクトップの「Tennis-App 開発」をダブルクリックし、改善内容だけを1回入力すると、Codexが調査、実装、テスト、差分確認、ローカルreport.mdとhandoff.jsonの作成まで進めます。Codex正常終了後、親PowerShellがhandoff.jsonに基づいてコミット、push、Draft PR作成、Ready化を行います。mainでGitHub側品質ゲートの必須化を確認できれば、squash auto-mergeを先に予約し、GitHubが最新headのレビュー・CIとRulesetの条件を確認してマージします。必須化を確認できない場合は従来のローカル品質確認を使用します。

レビュー承認後は「PRマージ」をダブルクリックしてPR番号だけを入力すると、PR検証、Ready化、merge commit、main同期まで進みます。

Codexはworkspace-writeで動作し、GitコマンドやGitHub CLIによる公開操作を実行しません。force push、rebase、reset、ブランチ削除、本番操作は自動化しません。

## 構成

- common.ps1: UTF-8、Git、GitHub CLI、認証、main同期、入力、prompt、PR、report関連の共通関数
- start-codex.ps1: 開発用ショートカットの入口。Codex正常終了後に公開工程を起動
- codex-auto.ps1: 改善内容入力、prompt-dev読込、一時prompt生成、Codex自動実行
- publish-from-handoff.ps1: handoff検証、専用ブランチ作成、対象ファイル限定のcommit、push、Draft PR作成、Ready化、head commit固定のsquash auto-merge登録
- merge-pr.ps1: PR番号入力後の検証、Ready、Merge、main同期
- install-shortcuts.ps1: デスクトップショートカット作成
- prompts/prompt-dev.txt: 通常開発
- prompts/prompt-review.txt: レビュー
- prompts/prompt-merge.txt: マージ方針
- prompts/prompt-hotfix.txt: 緊急修正
- prompts/prompt-refactor.txt: 挙動維持リファクタリング

new-task.ps1は廃止しました。通常開発の入口はstart-codex.ps1へ一本化しています。

## セットアップ

前提:

- Windows PowerShell
- Git
- GitHub CLI
- gh認証済み
- Codex CLI

初回のみリポジトリルートで次を実行します。

    powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install-shortcuts.ps1

デスクトップへ次の2つが作成されます。

- Tennis-App 開発
- PRマージ

この導入操作だけがデスクトップへ書き込みます。

## 開発の使い方

1. 「Tennis-App 開発」をダブルクリックします。
2. 「改善内容を入力してください」と表示された複数行画面へ、改善要求全体を貼り付けます。
3. 「開始」を押します。
4. PRのauto-merge登録とローカルreport.mdの表示まで待ちます。

長い運用promptを貼り付ける必要はありません。要件、ログ、コード、箇条書き、スクリーンショットの説明を1回で入力できます。

PowerShellから直接実行する場合:

    .\scripts\start-codex.ps1

文字列を引数で渡す場合:

    .\scripts\start-codex.ps1 -Request "改善内容"

OPEN中の既存PRを継続修正する場合は、PR番号を明示します。本文からPR番号を推測しません。

    .\scripts\start-codex.ps1 -PrNumber 264 -Request "CIのEOF空行を修正"

このモードは対象PRが現在のrepositoryに属するOPENなPRであることを確認し、head branchを`origin`から取得します。ローカルbranchがなければtracking branchを作成し、存在する場合はupstream一致とfast-forward可能性を検証して同期します。Codex終了後は同じhead branchへ通常pushし、新規branchや新規PRを作成しません。

## 内部フロー

start-codex.ps1はcodex-auto.ps1を起動します。Codexが正常終了しhandoff.jsonが存在する場合だけ、handoff対象のworking tree diffをread-only Gitコマンドで検査し、問題がなければpublish-from-handoff.ps1を親PowerShellとして続けて起動します。trailing whitespace、競合マーカー、通常diffと`--ignore-cr-at-eol`の差が極端なEOL normalizationを検出した場合は、stageや公開へ進みません。改行コードの自動修正は行いません。

開始時に`scripts`一式をrepository外の一時ディレクトリへ固定し、repository rootは別の明示引数として保持します。既存PRのheadへ切り替えた後も、Codex起動からhandoff検出、検証、stage、commit、push、既存PR更新まで開始時点の制御コードを使います。一時コピーは正常終了時と異常終了時のどちらも`finally`で削除を試みます。

1. UTF-8設定
2. GitHub CLI PATH確認
3. gh認証確認
4. Git状態確認
5. 通常モードはmain、`-PrNumber`指定時は検証済みPR headをfast-forward同期
6. 改善内容の1回入力
7. prompts/prompt-dev.txt読込
8. {{IMPROVEMENT}}への改善内容埋込
9. ignore済み.codex-prompt.tmpの一時生成
10. Codexへpromptをstdin送信
11. Codexが調査、編集、テスト、差分確認、report.md、handoff.json作成を実施
12. Codex終了後に一時promptを削除
13. 正常終了時だけhandoff.jsonを検証
14. 親PowerShellが許可ファイルだけをstage・commitし、通常モードは新規PR作成、既存PRモードは同じhead branchへpush
15. GitHub側の品質ゲート必須化を確認（未確認の場合は共通のローカル品質ゲートを使用）
16. pushしたhead commitを固定してsquash auto-mergeを登録
17. report.mdのPR情報を更新し、一時的なhandoff.jsonと.pr-body.mdを削除

GitHub側の有効なRulesetで `test` と `codex-review-gate`（GitHub Actions発行元固定）、未解決スレッドの解消必須、バイパスなしを確認できる場合のみ、Ready化後すぐにauto-mergeを予約します。PCは予約完了後に終了できます。未設定・API取得失敗時は従来のローカル品質ゲートへ戻ります。ローカル品質ゲートは最大15分間待機し、最新head commitに対する正式なCodexレビュー、または検証済みCodex Botが投稿した`codex-review-state:v1`サマリー（レビュー完了かつ未解決指摘なし）を完了証跡として扱います。レビュー未完了、未解決指摘、CI失敗・未完了、状態取得失敗、head commit変更のいずれかではマージせず停止します。既存PRの手動マージは従来の品質判定を使用します。auto-merge登録後もRuleset「Protect main」がマージ可否を制御し、`--match-head-commit`により意図しないcommitのマージを防止します。

handoff.jsonの`files`には、新規・変更・削除したパスをリポジトリ相対パスで列挙します。renameはGit内部で削除と追加として表現され得るため、旧パスと新パスの両方を列挙してください。公開処理は各パスに作業ツリーの変更があることを確認し、`git add -A -- <列挙パス>`で列挙対象だけをstageします。存在しないパスは、Gitで追跡済みの削除である場合だけ許可します。stage後はrename検出を無効にした変更パス一覧をallowlistと完全一致させるため、列挙外の変更はcommitされません。

diff品質の判定と閾値は`common.ps1`へ集約し、Codex終了直後のworking tree検査と公開直前のstaged diff検査で共有します。検証とstageは`Invoke-HandoffStaging`へ集約されています。統合テストは一時Gitリポジトリでworking tree品質ゲートと`publish-from-handoff.ps1 -FunctionsOnly`の本番関数を呼び出します。GitHub CLI、remote、PR、auto-mergeは統合テストの対象に含めません。

既存PRモードは`-PrNumber`だけを正本とし、handoff.jsonの`publish_mode: existing_pr`、`pr_number`、`branch`との一致も検証します。push後にPRがOPENのまま同じbranchを指し、head SHAが新しいcommitへ更新されたことを確認します。既存のauto-merge設定は保持します。GitHub側の必須品質ゲートを確認でき、ReadyのPRでauto-mergeが無効になっている場合だけ、最新headを固定して予約を再登録します。直接mergeは行いません。履歴の分岐をforce push、rebase、resetで解消することはありません。

## PRマージ

レビュー承認後:

1. 「PRマージ」をダブルクリックします。
2. PR番号だけを入力します。
3. 完了まで待ちます。

スクリプトは次を確認します。

- PRがOPEN
- mergeableがMERGEABLE
- merge stateがCLEAN
- 変更要求がない
- CIチェックが1件以上あり、すべて成功済み、neutral、またはskipped
- 最新head commitに対するCodexレビューが完了
- 未解決レビューコメントがない

確認後、DraftをReadyへ変更し、merge commit方式でマージし、ローカルmainをfast-forward同期します。作業ブランチは削除しません。

直接実行する場合:

    .\scripts\merge-pr.ps1

番号を引数で渡す場合:

    .\scripts\merge-pr.ps1 -PrNumber 155

## ローカル専用ファイル

次は.gitignoreで除外され、Git管理されません。

- report.md
- report.previous.md
- .pr-body.md
- .codex-prompt.tmp

Codex開始前に前回のreport.mdは、リポジトリの絶対パスから識別した一時ディレクトリ内のreport.previous.mdへ退避し、古いhandoff.json、.pr-body.md、.codex-prompt.tmpは削除します。これにより切り替え先branchの.gitignoreに依存せず前回記録を残しつつ、残骸を今回の成果物と誤認しません。handoff.jsonもコミット対象外ですが、公開成功時だけpublish-from-handoff.ps1がhandoff.jsonと.pr-body.mdを削除します。途中で失敗した場合は診断と再実行判断のため両方を残します。

## トラブル対応

- 未コミット変更: コミットまたは手動整理してから再実行してください。スクリプトはresetや削除を行いません。
- gh認証エラー: gh auth login後にgh auth statusを確認してください。
- main同期エラー: 履歴が分岐している可能性があります。スクリプトはrebaseやresetを行いません。
- Codex未検出: codex --versionが成功するようPATHを設定してください。
- promptテンプレートエラー: prompts/prompt-dev.txtと{{IMPROVEMENT}}を確認してください。
- PR検証エラー: GitHubでコンフリクト、checks、変更要求、未解決レビューを解消してください。
- 一時promptが残った: Codex強制終了時に残る場合があります。.codex-prompt.tmpはignore済みで、内容確認後に手動削除できます。
