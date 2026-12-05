# 安全政策（Security Policy）

## 安全模型

`web-ai-local-mcp` 透過隨開隨用的 Cloudflare 臨時加密隧道（`trycloudflare.com`，強制 HTTP/2），將遠端 Streamable HTTP MCP 用戶端（例如 Gemini 網頁版與 ChatGPT 網頁版 Developer Mode）橋接至你的本機 Windows 11 開發環境。

內建防護機制：

1. **隨開隨用、關窗即斷**：本機伺服器與 Cloudflare 隧道僅在啟動視窗開啟期間運作。按下 `Ctrl + C` 或關閉視窗時，啟動器透過 Windows Job Object（`KILL_ON_JOB_CLOSE`）與 `taskkill /T /F` 立即終止所有子處理程序。
2. **32 字元隨機路徑金鑰**：MCP 端點掛載於 `/mcp/<32字元隨機金鑰>`（儲存在本機 `.mcp_secret`，並已列入 `.gitignore`）。隨時可透過 `.\.venv\Scripts\python.exe server.py --rotate-secret` 重新產生金鑰。
3. **僅限本機存取的異動監控頁**：`/activity`、`/activity/events` 與 `/activity/rename` 嚴格拒絕任何帶有代理或 Cloudflare 標頭（`cf-connecting-ip`、`cf-ray`、`x-forwarded-for` 等）或非本機 `Host` 標頭的請求，一律回傳 `403 Forbidden`；並強制驗證 POST 的 `Content-Type` 與同源標頭。
4. **高風險指令與系統路徑防護（`safety.py`）**：攔截提權指令（`sudo`、`gsudo`、`runas`、`Start-Process -Verb RunAs`）、磁碟格式化與分割指令（`diskpart`、`format`、`Format-Volume`、`Clear-Disk`、`bcdedit`）、系統關機／重開機、修改 `HKLM`／`HKCR` 登錄機碼、停用 Defender、管線直接執行遠端腳本（`iwr ... | iex`），以及對任何磁碟根目錄、`C:\Windows`、`Program Files`、`ProgramData`、`C:\Users`、家目錄與預設工作區根目錄執行遞迴刪除或寫入（採 Windows 大小寫不敏感比對）。
5. **選用的 Windows UAC 授權（預設 `MCP_ALLOW_GUI_SUDO=0` 關閉）**：僅在使用者明確開啟時才會暴露 `run_admin_command`。執行前仍會通過上述所有安全檢查，先在桌面顯示完整指令確認視窗（預設按鈕為「否」），再交由 Windows 原生 UAC 視窗授權，密碼與授權過程完全不經過 AI。

## 最佳實務建議

- 切勿公開分享或提交 `.env`、`.mcp_secret`、`last_mcp_url.txt` 或執行中的 `trycloudflare.com` 網址。
- 開發工作結束後請立即關閉啟動視窗。
- 專案一律使用 Git 版本控制，確保所有 AI 的修改皆可審查與還原。

## 漏洞回報

若發現任何安全問題，請於 GitHub 倉庫開啟私密安全回報（Security Advisory）或聯絡維護者，請勿在公開議題直接貼出利用細節。
