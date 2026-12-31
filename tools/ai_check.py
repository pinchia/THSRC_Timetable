# -*- coding: utf-8 -*-
"""
AI 輔助驗算與修復（Cloudflare Workers AI，視覺模型讀取 PDF 表格影像）
需設定環境變數 CF_ACCOUNT_ID、CF_API_TOKEN（GitHub Secrets）；未設定時自動略過 AI 步驟。
原則：AI 只當「第二意見」。只有在程式檢查也認為該車次有問題時，才採用 AI 的讀值修正。
讀表方式：請 AI 依「圖片上的欄位順序」回傳表頭與數值，再由程式對應到固定車站順序，
避免模型在北上（欄位順序相反）的表格中自行重排而出錯。
"""
import os, io, re, json, base64, urllib.request, urllib.error
import pdfplumber
from pdf2json import ST, clean

MODEL = os.environ.get('CF_AI_MODEL', '').strip() or '@cf/meta/llama-4-scout-17b-16e-instruct'
MAX_CALLS = int(os.environ.get('AI_MAX_CALLS', '').strip() or '40')
calls = 0
ALIAS = {'臺北': '台北', '臺中': '台中', '臺南': '台南'}
EN = {'nangang': '南港', 'taipei': '台北', 'banqiao': '板橋', 'taoyuan': '桃園', 'hsinchu': '新竹', 'miaoli': '苗栗',
      'taichung': '台中', 'changhua': '彰化', 'yunlin': '雲林', 'chiayi': '嘉義', 'tainan': '台南', 'zuoying': '左營'}

class AIConfigError(Exception):
    """帳號或金鑰設定錯誤（與時刻表內容無關）"""

def _cred():
    acc = (os.environ.get('CF_ACCOUNT_ID') or '').strip()
    tok = (os.environ.get('CF_API_TOKEN') or '').strip()
    if tok.lower().startswith('bearer '): tok = tok[7:].strip()
    return acc, tok

def enabled():
    acc, tok = _cred(); return bool(acc and tok)

def _post(path, body, timeout=180):
    acc, tok = _cred()
    if not re.fullmatch(r'[0-9a-fA-F]{32}', acc):
        raise AIConfigError('CF_ACCOUNT_ID 格式不正確（應為 32 碼英數字），請確認填的是 Account ID 而非其他 ID')
    url = f'https://api.cloudflare.com/client/v4/accounts/{acc}{path}'
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method='POST',
                                 headers={'Authorization': 'Bearer ' + tok, 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r: return json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode('utf-8', 'ignore')[:300]
        if e.code in (401, 403):
            raise AIConfigError(f'Cloudflare 驗證失敗（HTTP {e.code}）：請確認 CF_API_TOKEN 有效、具 Workers AI 權限，且與 CF_ACCOUNT_ID 屬於同一帳號。回應：{detail}')
        raise RuntimeError(f'Cloudflare AI 呼叫失敗（HTTP {e.code}）：{detail}')

THINK_OFF = {'chat_template_kwargs': {'enable_thinking': False}}   # Gemma / Qwen 等思考模型：關閉思考模式
_think_ok = True                                                       # 若端點不接受此參數，會自動改為不送

def text_of(res):
    """從 Workers AI 回應取出文字；同時支援 OpenAI 格式（choices）與原生格式（response）。
    回傳 (文字或 None, finish_reason)"""
    r = res.get('result', res) if isinstance(res, dict) else res
    if isinstance(r, str): return r, None
    if not isinstance(r, dict): return None, None
    v = r.get('response')
    if isinstance(v, str) and v.strip(): return v, None
    if isinstance(v, (dict, list)): return json.dumps(v, ensure_ascii=False), None
    ch = r.get('choices') or []
    if not ch: return None, None
    msg = ch[0].get('message') or {}
    c = msg.get('content')
    if isinstance(c, list): c = ''.join(p.get('text', '') for p in c if isinstance(p, dict))
    if isinstance(c, str) and c.strip(): return c, ch[0].get('finish_reason')
    for k in ('reasoning_content', 'reasoning'):                       # 有些思考模型把答案留在 reasoning 欄位
        rc = msg.get(k)
        if isinstance(rc, str) and re.search(r'[{\[]', rc): return rc, ch[0].get('finish_reason')
    return None, ch[0].get('finish_reason')

def _complete(messages, max_tokens, temperature=0, timeout=180):
    """送出 chat/completions；處理思考模式與回覆被截斷的情況。回傳文字。"""
    global _think_ok
    body = {'model': MODEL, 'temperature': temperature, 'max_tokens': max_tokens, 'messages': messages}
    if _think_ok: body.update(THINK_OFF)
    try: res = _post('/ai/v1/chat/completions', body, timeout)
    except RuntimeError as e:
        if _think_ok and 'HTTP 400' in str(e):                 # 端點不接受關閉思考參數 → 改為不送再試
            _think_ok = False; body.pop('chat_template_kwargs', None)
            res = _post('/ai/v1/chat/completions', body, timeout)
        else: raise
    text, reason = text_of(res)
    if text is None and reason == 'length' and max_tokens < 16000:  # 思考用盡額度 → 加大額度重試一次
        body['max_tokens'] = min(max_tokens * 4, 16000)
        res = _post('/ai/v1/chat/completions', body, timeout)
        text, reason = text_of(res)
    if text is None:
        raise ValueError(f'AI 回應沒有文字內容（finish_reason={reason}）：{json.dumps(res, ensure_ascii=False)[:300]}')
    return text

def chat(prompt, png, max_tokens=4000):
    """呼叫視覺模型；回傳文字。測試時可替換此函式。"""
    global calls
    if calls >= MAX_CALLS: raise RuntimeError('已達本次 AI 呼叫上限')
    calls += 1
    return _complete([{'role': 'user', 'content': [
        {'type': 'text', 'text': prompt},
        {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + base64.b64encode(png).decode()}}]}],
        max_tokens)

