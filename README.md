# 高鐵班次查詢

- `hsr-site/`：網站（Cloudflare Pages 輸出目錄）
  - `index.html` 網頁｜`config.json` 版面與預設設定｜`timetables.json` 時刻表（自動產生）｜`status.json` 更新狀態（自動產生）
- `data/pdf-cache.json`：PDF 雜湊紀錄（自動產生，不部署）
- `tools/update.py`：自動抓取官網 PDF，雜湊有變才重新擷取（GitHub Actions 每日台灣時間 06:00）
- `tools/pdf2json.py`：手動轉檔工具
- `.github/workflows/update-timetables.yml`：排程設定

Cloudflare Pages：Framework preset = None，Build command 留空，Build output directory = `hsr-site`
