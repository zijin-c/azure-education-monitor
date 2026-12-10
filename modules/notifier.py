"""
告警通知渠道
============
统一入口 Notifier.notify()，按配置把「变动」推到你希望的地方：

    console  终端高亮（默认开）
    file     落盘 data/inventory/alerts/*.md（默认开，留证据链）
    desktop  Windows 桌面通知（toast，失败回落 msg.exe）
    webhook  企业微信群机器人 / 钉钉 / Slack / 通用 JSON（urllib 标准库，无额外依赖）
    email    SMTP 邮件

配置样例见 notify.example.json。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import smtplib
import ssl
import subprocess
import tempfile
import time
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path

import monitor_config as mcfg

log = logging.getLogger(__name__)

_SEVERITY_ORDER = {"info": 1, "warn": 2, "critical": 3}
ALERT_DIR = mcfg.INVENTORY_DIR / "alerts"


def _rank(sev: str) -> int:
    return _SEVERITY_ORDER.get((sev or "info").lower(), 1)


class Notifier:
    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or {}
        channels = self.cfg.get("channels") or {}
        self.console = bool(channels.get("console", True))
        self.file = bool(channels.get("file", True))
        self.desktop = bool(channels.get("desktop", False))
        self.webhooks = self._normalize_webhooks(channels.get("webhook"))
        self.email = channels.get("email") or None
        self.min_severity = str(self.cfg.get("min_severity", "warn")).lower()

    # ── 配置规范化 ─────────────────────────────────────────
    @staticmethod
    def _normalize_webhooks(raw) -> list[dict]:
        if not raw:
            return []
        if isinstance(raw, dict):
            raw = [raw]
        if not isinstance(raw, list):
            return []
        out = []
        for item in raw:
            if isinstance(item, str):
                out.append({"url": item, "format": "json", "name": "webhook"})
            elif isinstance(item, dict) and item.get("url"):
                out.append({
                    "url": str(item["url"]),
                    "format": str(item.get("format", "json")).lower(),
                    "name": str(item.get("name") or "webhook"),
                })
        return out

    # ── 主入口 ─────────────────────────────────────────────
    def notify(self, title: str, markdown: str, severity: str, meta: dict | None = None) -> list[str]:
        """按渠道推送，返回「实际发出」的渠道名列表。"""
        sent: list[str] = []
        meta = meta or {}

        if self.file:
            try:
                path = self._write_file(title, markdown, severity, meta)
                sent.append(f"file:{path.name}")
            except Exception as e:
                log.warning("文件告警写入失败: %s", e)

        if _rank(severity) < _rank(self.min_severity):
            return sent

        if self.desktop:
            try:
                if self._desktop(title, markdown):
                    sent.append("desktop")
            except Exception as e:
                log.warning("桌面通知失败: %s", e)

        for hook in self.webhooks:
            try:
                if self._post_webhook(hook, title, markdown, severity, meta):
                    sent.append(f"webhook:{hook['name']}")
            except Exception as e:
                log.warning("Webhook %s 推送失败: %s", hook["name"], e)

        if self.email:
            try:
                if self._send_email(title, markdown):
                    sent.append("email")
            except Exception as e:
                log.warning("邮件通知失败: %s", e)

        return sent

    # ── file ───────────────────────────────────────────────
    def _write_file(self, title: str, markdown: str, severity: str, meta: dict) -> Path:
        ALERT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        account = str(meta.get("account", "unknown")).replace("@", "_at_")
        path = ALERT_DIR / f"{stamp}_{severity}_{account}.md"
        body = (
            f"# {title}\n\n"
            f"- 时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"- 级别：{severity}\n"
            f"- 账号：{meta.get('account', '')}\n\n"
            f"{markdown}\n"
        )
        path.write_text(body, encoding="utf-8")
        return path

    # ── desktop ────────────────────────────────────────────
    @staticmethod
    def _desktop(title: str, markdown: str) -> bool:
        if os.name != "nt":
            return False
        # 正文压成 2 行，toast 显示不了长文本
        lines = [ln.strip("-* ") for ln in markdown.splitlines() if ln.strip()]
        body = " / ".join(lines[:4])[:240]

        def _b64(text: str) -> str:
            return base64.b64encode(text.encode("utf-8")).decode("ascii")

        script = f"""