def ping():
    return _complete([{'role': 'user', 'content': '請只回覆 OK'}], 200, timeout=60)

# ---------- 回覆解析（容錯）----------
def _decode_all(s):
    """從字串中依序解碼所有 JSON 物件／陣列；多個物件時合併（模型有時分成多段輸出）"""
    dec = json.JSONDecoder(); objs = []; i = 0
    while True:
        m = re.search(r'[{\[]', s[i:])
        if not m: break
        j = i + m.start()
        try: obj, end = dec.raw_decode(s, j); objs.append(obj); i = end
        except json.JSONDecodeError: i = j + 1
    if not objs: raise ValueError('沒有可解碼的 JSON')
    dicts = [o for o in objs if isinstance(o, dict)]
    if not dicts: return objs[0]
    merged = {}
    for d in dicts:
        for k, v in d.items():
            if k == 'rows' and isinstance(v, dict) and isinstance(merged.get('rows'), dict): merged['rows'].update(v)
            elif k == 'rows' and isinstance(v, list) and isinstance(merged.get('rows'), list): merged['rows'] += v
            else: merged.setdefault(k, v)
    return merged

def parse_json(text):
    """從模型回覆中取出 JSON，並修正常見格式錯誤（程式碼框、多段 JSON、尾逗號、單引號、未加引號的時間、None 等）"""
    s = re.sub(r'```(?:json)?', '', text or '')
    if not re.search(r'[{\[]', s): raise ValueError(f'AI 回覆中找不到 JSON：{s[:120]}')
    try: return json.loads(s.strip())
    except json.JSONDecodeError: pass
    best = None
    try:
        best = _decode_all(s)
        if not (isinstance(best, dict) and len(best) <= 1 and best.get('header')): return best
    except ValueError: pass
    m = re.search(r'(\{.*\}|\[.*\])', s, re.S)
    t = m.group(1) if m else s
    t = re.sub(r'(?<![\w"])(None|NULL|Null|nil|-|─|—)(?![\w"])', 'null', t)
    t = re.sub(r'(?<!["\d:])\b(\d{1,2}:\d\d)\b(?![\d"])', r'"\1"', t)   # 未加引號的時間
    t = t.replace("'", '"')
    t = re.sub(r',\s*([\]}])', r'\1', t)                               # 尾逗號
    t = re.sub(r'"\s*\n\s*"', '","', t)                                # 漏逗號（換行分隔）
    t = re.sub(r'(\]|\}|"|null)\s+(?=["\[{]|null)', r'\1,', t)          # 漏逗號（空白分隔）
    try: return json.loads(t)
    except json.JSONDecodeError:
        if best is not None: return best
        return _decode_all(t)

def norm_time(x):
    if x in (None, '', '-', '─', '—', 'null'): return None
    x = str(x).strip()
    if re.fullmatch(r'\d{1,2}:\d\d', x): return x.zfill(5)
    raise ValueError(f'無法辨識的時間：{x}')

def to_station(name):
    n = re.sub(r'\s+', '', str(name)); n = ALIAS.get(n, n)
    if n in ST: return n
    for k, v in EN.items():
        if k in n.lower(): return v
    for s in ST:
        if s in n: return s
    return None

def map_row(header, vals):
    """依圖片表頭順序的數值 → 固定車站順序 12 格"""
    if not isinstance(vals, list) or len(vals) != len(header): return None
    out = [None] * len(ST)
    try:
        for h, v in zip(header, vals):
            if h is None: continue
            out[ST.index(h)] = norm_time(v)
    except ValueError: return None
    return out

