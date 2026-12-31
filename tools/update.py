# -*- coding: utf-8 -*-
"""
高鐵時刻表自動更新（GitHub Actions 每日台灣時間 06:00 執行；本機：python tools/update.py）

1. 抓取官網頁面 → 下載所有時刻表 PDF → 比對 SHA-256，未變動的 PDF 沿用既有資料
2. 變動的 PDF：pdfplumber 解析 → 程式檢查（結構、時間遞增、與 PDF 文字層交叉比對）
3. 有設定 Cloudflare Workers AI 時：
   - 抽樣 + 可疑車次交給視覺模型讀圖驗算；AI 與解析不同時，單獨重讀一次確認；第一輪讀不到的車次也單獨重讀一次
   - 程式檢查認為有問題、且 AI 讀值通過檢查 → 採用 AI 讀值（自動修正，soft-fail）
   - 程式檢查無異常、但 AI 兩次讀值一致且與解析不同 → 保留解析結果，列為警告（soft-fail）
   - AI 兩次讀值不一致 → 視為 AI 誤讀，只記錄不警告
   - pdfplumber 完全解析失敗 → 改由 AI 整表擷取，通過檢查才採用（soft-fail）
4. 結果分三級：ok／warn（soft-fail）／fail（不更新，保留舊資料）；warn、fail 寫出 data/report.md 由 workflow 開 Issue
"""
import io, json, os, re, sys, html, hashlib, random, datetime as dt, urllib.request, traceback
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pdfplumber
from pdf2json import ST, WK, parse_holiday, parse_regular, date_opts, exp_dates
import ai_check as ai

PAGE = 'https://www.thsrc.com.tw/ArticleContent/a3b630bb-1066-4352-a1ef-58c7b4e8ef7c'
BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
TT_PATH = os.path.join(BASE, 'hsr-site', 'timetables.json')
ST_PATH = os.path.join(BASE, 'hsr-site', 'status.json')
CACHE_PATH = os.path.join(BASE, 'data', 'pdf-cache.json')
REPORT_PATH = os.path.join(BASE, 'data', 'report.md')
TW = dt.timezone(dt.timedelta(hours=8))
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36'}
SAMPLE_N = int(os.environ.get('AI_SAMPLE', '').strip() or '6')
BATCH = 6

def note(notes, level, msg, kind=''): notes.append((level, msg, kind))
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
def meta(title, pdf):
    with pdfplumber.open(io.BytesIO(pdf)) as p: text = p.pages[0].extract_text() or ''
    period = re.search(r'適用期間[:：]\s*([0-9/~～,，、\s]+)', text)
    if period:
        keys = []
        for part in re.split(r'[,，、]', period.group(1)):
            if not part.strip(): continue
            ab = re.split(r'[~～]', part); a, b = to_date(ab[0]), to_date(ab[-1])
            while a <= b: keys.append(a.isoformat()); a += dt.timedelta(1)
        keys = sorted(set(keys)); start, end = keys[0], keys[-1]; sy, ey = int(start[:4]), int(end[:4])
        return {'kind': 'holiday', 'year_of': (lambda m: sy if (m == 12 and sy != ey) else ey),
                'tt': {'id': f'holiday-{start}-{end}', 'name': title, 'start': start, 'end': end, 'dayOptions': date_opts(keys)}}
    m = re.search(r'(\d{4}/\d{1,2}/\d{1,2})\s*起\s*適用', text + ' ' + title)
    if not m: raise ValueError(f'「{title}」找不到適用日期')
    start = to_date(m.group(1)).isoformat()
    return {'kind': 'regular', 'year_of': None,
            'tt': {'id': f'regular-{start}', 'name': title, 'start': start, 'end': None,
                   'dayOptions': [{'key': k, 'label': '星期' + l} for k, l in zip(WK, '一二三四五六日')]}}

def mins(t):
    h, m = map(int, t.split(':')); v = h * 60 + m; return v + 1440 if v < 240 else v
