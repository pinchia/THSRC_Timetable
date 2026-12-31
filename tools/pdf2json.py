# -*- coding: utf-8 -*-
"""
高鐵時刻表 PDF → timetables.json 手動轉換工具（自動更新請用 update.py）
需求：pip install pdfplumber

疏運/假期時刻表：
  python pdf2json.py holiday 檔案.pdf --id 2027-cny-holiday --name "春節疏運放假日" \
      --start 2027-02-04 --end 2027-02-10 [--dates 2027-02-02,2027-02-03,2027-02-11] --json ../hsr-site/timetables.json
一般時刻表：
  python pdf2json.py regular 檔案.pdf --id 2026-02-02-regular --name "一般時刻表" --start 2026-02-02 --json ../hsr-site/timetables.json
"""
import pdfplumber, json, re, argparse, datetime as dt, os
ST = ['南港','台北','板橋','桃園','新竹','苗栗','台中','彰化','雲林','嘉義','台南','左營']
WK = ['w1','w2','w3','w4','w5','w6','w7']
def clean(s): return (s or '').replace('\n','').replace(' ','')
def tm(s):
    s = clean(s); return s if re.fullmatch(r'\d\d:\d\d', s) else None
def exp_dates(s, year_of):
    out = []
    for part in re.split(r'[,，、]', clean(s)):
        if not part: continue
        rng = re.split(r'[~\-～]', part)
        d1 = rng[0]; d2 = rng[1] if len(rng) > 1 else rng[0]
        m1, a = map(int, d1.split('/'))
        m2, b = map(int, d2.split('/')) if '/' in d2 else (m1, int(d2))
        x = dt.date(year_of(m1), m1, a); y = dt.date(year_of(m2), m2, b)
        while x <= y: out.append(x.isoformat()); x += dt.timedelta(1)
    return out
def parse_holiday(f, year_of):
    trains = []
    with pdfplumber.open(f) as p:
        for pg in p.pages:
            for t in pg.extract_tables():
                hdr = None
                for r in t:
                    c = [clean(x) for x in r]
                    if c and c[0] == '車次': hdr = c; continue
                    if hdr is None or not re.fullmatch(r'\d{3,4}', c[0]): continue
                    names = hdr[2:]; times = {n: tm(v) for n, v in zip(names, c[2:])}
                    trains.append({'no': c[0], 'dir': 'S' if names[0] == '南港' else 'N',
                                   'days': exp_dates(c[1], year_of) if c[1] else None,
                                   't': [times.get(s) for s in ST]})
    return trains
def parse_regular(f):
    trains = []
    with pdfplumber.open(f) as p:
        for pg in p.pages:
            for t in pg.extract_tables():
                hdr = None
                for r in t:
                    c = [clean(x) for x in r]
                    if c and c[0].startswith('車次'):
                        hdr = [re.sub(r'[A-Za-z.]', '', x) for x in c]; continue
                    if hdr is None or not re.fullmatch(r'\d{3,4}', c[0]): continue
                    days = [WK[i] for i, x in enumerate(c[1:8]) if x]
                    names = hdr[8:]; times = {n: tm(v) for n, v in zip(names, c[8:])}
                    trains.append({'no': c[0], 'dir': 'S' if names[0] in ('南港','台北') else 'N',
                                   'days': days or None, 't': [times.get(s) for s in ST]})
    return trains
def date_opts(keys):
    W = '一二三四五六日'; o = []
    for k in keys:
        x = dt.date.fromisoformat(k); o.append({'key': k, 'label': f'{x.month}/{x.day}（{W[x.weekday()]}）'})
    return o
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('kind', choices=['holiday','regular']); ap.add_argument('pdf')
    ap.add_argument('--id', required=True); ap.add_argument('--name', required=True)
    ap.add_argument('--start', required=True); ap.add_argument('--end')
    ap.add_argument('--dates'); ap.add_argument('--json', default='timetables.json')
    a = ap.parse_args()
    if a.kind == 'regular':
        trains = parse_regular(a.pdf); opts = [{'key': k, 'label': '星期' + l} for k, l in zip(WK, '一二三四五六日')]
    else:
        if not a.end: ap.error('holiday 需要 --end')
        sy, ey = int(a.start[:4]), int(a.end[:4])
        trains = parse_holiday(a.pdf, lambda m: sy if (m == 12 and sy != ey) else ey)
        if a.dates: keys = [d.strip() for d in a.dates.split(',')]
        else:
            keys, x, y = [], dt.date.fromisoformat(a.start), dt.date.fromisoformat(a.end)
            while x <= y: keys.append(x.isoformat()); x += dt.timedelta(1)
        opts = date_opts(keys)
    db = json.load(open(a.json, encoding='utf-8')) if os.path.exists(a.json) else {'version': 1, 'stations': ST, 'timetables': []}
    db['timetables'] = [t for t in db['timetables'] if t['id'] != a.id]
    db['timetables'].append({'id': a.id, 'name': a.name, 'start': a.start, 'end': a.end, 'dayOptions': opts, 'trains': trains})
    json.dump(db, open(a.json, 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
    print(f'{a.id}: 南下 {sum(t["dir"]=="S" for t in trains)} 班、北上 {sum(t["dir"]=="N" for t in trains)} 班')
if __name__ == '__main__': main()
