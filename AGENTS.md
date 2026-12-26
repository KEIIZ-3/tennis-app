# Tennis-App Codex作業ルール

## 1. 適用範囲

- すべてのパスはtennis-app起点で扱う。
- このファイルを作業開始時に最後まで読む。
- ユーザー入力は、長文、ログ、コード、箇条書き、スクリーンショット説明を含め、最後まで1つの改善要求として扱う。
- 現物コード、ログ、既存テストに基づいて判断する。
- 不足情報があっても先に調査を進め、本当に実装不能な場合だけ1回質問する。

## 2. 実装原則

- 既存ファイル名と業務仕様を依頼なく変更しない。
- unrelatedな変更を混ぜない。
- モンキーパッチ、import副作用による差し替え、暫定回避を新規導入しない。
- リファクタリングでは計算式、辞書キー、DB保存項目、update_fields、公開インターフェース、画面仕様を維持する。
- マイグレーションは必要な場合だけ作成する。
- 必要なテストを追加または修正する。

## 3. Git運用

- CodexはGitコマンドとGitHub CLIによる公開操作を実行しない。
- Codexはgit fetch、git pull、git switch、git add、git commit、git push、gh pr create、およびその他のGit metadata書き込みを行わない。
- mainとorigin/mainのfast-forward同期は、Codex起動前に親PowerShellが行う。
- Codexは現物調査、コード編集、テスト、差分相当の確認、report.md作成、handoff.json作成までを行う。
- handoff.jsonには、agent/で始まる英小文字kebab-caseの専用ブランチ名、公開対象ファイル、コミットメッセージ、PRタイトル、PR本文を記録する。
- handoff.jsonのfilesには、git statusだけを根拠にせず、読み取り専用の実差分確認でworking tree changeが存在するファイルだけを記録する。
- Git公開工程はCodex正常終了後に、scripts/start-codex.ps1がscripts/publish-from-handoff.ps1を親PowerShellとして実行する。
- publish-from-handoff.ps1はhandoff.jsonの対象ファイルだけを明示的にステージし、commit、push、Draft PR作成、Ready化、head commitを固定したsquash auto-merge登録を行う。
- report.md、handoff.json、.pr-body.md、.codex-prompt.tmpはコミットしない。
- .pr-body.mdとhandoff.jsonの後始末はpublish-from-handoff.ps1が行う。
- auto-merge登録後は必須チェックtestとRulesetにマージ実行を委ね、自動化を停止する。GitHub側の品質ゲートが必須化されている場合はcodex-review-gateも必須とする。

## 4. 必須確認

- 編集したファイルの変更前後の内容比較
- 末尾空白、競合マーカー、不正な改行などの差分品質確認
- trailing whitespaceはCRLF/LFの双方をGitのdiff check相当で確認する。
- 改行コードだけの大規模diffを機能変更へ混ぜない。巨大diffはignore-cr-at-eol相当の比較で実質差分とEOL差分を分離する。
- ファイル全体のEOL normalizationを機能PRへ混ぜない。
- 変更量と対象範囲の確認
- 変更ファイル一覧
- 利用可能な関連テスト
- PowerShell変更時は変更した全ps1のPowerShell AST解析
- Python変更時は対象ファイルのpython -m py_compile
- report.md、.pr-body.md、.codex-prompt.tmpのignore設定確認
- handoff.jsonのJSON構文、必須項目、公開対象ファイル一覧の確認
- 既存業務コードへの影響確認

実行不能な確認は、コマンド、エラー、理由をreport.mdへ記録する。

## 5. 自動化ルール

- 通常開発の入口はscripts/start-codex.ps1とする。
- start-codex.ps1はscripts/codex-auto.ps1を起動し、正常終了かつhandoff.jsonが存在する場合だけscripts/publish-from-handoff.ps1を親PowerShellとして起動する。
- 共通処理はscripts/common.ps1へ集約し、入口へ重複実装しない。
- 改善内容の入力は1回だけとし、「改善内容を入力してください」と表示する。
- scripts/prompts/prompt-dev.txtの{{IMPROVEMENT}}へ入力全体を埋め込み、Codexへ自動送信する。
- 長い運用promptをユーザーへ要求しない。
- 通常開発のPRは、mainの有効な必須チェックtest・codex-review-gate（GitHub Actions発行元固定）、会話解決必須、バイパスなしを確認できる場合、publish-from-handoff.ps1でheadを固定してauto-mergeを予約し、GitHubの品質条件成立後にsquash mergeを委ねる。設定を確認できない場合は従来通り最新headのCodexレビュー完了、未解決指摘なし、CI合格を先に確認してから登録する。
- レビュー未完了、指摘あり、CI不合格、取得失敗、タイムアウト時の直接マージは禁止する。GitHub側の品質ゲートが検証済みの場合のみPR更新後も自動マージ予約を維持・再登録できる。手動マージの品質確認は従来通りとする。
- publish-from-handoff.ps1のcommit直前の公開前品質ゲート通過を完了条件とする。
- CodexへGit metadata書き込み権限を要求しない。

## 6. 禁止事項

- force push
- rebase
- reset
- 作業ブランチ削除
- publish-from-handoff.ps1によるauto-merge登録とscripts/merge-pr.ps1以外からのPRマージ
- 本番操作
- 無制限なPC全体またはリポジトリ外への書き込み

禁止操作が必要な場合だけ停止して確認する。認証・権限エラー、テスト失敗、業務仕様判断が必要な場合も停止して状況を報告する。

## 7. report.md必須項目

- 変更概要
- 変更ファイル
- 設計意図
- 挙動変更の有無
- 自動化される内容
- 操作手順
- 従来との差分
- 追加・変更・廃止したスクリプト
- テンプレート一覧
- 自動化しない危険操作
- 実行した確認
- 未実行確認と理由
- PR番号
- PR URL
- 最新コミットSHA
- 残リスク
- handoff.jsonの作成内容
