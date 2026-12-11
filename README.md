# 咖波小幫手 Render 備援版

和 NobleHost 主機同一份 bot，多了三件事：

1. **`/health` 端點**：給 UptimeRobot 每 5 分鐘 ping，Render 免費服務不睡著
   （每月 750 小時額度剛好夠一個服務 24 小時跑）。
2. **`BOT_ROLE=standby`**：只跑 /health、**不登入 Discord**。
   同一個 token 兩台同時上線會每則訊息回兩次、提醒發兩次，所以備援平常必須待命。
   NobleHost 掛掉時，把 Render 的 `BOT_ROLE` 改成 `primary` 重新部署，
   咖波就從 Render 接手；NobleHost 修好後改回 `standby`，避免雙開。
3. **`DATABASE_URL`（選填）**：設定外部 Postgres（如 Neon 免費版，免信用卡）後，
   提醒和監測資料存資料庫，Render 重啟/重新部署都不會消失。
   不設定的話存本機 JSON，Render 重啟就沒了——聊天功能不受影響。

## 部署步驟

1. 把這個資料夾推到一個 GitHub repo（或在 Render 選既有 repo 指定此目錄）。
2. Render → New → Web Service → 連 repo，`render.yaml` 會自動帶入設定。
3. 在 Render 環境變數填 `DISCORD_TOKEN`、`GEMINI_API_KEY`
   （和 NobleHost 上同一組，自己貼，不要貼到聊天室），
   有 Neon 的話再填 `DATABASE_URL`。
4. 部署完成後拿到 `https://capoo-bot-backup.onrender.com` 之類的網址，
   在 UptimeRobot 新增 HTTP monitor，URL 填 `網址/health`，間隔 5 分鐘。
5. 打開 `網址/health` 應看到 `{"ok": true, "role": "standby", ...}`。

## 注意

- 免費額度每月 750 小時：只保活這一個服務剛好，別再開第二個常駐服務。
- 主機（NobleHost）和備援（Render）**不要同時 primary**。
- Fly.io 沒綁卡只有一次性 $1 / 7 天，現階段不適合放長期備援。
