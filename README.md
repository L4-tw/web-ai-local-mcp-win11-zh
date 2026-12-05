# web-ai-local-mcp（Windows 11 繁體中文版）

一個輕量、**不需網域、不需設定 OAuth、隨開隨用**的本機 **Streamable HTTP MCP 橋接器**，讓支援遠端 MCP 的網頁版 AI（**Gemini 網頁版**、**ChatGPT 網頁版 Developer Mode** 等）可以直接讀寫你電腦上的本機／外接硬碟程式碼、載入本機 Skills 與 `AGENTS.md`／`GEMINI.md` 規範，並以非同步方式執行 `git`、`python`、`npm`、`dotnet` 等開發指令。

> 本版本移植自 [729-chazi/web-ai-local-mcp](https://github.com/729-chazi/web-ai-local-mcp)（原版為 macOS 設計），已改寫為 **Windows 11 相容**並全面改為**台灣繁體中文**介面。

> **為什麼要做這個工具？**
> 許多開發者同時擁有多個 AI 額度（例如本機 IDE／CLI 額度用完，但網頁版 AI 還有大量閒置額度）。相較於需要自購網域並設定 Cloudflare Access 零信任登入的重量級方案，`web-ai-local-mcp` 主打 **10 秒啟動、不需網域、關閉視窗即中斷**，讓不熟悉維運的開發者也能立刻把網頁版 AI 變成順手的本機開發夥伴。

## 適用範圍

底層採用標準 **MCP Streamable HTTP** 協定（路徑內嵌 32 字元隨機金鑰），理論上適用於**所有可填寫遠端 HTTPS MCP 網址、且允許不經 OAuth 直接連線的用戶端**：

| 用戶端 | 支援狀況 | 說明 |
| :--- | :--- | :--- |
| **Gemini 網頁版**（`+ Custom`） | 原作者已實測完整可用 | 支援多帳號切換、多個對話同時使用 |
| **ChatGPT 網頁版**（Developer Mode） | 協定相容 | 支援 Streamable HTTP + `Authentication: None` |
| **其他遠端 Streamable HTTP MCP 用戶端** | 協定相容 | 只要支援標準 Streamable HTTP 端點即可接入 |
| **Google AI Studio 網頁版** | 暫不支援 | AI Studio 網頁版目前尚未開放自訂遠端 MCP 入口 |

## 核心特色

- **不需網域、一鍵啟動（強制 HTTP/2）**：內建 `cloudflared` 臨時加密隧道（預設強制 `--protocol http2`，避免代理環境下 QUIC 斷線導致 `530` 錯誤），約 10 秒產生帶有 32 字元隨機金鑰的 `https://...trycloudflare.com/mcp/<金鑰>`，並**自動複製到 Windows 剪貼簿**；用完關閉視窗即中斷。
- **Windows 原生指令執行**：`run_command` 預設以 **Windows PowerShell 5.1** 執行（可在 `.env` 以 `MCP_SHELL` 切換為 `pwsh` 或 `cmd`），使用 `-EncodedCommand` 傳遞指令以完全避開引號跳脫問題，並強制 UTF-8 輸出，中文不會變亂碼。
- **非同步執行與處理程序樹清理**：以 `asyncio` 子處理程序執行，長時間編譯不會卡住其他對話；逾時或中斷時以 `taskkill /T /F` 終止**整個處理程序樹**，不留殘餘子程式。啟動器另以 Windows Job Object 綁定所有子處理程序，直接關閉視窗也會一併結束。
- **跨磁碟與外接硬碟友善**：預設工作區可指向任一磁碟（例如 `D:\Projects`），啟動前自動檢查資料夾是否存在；檔案工具支援 `C:\...`、`C:/...`、`%USERPROFILE%`、`$env:USERPROFILE`、Git Bash 風格 `/c/Users/...` 等寫法。
- **依專案自動分類 + 本機即時 Diff 監控頁**：
  - 自動從檔案路徑或指令工作資料夾辨識所屬專案／儲存庫（支援 `.git`、`package.json`、`pyproject.toml`、`.sln`、`.csproj` 等標記），並給予獨立顏色標籤；
  - 終端機視窗即時播報 `[時間] [專案名] [修改] 修改檔案：...`；
  - 內建嚴格限定本機存取的監控網頁 `http://127.0.0.1:18204/activity`（經由公開隧道的存取一律回傳 `403`），支援**依專案篩選**、**點擊「改名」自訂標籤名稱**，以及展開檢視**紅綠程式碼差異（Diff）**。
- **自動探索本機 Skills 與專案規範**：內建 `list_skills`／`read_skill`，自動掃描 `%USERPROFILE%\.gemini\antigravity\skills`、`builtin\skills`、`.gemini\config\AGENTS.md`、`.gemini\config\rules\*.md`，以及專案內的 `GEMINI.md`／`AGENTS.md`。
- **多層安全防護（`safety.py`）**：詳見下方「安全防護」。

## 快速開始（Windows 11）

### 1. 環境需求

- Python 3.10 以上（建議從 python.org 安裝並勾選加入 PATH）
- cloudflared：
  ```powershell
  winget install --id Cloudflare.cloudflared -e
  ```
  預設會安裝到 `C:\Program Files (x86)\cloudflared\cloudflared.exe`。安裝後請**重新開啟終端機**讓 PATH 生效；啟動器也會自動到預設安裝位置尋找。

### 2. 下載與設定

```powershell
git clone https://github.com/c112147133-sudo/web-ai-local-mcp-win11-zh.git
cd web-ai-local-mcp-win11-zh
Copy-Item .env.example .env
notepad .env
```

在 `.env` 中設定你的專案資料夾（支援外接硬碟）：

```env
LOCAL_MCP_WORKSPACE=D:\Projects
MCP_PORT=18204
MCP_SHELL=powershell
MCP_REQUIRE_CHANGE_SUMMARY=0
```

> **連接埠注意事項**：Windows 的 Hyper-V／WinNAT 會動態保留大量連接埠（常見 `7000-8600`、`50000-50059`），綁定到保留區會出現 `WinError 10013`。更換連接埠前請先執行：
> ```powershell
> netsh interface ipv4 show excludedportrange protocol=tcp
> Get-NetTCPConnection -LocalPort 18204 -ErrorAction SilentlyContinue
> ```

### 3. 一鍵啟動

直接在檔案總管中**按兩下 `start.bat`**，或在終端機執行：

```powershell
.\start.bat
```

- 第一次執行時會自動建立 `.venv` 虛擬環境並安裝相依套件。
- 啟動成功後，會自動把 `https://xxxx.trycloudflare.com/mcp/<32字元金鑰>` 複製到剪貼簿（同時寫入 `last_mcp_url.txt`），並顯示本機監控頁網址。
- 可用參數：`--local-only`（只啟動本機服務、不建隧道）、`--open-monitor`（自動開啟監控頁）、`--no-pause`（結束時不等待按鍵）。

> **小技巧**：可以在桌面建立 `start.bat` 的捷徑，之後按兩下就能啟動。

### 4. 接入 Gemini 網頁版（必看注意事項）

1. 啟動視窗顯示新網址後，**建議先等 5～10 秒**（讓 Cloudflare 臨時網域的 DNS 生效）。
2. 開啟 `gemini.google.com` → 左側選單的 **Customization（自訂）** → **Connected Services／已連結的應用程式** → 點擊右上角 **`+ Custom`**。
3. 貼上剛才複製的 `https://...` 網址，按下一步並同意連線（驗證方式選「無」即可，金鑰已包含在路徑中）。
4. **強烈建議：將工具權限改成「一律允許」**
   連線後點進剛新增的自訂 MCP 應用程式詳細頁面，在 **「應用程式動作」** 下將 **寫入／刪除** 以及各項工具（`List files`、`Read file`、`Edit file`、`Run command` 等）的權限統一切換為 **「一律允許」**，否則 AI 每次讀檔或改程式都會跳出確認視窗，嚴重打斷工作流程。
5. 在本機瀏覽器開新分頁前往 **`http://127.0.0.1:18204/activity`**，即可即時監控各對話的檔案異動與紅綠 Diff。

### 5. 在網頁版對話啟用工具與接續工作（實戰教學）

1. **新對話先掛載應用程式**：開啟新對話後，在輸入框輸入 `@` 並選取剛新增的應用程式（例如 `Web Ai Local Mcp`），或從輸入框左下角 `+` 號選單啟用；同一個對話內後續訊息通常不需重複 `@`，若發現 AI 忘記呼叫工具時再 `@` 提醒一次即可。
2. **與 Antigravity（AG）接棒的建議開頭提示詞**：
   ```text
   請先呼叫 list_skills 和 read_skill 讀取我的全域 AGENTS.md 與專案規範，
   再使用 read_file 查看目標專案目前的進度，之後再開始修改檔案。
   全程請使用台灣繁體中文回覆，且不要使用 Emoji。
   ```
3. **關於在網頁版執行 Git 推送**：部分網頁版 AI 平台會在雲端攔截包含外部網站網址的工具呼叫（例如 `git push` 或 `git remote set-url` 帶入 `https://github.com/...` 時會回報 `PERMISSION_DENIED`）。建議讓網頁版專注在改程式與本機 `git commit`，最後的 `git push` 回到本機 PowerShell 執行即可。

## 注意事項與常見問題

### 1. 重新啟動後換了新的臨時網址，要怎麼在 Gemini 網頁版更新？
**Gemini 網頁版的自訂應用程式目前無法直接修改既有連線的網址。**
每次關閉視窗再重新啟動，Cloudflare 臨時隧道都會分配新的 `trycloudflare.com` 網址，此時必須：
1. 在 Gemini 網頁版的「已連結的應用程式」中**先刪除舊的自訂連線**；
2. 再點擊右上角 **`+ Custom`**，重新貼上新網址並將權限設為 **「一律允許」**。

### 2. 新增網址時出現「無法存取 MCP 伺服器，請檢查網址」怎麼辦？
- 先等 **5～10 秒**再按一次「下一步」（臨時網域剛建立時 DNS 解析可能稍有延遲）；
- 將網址結尾的 `/mcp/<金鑰>` 換成 `/health`，用瀏覽器開啟測試：看到 `{"status":"ok",...}` 代表隧道正常；
- 啟動器已預設強制 `--protocol http2`，可大幅減少代理環境下 QUIC 協定導致的 `530` 斷線。

### 3. 同時開多個網頁 AI 對話會互相衝突嗎？
- **不會互相擠掉線**：`server.py` 支援多個對話同時連線，且 `run_command` 為非同步執行；監控頁 `/activity` 會依專案分組並支援篩選。
- **使用建議**：可以放心在不同對話中平行處理**不同專案**，或一個負責唯讀分析、一個負責寫程式；但請避免兩個對話同時修改同一個檔案或同時執行同一個建置。

### 4. 指令要用什麼語法？
預設為 Windows PowerShell 5.1：請用 `;` 串接指令（5.1 不支援 `&&`／`||`），環境變數寫成 `$env:PATH`。伺服器會在連線時自動把這些規則告知 AI。若偏好 cmd，可在 `.env` 設定 `MCP_SHELL=cmd`。

## 提供的 MCP 工具

| 工具名稱 | 用途 |
| :--- | :--- |
| `list_files` | 列出資料夾與檔案（預設指向 `LOCAL_MCP_WORKSPACE`，支援跨磁碟；預設隱藏 `.` 開頭與 Windows 隱藏屬性項目） |
| `read_file` | 以行號讀取文字檔（自動略過 UTF-8 BOM） |
| `search_files` | 跨檔案關鍵字／規則運算式搜尋 |
| `write_file` | 新增或覆寫 UTF-8 文字檔（保留原始換行字元，自動記錄 Diff） |
| `edit_file` | 精確片段取代（相容 CRLF 換行檔案，自動記錄 Diff 與增刪行數） |
| `run_command` | 非同步執行本機終端機指令（安全黑名單、逾時自動清理整個處理程序樹） |
| `start_background_command` | 啟動耗時較長的背景工作（如 `npm run build`、`dotnet build`、`pytest`），立即回傳 `job_id`，避免隧道逾時 |
| `get_background_job` | 唯讀等待並查詢背景工作狀態與最新記錄（取代輪詢，避免觸發重複指令確認） |
| `list_skills` | 掃描並列出全域／專案 Skills 與規範檔案 |
| `read_skill` | 依名稱或路徑讀取指定 `SKILL.md` 及附屬檔案 |

## 選用功能（預設皆關閉）

1. **要求回覆附上異動清單**：希望網頁 AI 每次改完檔案都在回覆結尾附上異動清單，可在 `.env` 設定 `MCP_REQUIRE_CHANGE_SUMMARY=1`。
2. **以 Windows UAC 授權執行系統管理員指令**：預設關閉。若偶爾需要系統管理員權限，可在 `.env` 設定 `MCP_ALLOW_GUI_SUDO=1`。啟用後會開放 `run_admin_command` 工具：執行前先在桌面跳出**顯示完整指令的確認視窗**（預設按鈕為「否」），按「是」後再由 **Windows 原生 UAC** 授權，授權過程完全不經過 AI；磁碟格式化、刪除根目錄等紅線指令仍一律攔截。

## 安全防護（`safety.py`）

- **提權攔截**：`sudo`、`gsudo`、`runas`、`Start-Process -Verb RunAs`。
- **破壞性指令攔截**：`diskpart`、`format C:`、`Format-Volume`、`Clear-Disk`、`bcdedit`、`cipher /w`、`vssadmin delete`、`shutdown`、`Restart-Computer`、修改 HKLM／HKCR 登錄機碼、停用 Defender、`iwr ... | iex` 等遠端腳本直接執行、對系統資料夾 `takeown`／`icacls`。
- **遞迴／強制刪除保護**（`Remove-Item -Recurse/-Force`、`rm -rf`、`rd /s`、`del /s /q` 等）：禁止刪除任何磁碟根目錄、`C:\Windows`（含 `System32`）、`C:\Program Files`、`C:\Program Files (x86)`、`C:\ProgramData`、`C:\Users`、使用者家目錄及其常用子資料夾（桌面、文件、下載、AppData、`.gemini`、`.ssh`）、預設工作區根目錄；並禁止在上述關鍵資料夾內執行 `Remove-Item -Recurse .` 或 `rm -rf *`。支援 `%USERPROFILE%`、`$env:USERPROFILE`、`~`、萬用字元 `\*` 等寫法展開比對。
- **寫入保護**：禁止寫入 `C:\Windows`、`C:\Program Files`、`C:\Program Files (x86)`、`C:\ProgramData`、`Recovery`／`Boot`／`EFI`，以及直接寫入任何磁碟根目錄（例如 `C:\a.txt`）。
- 所有路徑比對皆採 **Windows 大小寫不敏感**方式（`C:\WINDOWS\system32` 與 `c:\windows\System32` 視為相同）。

> 黑名單為最後一道防線而非完整沙箱，仍建議只在個人開發機使用，並以 Git 管理專案。

## 安全提醒

- 本工具定位為**個人開發機隨開隨用**：工作完成後請按 `Ctrl + C` 或直接關閉視窗，隧道與本機服務會立即結束。
- 請勿外流 `.mcp_secret`、`last_mcp_url.txt` 或正在使用中的 `trycloudflare.com` 網址；如需更換金鑰，請執行：
  ```powershell
  .\.venv\Scripts\python.exe server.py --rotate-secret
  ```
- 建議專案一律使用 Git 版本控制，方便隨時檢視或還原 AI 的修改。

## 授權

[MIT](./LICENSE)
