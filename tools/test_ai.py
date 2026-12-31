# -*- coding: utf-8 -*-
"""Cloudflare Workers AI 連線測試（由「測試 AI 連線」workflow 執行）"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ai_check as ai
acc, tok = ai._cred()
print('CF_ACCOUNT_ID：', '已設定' if acc else '未設定', f'（長度 {len(acc)}，應為 32）' if acc else '')
print('CF_API_TOKEN ：', '已設定' if tok else '未設定', f'（長度 {len(tok)}）' if tok else '')
print('模型：', ai.MODEL)
if not ai.enabled(): sys.exit('❌ 請先到 Settings → Secrets and variables → Actions 設定兩個 Secret')
try:
    print('模型回覆：', ai.ping()); print('✅ 連線成功')
except Exception as e:
    sys.exit(f'❌ {e}')
