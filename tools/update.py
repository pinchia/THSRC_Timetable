# -*- coding: utf-8 -*-
"""
高鐵時刻表自動更新（GitHub Actions 每日台灣時間 06:00 執行；也可本機手動執行：python tools/update.py）
流程：抓取高鐵「時刻表與票價查詢」頁面 → 下載所有時刻表 PDF → 比對 SHA-256
  - PDF 與上次相同：沿用既有資料，不重新擷取
  - PDF 有變動或新增：重新擷取並驗證
  - 全部成功：時刻表內容有變才覆寫 hsr-site/timetables.json；status.json 記錄確認時間
  - 任一步驟失敗：不動 timetables.json，只在 status.json 記錄失敗，網頁會提示資料可能不是最新
"""
import io, json, os, re, sys, html, hashlib, datetime as dt, urllib.request, traceback
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pdfplumber
from pdf2json import ST, WK, parse_holiday, parse_regular, date_opts

PAGE = 'https://www.thsrc.com.tw/ArticleContent/a3b630bb-1066-4352-a1ef-58c7b4e8ef7c'
BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
TT_PATH = os.path.join(BASE, 'hsr-site', 'timetables.json')
ST_PATH = os.path.join(BASE, 'hsr-site', 'status.json')
CACHE_PATH = os.path.join(BASE, 'data', 'pdf-cache.json')   # 不會部署到網站
TW = dt.timezone(dt.timedelta(hours=8))
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36'}

def now_tw(): return dt.datetime.now(TW)
def get(url, timeout=60):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r: return r.read()
def load(path, default):
    try: return json.load(open(path, encoding='utf-8'))
    except Exception: return default
def save(path, obj, compact=False):
    os.makedirs(os.path.dirname(path), exist_ok=True); tmp = path + '.tmp'
    json.dump(obj, open(tmp, 'w', encoding='utf-8'), ensure_ascii=False, **({'separators': (',', ':')} if compact else {'indent': 1}))
    os.replace(tmp, path)

def find_links(page_html):
    out, seen = [], set()
    for m in re.finditer(r'<a[^>]+href="([^"]*Attachment/Download[^"]*)"[^>]*>(.*?)</a>', page_html, re.S):
        url = html.unescape(m.group(1)); title = html.unescape(re.sub(r'\s+', ' ', re.sub('<[^>]+>', '', m.group(2))).strip())
        if '時刻表' not in title: continue
        if url.startswith('/'): url = 'https://www.thsrc.com.tw' + url
        if url in seen: continue
        seen.add(url); out.append((title, url))
    return out

def to_date(s):
    y, m, d = map(int, s.strip().split('/')); return dt.date(y, m, d)

def convert(title, pdf_bytes):
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as p: text = p.pages[0].extract_text() or ''
    period = re.search(r'適用期間[:：]\s*([0-9/~～,，、\s]+)', text)
    if period:  # 疏運/假期時刻表
        keys = []
        for part in re.split(r'[,，、]', period.group(1)):
            if not part.strip(): continue
            ab = re.split(r'[~～]', part); a, b = to_date(ab[0]), to_date(ab[-1])
            while a <= b: keys.append(a.isoformat()); a += dt.timedelta(1)
        keys = sorted(set(keys)); start, end = keys[0], keys[-1]
        sy, ey = int(start[:4]), int(end[:4])
        trains = parse_holiday(io.BytesIO(pdf_bytes), lambda m: sy if (m == 12 and sy != ey) else ey)
        return {'id': f'holiday-{start}-{end}', 'name': title, 'start': start, 'end': end,
                'dayOptions': date_opts(keys), 'trains': trains}
    m = re.search(r'(\d{4}/\d{1,2}/\d{1,2})\s*起\s*適用', text + ' ' + title)
    if not m: raise ValueError(f'「{title}」找不到適用日期')
    start = to_date(m.group(1)).isoformat()
    return {'id': f'regular-{start}', 'name': title, 'start': start, 'end': None,
            'dayOptions': [{'key': k, 'label': '星期' + l} for k, l in zip(WK, '一二三四五六日')],
            'trains': parse_regular(io.BytesIO(pdf_bytes))}

def validate(tt):
    keys = {o['key'] for o in tt['dayOptions']}
    for d in 'SN':
        n = sum(t['dir'] == d for t in tt['trains'])
        if n < 20: raise ValueError(f'「{tt["name"]}」{"南下" if d == "S" else "北上"}僅 {n} 班，疑似解析失敗')
    for t in tt['trains']:
        if len(t['t']) != len(ST) or sum(x is not None for x in t['t']) < 2: raise ValueError(f'「{tt["name"]}」車次 {t["no"]} 停靠資料異常')
        if any(x and not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', x) for x in t['t']): raise ValueError(f'「{tt["name"]}」車次 {t["no"]} 時間格式異常')
        if t['days'] and not set(t['days']) <= keys: raise ValueError(f'「{tt["name"]}」車次 {t["no"]} 行駛日不在適用期間內')

def main():
    now = now_tw(); stamp = now.isoformat(timespec='seconds'); today = now.date().isoformat()
    status = load(ST_PATH, {}); old_db = load(TT_PATH, {}); cache = load(CACHE_PATH, {})
    old_tts = {t['id']: t for t in old_db.get('timetables', [])}
    try:
        links = find_links(get(PAGE).decode('utf-8', 'ignore'))
        if not links: raise ValueError('頁面上找不到任何時刻表 PDF 連結')
        tts, new_cache, parsed, reused = [], {}, [], []
        for title, url in links:
            pdf = get(url); h = hashlib.sha256(pdf).hexdigest(); c = cache.get(url)
            if c and c.get('sha256') == h and c.get('title') == title and c.get('id') in old_tts:
                tt = old_tts[c['id']]; reused.append(title)          # PDF 沒變，沿用
            else:
                tt = convert(title, pdf); validate(tt); parsed.append(title)  # PDF 有變，重新擷取
            new_cache[url] = {'title': title, 'sha256': h, 'id': tt['id']}
            if tt['end'] and tt['end'] < today: continue                # 已過期不收錄
            tts.append(tt)
        if not tts: raise ValueError('沒有任何有效的時刻表')
        ids = [t['id'] for t in tts]
        if len(ids) != len(set(ids)): raise ValueError('時刻表適用期間重複，請人工確認')
        tts.sort(key=lambda x: x['start'])
        changed = tts != old_db.get('timetables')
        if changed:
            save(TT_PATH, {'version': 1, 'stations': ST, 'generatedAt': stamp, 'timetables': tts}, compact=True)
        save(CACHE_PATH, new_cache)
        status = {'ok': True, 'lastAttempt': stamp, 'lastSuccess': stamp,
                  'dataChangedAt': stamp if changed else status.get('dataChangedAt') or old_db.get('generatedAt') or stamp,
                  'message': '', 'timetables': [t['name'] for t in tts]}
        print('重新擷取：' + ('、'.join(parsed) or '無') + '｜沿用：' + ('、'.join(reused) or '無') + '｜時刻表內容' + ('有變更' if changed else '無變更'))
    except Exception as e:
        traceback.print_exc()
        status.update({'ok': False, 'lastAttempt': stamp, 'message': str(e)[:300]})
        print('更新失敗，保留原資料：', e)
    save(ST_PATH, status)

if __name__ == '__main__': main()
