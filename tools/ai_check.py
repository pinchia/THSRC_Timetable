# -*- coding: utf-8 -*-
"""
AI 輔助驗算與修復（Cloudflare Workers AI，視覺模型讀取 PDF 表格影像）
需設定環境變數 CF_ACCOUNT_ID、CF_API_TOKEN（GitHub Secrets）；未設定時自動略過 AI 步驟。
原則：AI 只當「第二意見」。只有在程式檢查也認為該車次有問題時，才採用 AI 的讀值修正。
"""
import os, io, re, json, base64, urllib.request
import pdfplumber
from pdf2json import ST, clean

MODEL = os.environ.get('CF_AI_MODEL', '@cf/meta/llama-4-scout-17b-16e-instruct')
MAX_CALLS = int(os.environ.get('AI_MAX_CALLS', '30'))   # 每次執行的呼叫上限，避免用盡免費額度
calls = 0

def enabled(): return bool(os.environ.get('CF_ACCOUNT_ID') and os.environ.get('CF_API_TOKEN'))

def chat(prompt, png, max_tokens=4000):
    """呼叫視覺模型；回傳文字。測試時可替換此函式。"""
    global calls
    if calls >= MAX_CALLS: raise RuntimeError('已達本次 AI 呼叫上限')
    calls += 1
    url = f"https://api.cloudflare.com/client/v4/accounts/{os.environ['CF_ACCOUNT_ID']}/ai/v1/chat/completions"
    body = {'model': MODEL, 'temperature': 0, 'max_tokens': max_tokens, 'messages': [{'role': 'user', 'content': [
        {'type': 'text', 'text': prompt},
        {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + base64.b64encode(png).decode()}}]}]}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method='POST', headers={
        'Authorization': 'Bearer ' + os.environ['CF_API_TOKEN'], 'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=180) as r: res = json.loads(r.read())
    return res['choices'][0]['message']['content']

def parse_json(text):
    m = re.search(r'(\{.*\}|\[.*\])', text, re.S)
    if not m: raise ValueError('AI 回覆不是 JSON')
    return json.loads(m.group(1))

def norm_times(arr):
    if not isinstance(arr, list) or len(arr) != len(ST): return None
    out = []
    for x in arr:
        x = (str(x).strip() if x not in (None, '', '-', '─', 'null') else None)
        if x and re.fullmatch(r'\d{1,2}:\d\d', x): x = x.zfill(5)
        elif x: return None
        out.append(x)
    return out

def table_images(pdf_bytes, resolution=150, max_w=1600):
    """回傳 [{'png':bytes, 'nos':set(車次)}]，每個表格一張圖"""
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

STN = '、'.join(ST)
def read_rows(img, nos):
    """請 AI 讀指定車次；回傳 {車次: [12 個時間或 None]}"""
    prompt = (f'這是台灣高鐵時刻表的一部分。請讀出下列車次的各站時間：{"、".join(sorted(nos))}。\n'
              f'不論圖片欄位順序為何，請一律依此固定車站順序輸出 12 個值：{STN}。未停靠或空白填 null，時間格式 HH:MM。\n'
              '只輸出 JSON，例如 {"803":["06:15","06:26",null,...]}，不要任何說明文字。')
    data = parse_json(chat(prompt, img['png'], max_tokens=1500))
    return {str(k): norm_times(v) for k, v in data.items() if str(k) in nos}

def extract_all(img):
    """解析失敗時，請 AI 整張表重新擷取；表格過長時分上下兩半"""
    parts = [img['png']]
    if img['height'] > 1400:
        im = img['img']; h = im.height; parts = []
        for top, bot in ((0, h // 2 + 40), (h // 2 - 40, h)):
            buf = io.BytesIO(); im.crop((0, top, im.width, bot)).save(buf, 'PNG'); parts.append(buf.getvalue())
    rows = {}
    for png in parts:
        prompt = ('這是台灣高鐵時刻表的一部分。請逐列擷取所有車次。\n'
                  f'每列輸出：no（車次）、days（行駛日欄位原文，或星期欄有標記的星期如「一二三四五」，每日行駛填空字串）、'
                  f't（依固定車站順序 {STN} 的 12 個時間，未停靠填 null）。\n'
                  '只輸出 JSON 陣列，例如 [{"no":"803","days":"","t":["06:15",...]}]，不要任何說明文字。')
        for r in parse_json(chat(prompt, png, max_tokens=8000)):
            t = norm_times(r.get('t')); no = str(r.get('no', '')).strip()
            if t and re.fullmatch(r'\d{3,4}', no): rows[no] = {'no': no, 'days_raw': str(r.get('days') or ''), 't': t}
    return list(rows.values())
