"""Send plain-text catalog changes through the Telegram Bot API."""

import http.client
import json
import re

TOKEN = re.compile(r"[0-9]+:[A-Za-z0-9_-]{20,}")
CHAT = re.compile(r"-?[0-9]+|@[A-Za-z0-9_]+")


def change_messages(result, account_type):
    change = result.get("diff") or {}
    added = change.get("added", [])
    removed = change.get("removed", [])
    if not result["ok"] or change.get("first_run") or not (added or removed):
        return []
    account = result["label"] or result["email"]
    title = f"Azure 软件目录有变化\n{account} · {account_type}\n产品数 {change['total_prev']} → {change['total_cur']}"
    messages = []
    text = title
    for prefix, products in (("新增", added), ("移除", removed)):
        for product in products:
            line = f"\n{prefix} · {product['name']}"
            if len((text + line).encode("utf-16-le")) > 7600:
                messages.append(text)
                text = title
            text += line
    messages.append(text)
    return messages


def scan_messages(result, account_type):
    if result["ok"]:
        return change_messages(result, account_type)
    account = result.get("label") or result["email"]
    error = (result.get("error") or "未返回错误详情").splitlines()[0]
    error = re.sub(r"https?://\S+", "[网址]", error, flags=re.IGNORECASE)[:300]
    return [f"Azure 软件目录扫描失败\n{account} · {account_type}\n原因：{error}"]


def send_message(token, chat_id, text):
    if not TOKEN.fullmatch(token) or not CHAT.fullmatch(chat_id):
        raise ValueError("Telegram 配置格式无效")
    connection = http.client.HTTPSConnection("api.telegram.org", timeout=10)
    try:
        payload = json.dumps({"chat_id": chat_id, "text": text}, ensure_ascii=False).encode("utf-8")
        connection.request("POST", f"/bot{token}/sendMessage", payload, {"Content-Type": "application/json"})
        response = connection.getresponse()
        data = json.loads(response.read())
        if response.status != 200 or data.get("ok") is not True:
            raise RuntimeError(f"Telegram 请求失败（HTTP {response.status}）")
    finally:
        connection.close()
