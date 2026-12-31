# 高鐵班次查詢

查詢台灣高鐵各區段班次與「兩階段停留轉乘組合」的靜態網站。
時刻表每日由 GitHub Actions 自動從高鐵官網抓取、解析、驗算，更新後由 Cloudflare Pages 自動部署。

---

## 一、架構總覽

```
每日台灣時間 06:00
GitHub Actions ──► 高鐵官網：下載時刻表 PDF
      │
      ├─ SHA-256 比對：PDF 沒變 → 沿用舊資料
      ├─ PDF 有變 → pdfplumber 解析 → 程式檢查
      ├─（選用）Cloudflare Workers AI 讀圖驗算／修復
      │
      ├─ 成功 → 更新 hsr-site/timetables.json、status.json → commit 到 GitHub
      └─ soft-fail／失敗 → 自動開 GitHub Issue（寄信通知）
                                   │
GitHub repo 有新 commit ──► Cloudflare Pages 自動重新部署網站
                                   │
                         使用者瀏覽（純靜態網頁，不耗用 Workers 額度）
```

| 服務 | 用途 | 費用 |
|---|---|---|
| GitHub | 存放程式與資料、每日排程、Issue 通知 | 免費 |
| Cloudflare Pages | 網站託管 | 免費（靜態檔案請求不限次數） |
| Cloudflare Workers AI | AI 驗算與修復（選用） | 免費額度每日 10,000 Neurons |

---

## 二、檔案說明

| 路徑 | 說明 | 是否需手動修改 |
|---|---|---|
| `hsr-site/index.html` | 網頁本體 | 否 |
| `hsr-site/config.json` | 版面與預設值設定（見第七節） | 可依需求調整 |
| `hsr-site/timetables.json` | 時刻表資料 | 否（自動產生） |
| `hsr-site/status.json` | 更新狀態，網頁用來顯示最後更新時間與警示 | 否（自動產生） |
| `data/pdf-cache.json` | 各 PDF 的 SHA-256 紀錄 | 否（自動產生，不部署） |
| `data/report.md` | soft-fail／失敗報告，正常時自動刪除 | 否（自動產生） |
| `tools/update.py` | 每日更新主程式 | 版面大改時可能需調整 |
| `tools/pdf2json.py` | PDF 解析核心，也可手動轉檔 | 版面大改時可能需調整 |
| `tools/ai_check.py` | 呼叫 Cloudflare Workers AI | 否 |
| `.github/workflows/update-timetables.yml` | 排程設定 | 否 |

---

## 三、設定步驟：GitHub

### 1. 建立 repo 並上傳檔案
1. 登入 GitHub，右上角 **＋ → New repository**。
2. 輸入名稱（例如 `hsr-query`），Public 或 Private 皆可，按 **Create repository**。
3. 在新 repo 頁面點 **uploading an existing file**，把本專案**所有檔案與資料夾**拖進去，按 **Commit changes**。
   - ⚠️ `.github` 是隱藏資料夾，Windows／macOS 預設可能看不到。若拖曳後 repo 裡沒有 `.github/workflows/update-timetables.yml`，請改用：**Add file → Create new file**，檔名輸入 `.github/workflows/update-timetables.yml`，再貼上檔案內容後 Commit。
4. 確認 repo 根目錄有：`README.md`、`hsr-site/`、`tools/`、`data/`、`.github/`。

### 2. 開啟 Actions 寫入權限
1. repo 頁面 → **Settings → Actions → General**。
2. 最下方 **Workflow permissions** 選 **Read and write permissions**，按 **Save**。
   （排程需要把更新後的資料 commit 回 repo，並開 Issue 通知。）

### 3. 確認會收到通知信
1. 右上角頭像 → **Settings → Notifications**。
2. 確認 **Email** 已勾選，且 **Watching** 包含「Issues」相關通知。
3. 回到 repo 頁面，右上角 **Watch** 建議設為 **All Activity**（自己建立的 repo 預設已關注）。

---

## 四、設定步驟：Cloudflare Workers AI（選用，建議設定）

未設定時，系統會自動略過 AI 驗算，其餘功能照常運作。

### 1. 取得 Account ID 與 API Token
1. 登入 Cloudflare 後台 → 左側 **AI → Workers AI**。
2. 點 **Use REST API**。
3. **Get Account ID**：複製 Account ID。
4. **Create a Workers AI API Token**：檢查預填內容後按 **Create API Token**，複製 Token。
   - ⚠️ Token 只會顯示一次，請立即複製。
   - 若自行建立 Token，權限需包含 **Workers AI – Read** 與 **Workers AI – Edit**。

### 2. 存入 GitHub Secrets
1. GitHub repo → **Settings → Secrets and variables → Actions**。
2. **New repository secret**，依序新增：

| Name | Secret |
|---|---|
| `CF_ACCOUNT_ID` | 剛才複製的 Account ID |
| `CF_API_TOKEN` | 剛才複製的 API Token |

### 3.（選用）調整 AI 參數
如需調整，可在同一頁 **Variables** 分頁新增，並在 workflow 的 `env:` 中加入對應變數：

| 變數 | 預設值 | 說明 |
|---|---|---|
| `CF_AI_MODEL` | `@cf/meta/llama-4-scout-17b-16e-instruct` | 使用的視覺模型 |
| `AI_MAX_CALLS` | `30` | 每次執行 AI 呼叫上限 |
| `AI_SAMPLE` | `6` | 每份新 PDF 抽樣驗算的車次數 |

