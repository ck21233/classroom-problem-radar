"""LINE 推播：只用標準函式庫。失敗時只記錄，不讓整個 server 停掉。"""

from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.request

log = logging.getLogger("line")


def _send(token: str, to: str, text: str) -> None:
    body = json.dumps({"to": to, "messages": [{"type": "text", "text": text[:5000]}]}).encode("utf-8")
    req = urllib.request.Request("https://api.line.me/v2/bot/message/push", data=body, method="POST")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10):
            log.info("LINE 已送出：%s", text)
    except urllib.error.HTTPError as e:
        log.error("LINE 失敗 HTTP %s：%s", e.code, e.read().decode("utf-8", "replace"))
    except urllib.error.URLError as e:
        log.error("LINE 連線失敗：%s", e.reason)


def push(token: str, to: str, text: str) -> None:
    """在背景執行緒送出，避免 LINE 慢的時候卡住學生的請求。"""
    if not token or not to:
        log.warning("LINE 未設定 token 或 userId，略過：%s", text)
        return
    threading.Thread(target=_send, args=(token, to, text), daemon=True).start()