def parse_header(raw):
    hdr = [to_station(h) for h in (raw or [])]
    if sum(h is not None for h in hdr) < 8 or len({h for h in hdr if h}) != sum(h is not None for h in hdr):
        raise ValueError(f'AI 回傳的表頭無法辨識：{raw}')
    return hdr

# ---------- 對應與原因記錄 ----------
last_issues = {}   # 最近一次 read_rows 中，無法使用的車次及原因（供報告使用）

def _is_time(x):
    return x is None or str(x).strip() in ('', '-', '─', '—', 'null') or bool(re.fullmatch(r'\d{1,2}:\d\d', str(x).strip()))

def _trim_extra(vals, n, no=None):
    """AI 多回傳欄位時（常見：開頭多了車次號、結尾多了行駛日），只去掉明顯不是時間的頭尾欄"""
    v = list(vals)
    while len(v) > n:
        if v and (not _is_time(v[0]) or (no and str(v[0]).strip() == no)): v.pop(0)
        elif v and not _is_time(v[-1]): v.pop()
        else: break
    return v

def map_row_why(header, vals, no=None):
    """同 map_row，但無法使用時回傳原因：(12 格或 None, 原因)"""
    if not isinstance(vals, list): return None, f'回傳格式不是陣列：{str(vals)[:30]}'
    if len(vals) > len(header): vals = _trim_extra(vals, len(header), no)
    if len(vals) != len(header): return None, f'回傳 {len(vals)} 欄，應為 {len(header)} 欄'
    out = [None] * len(ST)
    for h, v in zip(header, vals):
        if h is None: continue
        try: out[ST.index(h)] = norm_time(v)
        except ValueError: return None, f'無法辨識的時間「{str(v)[:20]}」'
    if sum(1 for x in out if x) < 2: return None, '讀到的時間少於 2 個'
    return out, ''

def _collect(header, rows, nos):
    """依表頭對應各車次；無法使用者記入 last_issues"""
    out = {}
    got = {str(k).strip(): v for k, v in rows.items()} if isinstance(rows, dict) else {}
    for no in nos:
        if no not in got: last_issues[no] = 'AI 回覆中沒有此車次'; continue
        t, why = map_row_why(header, got[no], no)
        if t: out[no] = t
        else: last_issues[no] = why
    return out

# ---------- 表格影像 ----------
def _row_box(row):
    cells = [c for c in row.cells if c]
    return (min(c[0] for c in cells), min(c[1] for c in cells), max(c[2] for c in cells), max(c[3] for c in cells))

def table_images(pdf_bytes, resolution=200, max_w=1600):
    """每個表格：整張影像（供整表擷取）＋表頭／各車次列的位置（供驗算時只裁出需要的列）。
    表頭車站順序由 PDF 文字層取得，不請 AI 判讀表頭。"""
    out = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as p:
        for pg in p.pages:
            for tb in pg.find_tables():
                data = tb.extract()
                nos, rowpos, hdr, hdr_i = set(), {}, None, None
                for i, r in enumerate(data):
                    c0 = clean(r[0]) if r else ''
                    if re.fullmatch(r'\d{3,4}', c0):
                        nos.add(c0); rowpos.setdefault(c0, i)
                    elif hdr is None and r:
                        cand = [to_station(clean(c)) if c else None for c in r]
                        got = [x for x in cand if x]
                        if len(got) >= 8 and len(set(got)) == len(got): hdr, hdr_i = got, i
                if not nos: continue
                x0, top, x1, bot = tb.bbox
                full = pg.crop(tb.bbox).to_image(resolution=resolution).original
                sc = full.width / (x1 - x0)
                px = lambda b: (0, max(0, int((b[1] - top) * sc) - 2), full.width, min(full.height, int((b[3] - top) * sc) + 2))
                boxes = {no: px(_row_box(tb.rows[i])) for no, i in rowpos.items()}
                head_box = None
                if hdr_i is not None:
                    end = max(hdr_i, min(rowpos.values()) - 1)
                    head_box = (0, 0, full.width, px(_row_box(tb.rows[end]))[3])
                im = full
                if im.width > max_w: im = im.resize((max_w, int(im.height * max_w / im.width)))
                buf = io.BytesIO(); im.save(buf, 'PNG')
                out.append({'png': buf.getvalue(), 'nos': nos, 'height': im.height, 'img': im,
                            'full': full, 'hdr': hdr, 'head_box': head_box, 'boxes': boxes})
    return out