$ErrorActionPreference = 'Stop'
$title = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{_b64(title)}'))
$body  = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{_b64(body)}'))
try {{
    [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] | Out-Null
    [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime] | Out-Null
    $xmlString = @"
<toast><visual><binding template="ToastGeneric"><text>$([Security.SecurityElement]::Escape($title))</text><text>$([Security.SecurityElement]::Escape($body))</text></binding></visual></toast>
"@
    $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
    $xml.LoadXml($xmlString)
    $toast = New-Object Windows.UI.Notifications.ToastNotification $xml
    $appId = '{{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}}\\WindowsPowerShell\\v1.0\\powershell.exe'
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
}} catch {{
    try {{ msg.exe * /TIME:60 ($title + "`n" + $body) | Out-Null }} catch {{ }}
}}
"""
        fd, path = tempfile.mkstemp(suffix=".ps1", prefix="azure-key-alert-")
        os.close(fd)
        try:
            Path(path).write_text(script, encoding="utf-8-sig")
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", path],
                capture_output=True,
                timeout=25,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return proc.returncode == 0
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    # ── webhook ────────────────────────────────────────────
    @staticmethod
    def _post_webhook(hook: dict, title: str, markdown: str, severity: str, meta: dict) -> bool:
        import urllib.parse
        import urllib.request
        # 局部 import 会让 urllib 变成局部名，必须放在函数最前面

        fmt = hook.get("format", "json")
        if fmt == "wecom":
            payload = {"msgtype": "markdown", "markdown": {"content": markdown}}
        elif fmt == "dingtalk":
            payload = {"msgtype": "markdown", "markdown": {"title": title, "text": markdown}}
            secret = hook.get("secret")
            if secret:
                # 钉钉加签
                import hashlib
                import hmac

                ts = str(round(time.time() * 1000))
                string_to_sign = f"{ts}\n{secret}"
                sign = base64.b64encode(
                    hmac.new(secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256).digest()
                ).decode()
                sep = "&" if "?" in hook["url"] else "?"
                hook = dict(hook)
                hook["url"] = (
                    f"{hook['url']}{sep}timestamp={ts}&sign="
                    + urllib.parse.quote_plus(sign)
                )
        elif fmt == "slack":
            payload = {"text": markdown}
        elif fmt == "feishu":
            payload = {
                "msg_type": "text",
                "content": {"text": markdown},
            }
        else:
            payload = {
                "title": title,
                "text": markdown,
                "severity": severity,
                "account": meta.get("account", ""),
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            }

        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            hook["url"],
            data=data,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = resp.read().decode("utf-8", "replace")
                ok = resp.status < 400
                if ok and body:
                    try:
                        j = json.loads(body)
                        if isinstance(j, dict):
                            code = j.get("errcode", j.get("code", 0))
                            if code not in (0, "0", None):
                                log.warning("Webhook 返回错误: %s", body[:200])
                                return False
                    except Exception:
                        pass
                return ok
        except OSError as e:
            log.warning("Webhook 网络错误: %s", e)
            return False

    # ── email ──────────────────────────────────────────────
    def _send_email(self, title: str, markdown: str) -> bool:
        cfg = self.email or {}
        host = cfg.get("smtp_host")
        port = int(cfg.get("smtp_port", 465))
        user = cfg.get("username")
        password = cfg.get("password")
        sender = cfg.get("from") or user
        to = cfg.get("to")
        if not (host and user and password and to):
            log.warning("邮件配置不完整，跳过")
            return False
        if isinstance(to, str):
            to = [x.strip() for x in to.split(",") if x.strip()]

        msg = MIMEText(markdown, "plain", "utf-8")
        msg["Subject"] = Header(title, "utf-8")
        msg["From"] = formataddr(("Azure Key Monitor", sender))
        msg["To"] = ", ".join(to)

        use_ssl = bool(cfg.get("use_ssl", port == 465))
        ctx = ssl.create_default_context()
        if use_ssl:
            with smtplib.SMTP_SSL(host, port, context=ctx, timeout=20) as server:
                server.login(user, password)
                server.sendmail(sender, to, msg.as_string())
        else:
            with smtplib.SMTP(host, port, timeout=20) as server:
                server.starttls(context=ctx)
                server.login(user, password)
                server.sendmail(sender, to, msg.as_string())
        return True
