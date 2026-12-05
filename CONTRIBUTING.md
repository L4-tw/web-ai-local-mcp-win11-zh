# 參與貢獻指南（Contributing）

歡迎提交改進建議、錯誤回報與 Pull Request。

## 開發環境設定（Windows 11）

```powershell
git clone https://github.com/c112147133-sudo/web-ai-local-mcp-win11-zh.git
cd web-ai-local-mcp-win11-zh
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

## 開發規範

- 保持伺服器輕量，盡量減少額外第三方套件相依。
- 嚴禁在程式碼或文件中寫死個人路徑、使用者名稱、本機私有 Port 設定或金鑰。
- `start.bat` 必須維持純英文 ASCII（不可包含任何中文或非 ASCII 字元），避免 Windows `cmd.exe` 解析錯誤；所有中文介面與提示文字交由 Python 輸出。
- 提交 PR 前請確認所有 Python 檔案語法正確，且 `start.bat` 無非 ASCII 字元：
  ```powershell
  .\.venv\Scripts\python.exe -m py_compile server.py safety.py skills_scanner.py activity_monitor.py win_compat.py launcher.py
  ```
- 任何新增且會暴露本機紀錄或診斷資訊的 HTTP 路由，都必須強制通過 `is_local_only_request(request)` 檢查。
