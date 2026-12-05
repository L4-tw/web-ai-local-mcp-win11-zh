# 專案交接文件（web-ai-local-mcp Windows 11 繁體中文版）

建立時間：2026-12-05
專案路徑：`C:\Users\cute7\OneDrive\Desktop\程式\web-ai-local-mcp`
預設工作區（`LOCAL_MCP_WORKSPACE`）：`C:\Users\cute7\OneDrive\Desktop\程式`

## 1. 目前進度與環境狀態

- **Windows 11 移植與繁體中文在地化**：已完成並通過端對端實測。
- **本機服務與隧道**：目前已在背景啟動（Port `18204`，`cloudflared` HTTP/2 隧道執行中）。
- **網頁端接線**：使用者已於網頁版成功掛載自訂應用程式 `Web Ai Local Mcp`，並同步完成 10 個 MCP 工具（`list_files`、`read_file`、`search_files`、`write_file`、`edit_file`、`run_command`、`start_background_command`、`get_background_job`、`list_skills`、`read_skill`）。
- **Port 登記**：`18204` 已驗證避開 Windows Hyper-V／WinNAT 保留區，並已登記至全域 `C:\Users\cute7\.gemini\config\AGENTS.md` 的「已登記 Port 總表」。
- **本機監控頁**：`http://127.0.0.1:18204/activity`（僅限本機瀏覽器開啟）。

## 2. 專案檔案結構與說明

| 檔案 | 狀態 | 說明 |
| :--- | :--- | :--- |
| `win_compat.py` | 新增 | Windows 相容層（UTF-8 主控台設定、PowerShell `-EncodedCommand`／cmd 指令組裝、`taskkill /T /F` 處理程序樹清理、UTF-8／OEM 字碼頁解碼） |
| `server.py` | 已改寫 | MCP Streamable HTTP 伺服器，預設 Port `18204`，支援跨磁碟與 Windows 路徑、CRLF 相容編輯、`run_admin_command`（確認視窗 + UAC，預設關閉） |
| `safety.py` | 已改寫 | 大小寫不敏感的 Windows 關鍵路徑寫入／刪除保護，以及高風險 PowerShell／cmd 指令攔截 |
| `skills_scanner.py` | 已改寫 | 掃描 Antigravity 全域／專案 Skills、`AGENTS.md`、`GEMINI.md` 與 `rules\*.md` |
| `activity_monitor.py` | 已改寫 | `/activity` 本機即時監控網頁，台灣繁體中文介面、正黑體字型、純文字標籤 |
| `launcher.py` + `start.bat` | 新增 | Windows 一鍵啟動器（`.bat` 維持純英文 ASCII，中文由 Python 輸出；自動複製網址至剪貼簿與 `last_mcp_url.txt`；Job Object 綁定子處理程序） |
| `README.md` / `.env.example` / `CHANGELOG.md` | 已改寫 | 台灣繁體中文說明文件與版本紀錄 |
| `.gitignore` | 已更新 | 已排除 `.env`、`.mcp_secret`、`last_mcp_url.txt`、`*.log`、`*.jsonl`、`.venv/`、`__pycache__/`、`_e2e_test/` |
| `start.sh` | 保留原樣 | 原版 macOS 啟動腳本 |

## 3. 尚未完成或待決定的後續工作

1. **公開至個人 GitHub 倉庫（MIT 授權允許）**：
   - 目前 `git remote` 仍指向原作者 `https://github.com/729-chazi/web-ai-local-mcp.git`，無推送權限。
   - 需決定要 **Fork 原倉庫** 還是 **建立新倉庫**，並提供目標 GitHub 帳號與倉庫名稱。
   - 必須保留 `LICENSE` 原作者版權聲明（`Copyright (c) 2026 729-chazi`）。
2. **剩餘英文文件在地化（選用）**：
   - `SECURITY.md` 與 `CONTRIBUTING.md` 目前仍為原版英文 macOS 說明，若要一併公開，建議改寫為 Windows 繁體中文版。
3. **本機測試紀錄清理（選用）**：
   - 若要清除先前實測留下的紀錄，可刪除 `activity.jsonl` 與 `activity.log`。
4. **UAC 提權工具實測（選用）**：
   - `MCP_ALLOW_GUI_SUDO=1` 的桌面確認視窗與 Windows UAC 流程尚未經人工實測，目前預設關閉。

## 4. 重要操作提醒

- 本專案的預設工作區是上層資料夾 `C:\Users\cute7\OneDrive\Desktop\程式`，存取 `web-ai-local-mcp` 內檔案時請使用 `web-ai-local-mcp\...` 相對路徑或完整絕對路徑。
- `run_command` 預設使用 **Windows PowerShell 5.1**，串接多條指令請用 `;`（不可使用 `&&` 或 `||`）。
- 嚴禁對 `.env`、`.mcp_secret`、`last_mcp_url.txt` 進行公開提交或輸出金鑰內容。
- 若重開 `start.bat`，Cloudflare 臨時網址會變更，需於網頁版刪除舊連線後再重新貼上新網址。