def row_problem(t, d):
    if not t or len(t) != len(ST): return '欄位數錯誤'
    seq = [x for x in (t if d == 'S' else t[::-1]) if x]
    if len(seq) < 2: return '停靠站少於 2 站'
    if any(not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', x) for x in seq): return '時間格式錯誤'
    v = [mins(x) for x in seq]
    if any(b < a for a, b in zip(v, v[1:])): return '時間未依行車方向遞增'
    if v[-1] - v[0] > 240: return '全程超過 4 小時'
    return None
def structural(tt):
    keys = {o['key'] for o in tt['dayOptions']}
    for d in 'SN':
        n = sum(t['dir'] == d for t in tt['trains'])
        if n < 20: raise ValueError(f'{"南下" if d == "S" else "北上"}僅 {n} 班，疑似解析失敗')
    nos = [t['no'] for t in tt['trains']]
    if len(nos) != len(set(nos)): raise ValueError('車次重複')
    for t in tt['trains']:
        if t['days'] and not set(t['days']) <= keys: raise ValueError(f'車次 {t["no"]} 行駛日不在適用期間內')
def text_mismatch(pdf, trains):
    cnt = {}
    with pdfplumber.open(io.BytesIO(pdf)) as p:
        for pg in p.pages:
            for line in (pg.extract_text() or '').split('\n'):
                m = re.match(r'^(\d{3,4})\s', line)
                if m: cnt[m.group(1)] = len(re.findall(r'\b\d\d:\d\d\b', line))
    hit = [t for t in trains if t['no'] in cnt]
    if len(hit) < 0.8 * len(trains): return set()
    return {t['no'] for t in hit if cnt[t['no']] != sum(x is not None for x in t['t'])}

def diff_txt(a, b):
    """列出兩組時間不同的車站：站名 解析值→AI值"""
    return '、'.join(f'{ST[i]} {a[i] or "—"}→{b[i] or "—"}' for i in range(len(ST)) if a[i] != b[i])

def ai_verify(title, pdf, h, tt, bad, mism, notes):
    """回傳 (fixed, unresolved)；過程中寫入 notes。
    原則：PDF 文字層為第一手資料。解析結果已通過程式檢查且與文字層一致時，
    AI 讀圖的單一分歧只記錄、不寄信；僅在多數抽樣都出現分歧（疑似版面改變）時才警告。"""
    suspicious = set(bad) | mism; unresolved = set(suspicious)
    byno = {t['no']: t for t in tt['trains']}
    imgs = ai.table_images(pdf)
    on_img = set().union(*(x['nos'] for x in imgs)) if imgs else set()
    normal = sorted(no for no in byno if no not in suspicious and no in on_img)
    sample = set(random.Random(h).sample(normal, min(SAMPLE_N, len(normal))))
    targets = suspicious | sample
    def usable(v): return bool(v) and sum(1 for x in v if x) >= 2      # 少於 2 個時間 = AI 沒找到該列
    def img_of(no): return next((x for x in imgs if no in x['nos']), None)
    first, errors, why = {}, [], {}
    for img in imgs:
        want = sorted(targets & img['nos'])
        for i in range(0, len(want), BATCH):
            batch = set(want[i:i + BATCH])
            try:
                first.update({k: v for k, v in ai.read_rows(img, batch).items() if usable(v)})
                why.update(getattr(ai, 'last_issues', {}))
            except ai.AIConfigError: raise
            except Exception as e:
                errors.append(str(e)[:120]); why.update({n: f'整批回覆無法解析：{str(e)[:60]}' for n in batch})
    # 第一輪讀不到的車次：單獨重讀一次
    recovered = []
    for no in sorted(targets - set(first)):
        try:
            v = ai.read_rows(img_of(no), {no}).get(no)
            if usable(v): first[no] = v; recovered.append(no); why.pop(no, None)
            else: why[no] = getattr(ai, 'last_issues', {}).get(no) or why.get(no) or '原因不明'
        except ai.AIConfigError: raise
        except Exception as e: why[no] = f'回覆無法解析：{str(e)[:60]}'
    missing = targets - set(first)
    differ = [no for no, at in first.items() if at != byno[no]['t']]
    second = {}
    for no in differ:
        try:
            v = ai.read_rows(img_of(no), {no}).get(no)
            if usable(v): second[no] = v
        except ai.AIConfigError: raise
        except Exception as e: errors.append(str(e)[:120])
    fixed, consistent, noise = [], [], []
    for no, at in first.items():
        tr = byno[no]
        if at == tr['t']:
            if no in mism and no not in bad: unresolved.discard(no)
            continue
        again = second.get(no)
        if again is None or again == tr['t'] or again != at: noise.append(no); continue
        if no in suspicious:
            if row_problem(at, tr['dir']) is None:
                d = diff_txt(tr['t'], at); tr['t'] = at
                fixed.append(f'{no}（{d}）'); unresolved.discard(no)
        else:
            consistent.append((no, diff_txt(tr['t'], at), row_problem(at, tr['dir']) is None))
    checked_sample = len(sample & set(first))
    note(notes, 'info', f'「{title}」AI 驗算 {len(first)} 班（抽樣 {checked_sample}、可疑 {len(suspicious & set(first))}），AI 呼叫累計 {ai.calls} 次')
    if recovered: note(notes, 'info', f'「{title}」第一輪未讀到、單獨重讀後讀到：{"、".join(recovered)}')
    if missing: note(notes, 'info', f'「{title}」AI 重讀後仍未能讀到（略過）：' + '；'.join(f'{no}（{why.get(no, "原因不明")}）' for no in sorted(missing)))
    if noise: note(notes, 'info', f'「{title}」AI 讀值前後不一致或重讀後與解析相符，視為 AI 誤讀：{"、".join(sorted(noise))}')
    if errors: note(notes, 'info', f'「{title}」部分 AI 回覆無法解析（已略過）：{len(errors)} 次，例如：{errors[0]}')
    if consistent:
        detail = '；'.join(f'{no}（{d}）' for no, d, _ in consistent)
        credible = [c for c in consistent if c[2]]
        if checked_sample >= 3 and len(credible) * 2 > checked_sample:
            note(notes, 'warn', f'「{title}」多數抽樣車次的 AI 讀值與解析不同，可能是 PDF 版面改變導致解析錯位（保留解析結果，請對照官網 PDF 核對；格式：站名 解析值→AI值）：{detail}', 'ai')
        else:
            note(notes, 'info', f'「{title}」少數車次 AI 讀值與解析不同，但解析結果已通過程式檢查並與 PDF 文字層一致，判定為 AI 讀圖誤差：{detail}')
    if suspicious and not (suspicious & set(first)): note(notes, 'warn', f'「{title}」有可疑車次但 AI 未能讀取：{"、".join(sorted(suspicious))}', 'parse')
    return fixed, unresolved

def process(title, pdf, h, notes):
    md = meta(title, pdf); tt = dict(md['tt'])
    try:
        tt['trains'] = parse_holiday(io.BytesIO(pdf), md['year_of']) if md['kind'] == 'holiday' else parse_regular(io.BytesIO(pdf))
        structural(tt)
    except Exception as e:
        note(notes, 'info', f'「{title}」pdfplumber 解析失敗：{e}', 'parse')
        return repair(title, pdf, md, notes)
    bad = {t['no']: p for t in tt['trains'] if (p := row_problem(t['t'], t['dir']))}
    mism = text_mismatch(pdf, tt['trains'])
    fixed, unresolved = [], set(bad) | mism
    if ai.enabled():
        try: fixed, unresolved = ai_verify(title, pdf, h, tt, bad, mism, notes)
        except ai.AIConfigError as e: note(notes, 'warn', f'AI 驗算未執行（設定問題，與時刻表內容無關）：{e}', 'aicfg')
        except Exception as e: note(notes, 'warn', f'「{title}」AI 驗算未完成：{e}', 'ai')
    else:
        note(notes, 'info', f'「{title}」未設定 Cloudflare Workers AI，略過 AI 驗算')
    if fixed:
        tt['aiFixed'] = sorted(f.split('（')[0] for f in fixed)
        note(notes, 'warn', f'「{title}」AI 自動修正（程式檢查發現異常，經 AI 兩次讀圖一致後修正）：' + '；'.join(fixed), 'parse')
    still_bad = {no: bad[no] for no in unresolved if no in bad}
    if still_bad:
        note(notes, 'info', f'「{title}」仍有無法修正的異常：' + '；'.join(f'{k} {v}' for k, v in sorted(still_bad.items())), 'parse')
        return repair(title, pdf, md, notes)
    if unresolved:
        note(notes, 'warn', f'「{title}」與 PDF 文字層比對不一致、未能確認：{"、".join(sorted(unresolved))}', 'parse')
    return tt

def repair(title, pdf, md, notes):
    if not ai.enabled(): raise ValueError(f'「{title}」解析失敗，且未設定 AI 無法自動修復')
    tt = dict(md['tt']); trains = []
    for img in ai.table_images(pdf):
        for r in ai.extract_all(img):
            t = r['t']; idx = [i for i, x in enumerate(t) if x]
            if len(idx) < 2: continue
            d = 'S' if mins(t[idx[0]]) <= mins(t[idx[-1]]) else 'N'
            raw = r['days_raw'].strip()
            if md['kind'] == 'holiday': days = exp_dates(raw, md['year_of']) if raw else None
            else: days = [WK['一二三四五六日'.index(c)] for c in '一二三四五六日' if c in raw] or None
            trains.append({'no': r['no'], 'dir': d, 'days': days, 't': t})
    tt['trains'] = trains; tt['source'] = 'ai'
    structural(tt)
    bad = [f'{t["no"]} {p}' for t in trains if (p := row_problem(t['t'], t['dir']))]
    if bad: raise ValueError(f'「{title}」AI 擷取結果仍有異常：' + '；'.join(bad[:10]))
    note(notes, 'warn', f'「{title}」pdfplumber 無法正確解析，已改用 AI 擷取全表（共 {len(trains)} 班），請盡快檢查解析程式', 'parse')
    return tt

def write_report(level, notes, stamp, err=None):
    if level == 'ok':
        if os.path.exists(REPORT_PATH): os.remove(REPORT_PATH)
        return
    head = '❌ 更新失敗（未更新資料，網站保留舊資料）' if level == 'fail' else '⚠️ 已更新，但有需要人工確認的地方（soft-fail）'
    lines = [f'## {head}', '', f'- 執行時間：{stamp}（台灣時間）']
    if err: lines.append(f'- 失敗原因：{err}')
    lines += ['', '### 紀錄'] + [f'- [{lv}] {msg}' for lv, msg, _ in notes]
    kinds = {k for lv, _, k in notes if lv != 'info' or k == 'parse'}
    tips = []
    if 'parse' in kinds: tips.append('請檢查 `tools/pdf2json.py` 的解析邏輯是否需要配合新版面調整。')
    if 'aicfg' in kinds: tips.append('請檢查 GitHub Secrets 的 `CF_ACCOUNT_ID`、`CF_API_TOKEN`，可到 Actions 執行「測試 AI 連線」確認。')
    if 'ai' in kinds: tips.append('AI 讀值可能有誤，請對照官網 PDF 核對列出的車次與車站；若確認解析正確，可直接關閉此 Issue。')
    if tips: lines += ['', '### 建議處理'] + [f'- {t}' for t in tips]
    os.makedirs(os.path.dirname(REPORT_PATH), exist_ok=True)
    open(REPORT_PATH, 'w', encoding='utf-8').write('\n'.join(lines))

def main():
    now = now_tw(); stamp = now.isoformat(timespec='seconds'); today = now.date().isoformat()
    status = load(ST_PATH, {}); old_db = load(TT_PATH, {}); cache = load(CACHE_PATH, {})
    old_tts = {t['id']: t for t in old_db.get('timetables', [])}
    notes = []
    try:
        links = find_links(get(PAGE).decode('utf-8', 'ignore'))
        if not links: raise ValueError('頁面上找不到任何時刻表 PDF 連結')
        tts, new_cache = [], {}
        for title, url in links:
            pdf = get(url); h = hashlib.sha256(pdf).hexdigest(); c = cache.get(url)
            if c and c.get('sha256') == h and c.get('title') == title and c.get('id') in old_tts:
                tt = old_tts[c['id']]; note(notes, 'info', f'「{title}」PDF 未變動，沿用')
            else:
                tt = process(title, pdf, h, notes); note(notes, 'info', f'「{title}」已重新擷取')
            new_cache[url] = {'title': title, 'sha256': h, 'id': tt['id']}
            if tt['end'] and tt['end'] < today: continue
            tts.append(tt)
        if not tts: raise ValueError('沒有任何有效的時刻表')
        ids = [t['id'] for t in tts]
        if len(ids) != len(set(ids)): raise ValueError('時刻表適用期間重複，請人工確認')
        tts.sort(key=lambda x: x['start'])
        changed = tts != old_db.get('timetables')
        if changed: save(TT_PATH, {'version': 1, 'stations': ST, 'generatedAt': stamp, 'timetables': tts}, compact=True)
        save(CACHE_PATH, new_cache)
        level = 'warn' if any(lv == 'warn' for lv, _, _ in notes) else 'ok'
        status = {'ok': True, 'level': level, 'lastAttempt': stamp, 'lastSuccess': stamp,
                  'dataChangedAt': stamp if changed else status.get('dataChangedAt') or old_db.get('generatedAt') or stamp,
                  'message': '', 'timetables': [t['name'] for t in tts]}
        write_report(level, notes, stamp)
    except Exception as e:
        traceback.print_exc()
        status.update({'ok': False, 'level': 'fail', 'lastAttempt': stamp, 'message': str(e)[:300]})
        write_report('fail', notes, stamp, str(e))
    for lv, msg, _ in notes: print(f'[{lv}] {msg}')
    print('結果：', status['level'], status.get('message', ''))
    save(ST_PATH, status)

if __name__ == '__main__': main()