---

## 五、設定步驟：Cloudflare Pages

### 1. 建立 Pages 專案並連結 GitHub
1. Cloudflare 後台 → **Workers & Pages → Create application**。
2. 頁面最下方找到 **Looking to deploy Pages? Get started**，點 **Get started**。
   （部分介面直接有 **Pages** 分頁，點選即可。）
3. 選 **Import an existing Git repository（Connect to Git）**。
4. 第一次使用需授權 Cloudflare 存取 GitHub，可只授權這個 repo。
5. 選擇剛建立的 repo，按 **Begin setup**。

### 2. 建置設定
| 欄位 | 填寫 |
|---|---|
| Project name | 自訂（會成為網址 `xxx.pages.dev`） |
| Production branch | `main`（或你的預設分支） |
| Framework preset | **None** |
| Build command | **留空** |
| Build output directory | **`hsr-site`** |

按 **Save and Deploy**，約 1 分鐘後即可用 `https://專案名稱.pages.dev` 開啟。

> 注意：先前若用「直接上傳」建立過 Pages 專案，無法改為連結 Git。想沿用相同網址名稱，需先刪除舊專案再建立。

### 3.（選用）限制瀏覽者
專案 **Settings → General → Access policy** 可啟用 Cloudflare Access，只允許指定 Email 登入瀏覽。

---

## 六、第一次執行與驗證

1. GitHub repo → **Actions** 分頁。若看到提示，點 **I understand my workflows, go ahead and enable them**。
2. 左側點 **更新高鐵時刻表** → 右側 **Run workflow** → **Run workflow**。
3. 等待執行完成（約 1～3 分鐘），點進去查看「抓取、解析、驗算時刻表」步驟的紀錄：
   - 最後一行 `結果： ok` → 正常
   - `結果： warn` → 已更新但需人工確認，會自動開 Issue
   - `結果： fail` → 未更新，會開 Issue 且工作顯示紅色
4. 若有新 commit，Cloudflare Pages 會自動部署；到 Pages 專案的 **Deployments** 確認狀態為 Success。
5. 開啟網站，確認時刻表選單下方顯示「最後確認：…」。

之後每天台灣時間 06:00 自動執行（GitHub 排程可能延遲數分鐘至數十分鐘）。

---

## 七、日常維護

### 收到 Issue 通知時
| Issue 標題 | 意義 | 建議處理 |
|---|---|---|
| ⚠️ 時刻表已更新但需人工確認 | soft-fail：資料已更新，但 AI 介入修正、或 AI 與解析結果不同 | 對照官網 PDF 核對 Issue 列出的車次；若是版面變動造成，修改 `tools/pdf2json.py` |
| ❌ 時刻表更新失敗 | 網站保留舊資料，並向使用者顯示「資料可能不是最新」 | 查看 Issue 中的失敗原因與執行紀錄連結 |

處理完畢後關閉 Issue 即可。

### 調整版面設定（`hsr-site/config.json`）
直接在 GitHub 網頁上編輯檔案 → Commit，Pages 會自動重新部署。

| 設定 | 說明 |
|---|---|
| `defaultTimetable` | `"auto"`＝依瀏覽當天自動選擇；也可填時刻表 id 固定預設 |
| `segment.default` / `segment.presets` | 單區段預設起訖站／快速選項（只需填南下方向，北上自動反轉） |
| `route.default` / `route.presets` | 轉乘預設路線／快速選項 |
| `route.layoverOptions` | 轉乘站停留時間下拉選項 |
| `route.defaultLayover` | 預設停留分鐘數 |
| `route.otherDefaultHours` / `otherMaxHours` | 「其它」選項預設時數與上限 |
| `defaultDepartAfter` | 預設「出發不早於」時間 |
| `fastestToleranceSegment` / `fastestToleranceRoute` | 標示「最快」的容許分鐘差 |
| `staleAfterHours` | 超過幾小時未確認即顯示警示 |

⚠️ 編輯 JSON 時請保留引號、逗號與括號，格式錯誤會使整份設定失效（網頁會改用內建預設值）。

### 手動重新擷取全部 PDF
刪除 `data/pdf-cache.json` 後，手動 **Run workflow** 一次。

### 本機手動執行（選用）
```bash
pip install pdfplumber
# 如需 AI：先設定環境變數 CF_ACCOUNT_ID、CF_API_TOKEN
python tools/update.py
```

---

## 八、常見問題

| 狀況 | 可能原因與處理 |
|---|---|
| Actions 失敗：`Permission denied` 或 `403` | 未開啟第三節第 2 步的 Read and write 權限 |
| Actions 沒有自動執行 | repo 超過 60 天無活動時 GitHub 會暫停排程，到 Actions 頁面重新啟用 |
| 網站顯示「無法載入資料」 | Pages 的 Build output directory 不是 `hsr-site`，或用本機直接開啟 `index.html` |
| 網站一直顯示「最近一次自動更新失敗」 | 查看最新的 Issue；常見為官網暫時無法連線或版面變動 |
| AI 驗算未執行 | 未設定 `CF_ACCOUNT_ID`／`CF_API_TOKEN`，或已達每日免費額度（UTC 00:00 重置） |
| 沒收到通知信 | 檢查第三節第 3 步的通知設定，以及垃圾郵件匣 |
