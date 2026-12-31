# 高鐵班次查詢

- `hsr-site/`：網站（Cloudflare Pages 的輸出目錄）
  - `index.html` 網頁　`config.json` 版面與預設設定　`timetables.json` 時刻表資料（自動產生）　`status.json` 更新狀態（自動產生）
- `tools/update.py`：自動抓取高鐵官網時刻表 PDF 並轉檔（GitHub Actions 每日台灣時間 06:00 執行）
- `tools/pdf2json.py`：手動轉檔工具
- `.github/workflows/update-timetables.yml`：排程設定

Cloudflare Pages 設定：Framework preset = None，Build command 留空，Build output directory = `hsr-site`
