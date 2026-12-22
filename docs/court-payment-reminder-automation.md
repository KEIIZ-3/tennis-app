# コート代未払いLINE通知の定期実行

GitHub Actions の `Court payment reminders` workflow は毎日 00:00 UTC（日本時間 09:00）に、Render 上の専用エンドポイントへ POST します。エンドポイントは実行日の8日後を対象に、既存の `send_court_payment_reminders` を呼び出します。

## 初期設定

同じ十分に長いランダム値を、次の2箇所に設定します。値はソース、ログ、ドキュメントへ記録しません。

1. Render の対象Web Serviceで `COURT_PAYMENT_REMINDER_TOKEN` を環境変数として追加し、サービスへ反映する。
2. GitHub repository secret `COURT_PAYMENT_REMINDER_TOKEN` に同じ値を設定する。
3. GitHub repository secret `COURT_PAYMENT_REMINDER_URL` に Render アプリの完全なURL（例: `https://<service>.onrender.com/api/jobs/court-payment-reminders/`）を設定する。

Render Dashboard で環境変数を保存する際は、デプロイを伴う保存方法を選ぶか、次回デプロイ後に反映を確認します。トークンがRender側で未設定の場合は503、不一致またはAuthorizationヘッダーがない場合は401で拒否されます。

## 実行結果の確認

GitHub Actions の実行ログにJSONレスポンスが出力されます。`executed_at`、`target_date`、`target_count`、対象コーチ数、`sent`、`already_sent`、`failed`を確認できます。対象がない日は `target_count` が0で正常終了します。送信失敗はHTTP 502、処理例外はHTTP 500となりworkflowも失敗します。Render Logsにも秘密値を含めず、実行日時、対象件数、集計結果または例外を記録します。

手動確認が必要な場合はGitHub Actions画面から `workflow_dispatch` で起動します。重複実行でも既存の通知履歴により、同じ対象日・同じコーチへの再送は行いません。