def _strip_png(img, nos, max_w=1600):
    """只裁出表頭與指定車次列，上下拼成一張小圖（字較大、干擾較少）"""
    from PIL import Image
    full = img['full']
    parts = ([full.crop(img['head_box'])] if img.get('head_box') else []) + \
            [full.crop(img['boxes'][n]) for n in sorted(nos, key=lambda n: img['boxes'][n][1])]
    h = sum(x.height for x in parts) + 6 * (len(parts) - 1)
    canvas = Image.new('RGB', (full.width, h), 'white'); y = 0
    for x in parts: canvas.paste(x, (0, y)); y += x.height + 6
    if canvas.width > max_w: canvas = canvas.resize((max_w, int(canvas.height * max_w / canvas.width)))
    buf = io.BytesIO(); canvas.save(buf, 'PNG'); return buf.getvalue()

RULE = ('請完全依照圖片上由左到右的欄位順序作答，不要重新排列車站。'
        '"header" 為圖片上的車站欄名（只列車站，不含車次、行駛日、星期欄）；'
        '每個車次的數值陣列長度必須與 header 相同，對應同一欄；空白、「-」或「─」填 null；時間格式 HH:MM 並加雙引號。'
        '只輸出一個 JSON 物件，不要任何說明文字。')

def read_rows(img, nos):
    """請 AI 讀指定車次；回傳 {車次: [固定車站順序 12 格]}；無法使用的車次及原因寫入 last_issues"""
    last_issues.clear()
    if img is None:
        for n in nos: last_issues[n] = '找不到此車次所在的表格'
        return {}
    if img.get('boxes'):
        for n in set(nos) - set(img['boxes']): last_issues[n] = '文字層找不到此車次的列位置'
        nos = {n for n in nos if n in img['boxes']}
    else: nos = set(nos)
    if not nos: return {}
    hdr = img.get('hdr')
    if hdr and img.get('boxes'):
        n = len(hdr)
        prompt = (f'這是台灣高鐵時刻表裁切後的圖片：最上方是表頭，下面每一列是一個車次（車次號碼在最左欄）。'
                  f'車站欄由左到右依序為：{"、".join(hdr)}（共 {n} 欄）；表格中其他非車站欄位（如行駛日、星期）請略過。'
                  f'\n請讀出車次 {"、".join(sorted(nos))} 在這 {n} 個車站欄的時間，依上述欄位順序輸出，'
                  f'每個陣列剛好 {n} 個元素；空白、「-」、「─」或箭頭（不停靠）填 null；時間格式 "HH:MM" 並加雙引號。'
                  '\n只輸出一個 JSON 物件，不要任何說明文字。格式：{"5136":["14:45",null,...]}')
        data = parse_json(chat(prompt, _strip_png(img, nos), max_tokens=1500))
        rows = data.get('rows', data) if isinstance(data, dict) else {}
        return _collect(hdr, rows, nos)
    # 文字層找不到表頭時，退回請 AI 一併讀表頭
    prompt = (f'這是台灣高鐵時刻表的一部分。請讀出下列車次的各站時間：{"、".join(sorted(nos))}。\n' + RULE +
              '\n格式：{"header":["左營","台南",...],"rows":{"5136":["14:45",null,...]}}')
    data = parse_json(chat(prompt, img['png'], max_tokens=1500))
    h = parse_header(data.get('header'))
    return _collect(h, data.get('rows') or {}, nos)

def extract_all(img):
    """解析失敗時，請 AI 整張表重新擷取；表格過長時分上下兩半"""
    parts = [img['png']]
    if img['height'] > 1400:
        im = img['img']; h = im.height; parts = []
        for top, bot in ((0, h // 2 + 40), (h // 2 - 40, h)):
            buf = io.BytesIO(); im.crop((0, top, im.width, bot)).save(buf, 'PNG'); parts.append(buf.getvalue())
    rows = {}; known = img.get('hdr'); hdr = known
    for png in parts:
        hint = f'此表格的車站欄位由左到右依序為：{"、".join(h or "?" for h in hdr)}。' if hdr else ''
        prompt = ('這是台灣高鐵時刻表的一部分。請逐列擷取所有車次。' + hint + '\n' + RULE +
                  '\n每列另附 days：行駛日欄位原文，或星期欄有標記的星期如「一二三四五」，每日行駛填空字串。'
                  '\n格式：{"header":["南港","台北",...],"rows":[{"no":"803","days":"","t":["06:15",...]}]}')
        data = parse_json(chat(prompt, png, max_tokens=8000))
        if not known:                       # 文字層有表頭時以文字層為準
            try: hdr = parse_header(data.get('header'))
            except ValueError:
                if not hdr: raise
        for r in data.get('rows') or []:
            no = str(r.get('no', '')).strip()
            t, _ = map_row_why(hdr, r.get('t'), no) if hdr else (None, '')
            if t and re.fullmatch(r'\d{3,4}', no): rows[no] = {'no': no, 'days_raw': str(r.get('days') or ''), 't': t}
    return list(rows.values())
