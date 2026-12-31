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
    # 有些思考模型把答案留在 reasoning 欄位；若其中含 JSON 也可使用
    for k in ('reasoning_content', 'reasoning'):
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
def parse_json(text):
    """從模型回覆中取出 JSON，並修正常見格式錯誤（程式碼框、尾逗號、單引號、未加引號的時間、None 等）"""
    s = re.sub(r'```(?:json)?', '', text)
    m = re.search(r'(\{.*\}|\[.*\])', s, re.S)
    if not m: raise ValueError(f'AI 回覆中找不到 JSON：{text[:120]}')
    s = m.group(1)
    try: return json.loads(s)
    except json.JSONDecodeError: pass
    s = re.sub(r'(?<![\w"])(None|NULL|Null|nil|-|─|—)(?![\w"])', 'null', s)
    s = re.sub(r'(?<!["\d:])\b(\d{1,2}:\d\d)\b(?![\d"])', r'"\1"', s)   # 未加引號的時間
    s = s.replace("'", '"')
    s = re.sub(r',\s*([\]}])', r'\1', s)                               # 尾逗號
    s = re.sub(r'"\s*\n\s*"', '","', s)                                # 漏逗號（換行分隔）
    s = re.sub(r'(\]|\}|"|null)\s+(?=["\[{]|null)', r'\1,', s)          # 漏逗號（空白分隔）
    return json.loads(s)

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

# ---------- 表格影像 ----------
def table_images(pdf_bytes, resolution=150, max_w=1600):
    out = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as p:
        for pg in p.pages:
            for tb in pg.find_tables():
                nos = {clean(r[0]) for r in tb.extract() if r and re.fullmatch(r'\d{3,4}', clean(r[0]))}
                if not nos: continue
                im = pg.crop(tb.bbox).to_image(resolution=resolution).original
                if im.width > max_w: im = im.resize((max_w, int(im.height * max_w / im.width)))
                buf = io.BytesIO(); im.save(buf, 'PNG')
                out.append({'png': buf.getvalue(), 'nos': nos, 'height': im.height, 'img': im})
    return out

RULE = ('請完全依照圖片上由左到右的欄位順序作答，不要重新排列車站。'
        '"header" 為圖片上的車站欄名（只列車站，不含車次、行駛日、星期欄）；'
        '每個車次的數值陣列長度必須與 header 相同，對應同一欄；空白、「-」或「─」填 null；時間格式 HH:MM 並加雙引號。'
        '只輸出一個 JSON 物件，不要任何說明文字。')

def read_rows(img, nos):
    """請 AI 讀指定車次；回傳 {車次: [固定車站順序 12 格]}"""
    prompt = (f'這是台灣高鐵時刻表的一部分。請讀出下列車次的各站時間：{"、".join(sorted(nos))}。\n' + RULE +
              '\n格式：{"header":["左營","台南",...],"rows":{"5136":["14:45",null,...]}}')
    data = parse_json(chat(prompt, img['png'], max_tokens=1500))
    hdr = parse_header(data.get('header'))
    return {str(k): map_row(hdr, v) for k, v in (data.get('rows') or {}).items() if str(k) in nos}

def extract_all(img):
    """解析失敗時，請 AI 整張表重新擷取；表格過長時分上下兩半"""
    parts = [img['png']]
    if img['height'] > 1400:
        im = img['img']; h = im.height; parts = []
        for top, bot in ((0, h // 2 + 40), (h // 2 - 40, h)):
            buf = io.BytesIO(); im.crop((0, top, im.width, bot)).save(buf, 'PNG'); parts.append(buf.getvalue())
    rows = {}; hdr = None
    for png in parts:
        known = f'此表格的車站欄位由左到右依序為：{"、".join(h or "?" for h in hdr)}。' if hdr else ''
        prompt = ('這是台灣高鐵時刻表的一部分。請逐列擷取所有車次。' + known + '\n' + RULE +
                  '\n每列另附 days：行駛日欄位原文，或星期欄有標記的星期如「一二三四五」，每日行駛填空字串。'
                  '\n格式：{"header":["南港","台北",...],"rows":[{"no":"803","days":"","t":["06:15",...]}]}')
        data = parse_json(chat(prompt, png, max_tokens=8000))
        try: hdr = parse_header(data.get('header'))
        except ValueError:
            if not hdr: raise
        for r in data.get('rows') or []:
            no = str(r.get('no', '')).strip(); t = map_row(hdr, r.get('t'))
            if t and re.fullmatch(r'\d{3,4}', no): rows[no] = {'no': no, 'days_raw': str(r.get('days') or ''), 't': t}
    return list(rows.values())
