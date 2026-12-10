"""Administrator dashboard and scheduling for the catalog monitor."""

import argparse
import asyncio
from collections import deque
from datetime import timedelta
from getpass import getpass
from hmac import compare_digest
import json
import logging
import os
from pathlib import Path
import re
import secrets
from threading import Event, Lock, Thread
import time
from types import SimpleNamespace

from flask import Flask, abort, flash, redirect, render_template, request, send_from_directory, session, url_for
from waitress import serve
from werkzeug.security import check_password_hash, generate_password_hash

import monitor
import monitor_config as mcfg
from modules import telegram
from utils import snapshot_store

TYPES = {"server-only": "纯 Server", "with-components": "带单组件"}
EMAIL = re.compile(r"[a-z0-9][a-z0-9_.+\-]{0,63}@[a-z0-9][a-z0-9.\-]{1,188}", re.IGNORECASE)
LOG = logging.getLogger(__name__)


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


class MonitorService:
    def __init__(self, directory):
        self.directory = directory
        self.lock = Lock()
        self.wake_scan = Event()
        self.wake_notifications = Event()
        self.requested = False
        self.running = False
        self.last_finished = 0.0
        self.status = {}
        self.settings = read_json(directory / "settings.json", {
            "interval_minutes": 30, "accounts": {}, "telegram_token": "", "telegram_chat": "",
        })

    def save_settings(self, **changes):
        settings = {**self.settings, **changes}
        write_json(self.directory / "settings.json", settings)
        self.settings = settings
        self.wake_scan.set()

    def enqueue(self, messages):
        with self.lock:
            if not (self.settings["telegram_token"] and self.settings["telegram_chat"]):
                return
            for message in messages:
                write_json(self.directory / "outbox" / f"{time.time_ns():020d}-{secrets.token_hex(4)}.json",
                           {"chat": self.settings["telegram_chat"], "text": message})
        self.wake_notifications.set()

    def deliver_forever(self):
        while True:
            self.wake_notifications.clear()
            with self.lock:
                token = self.settings["telegram_token"]
                chat_id = self.settings["telegram_chat"]
            if token and chat_id:
                for path in sorted((self.directory / "outbox").glob("*.json")):
                    try:
                        message = read_json(path, None)
                        if not message or message["chat"] != chat_id:
                            continue
                        telegram.send_message(token, chat_id, message["text"])
                        path.unlink()
                    except Exception as error:
                        LOG.warning("Telegram 推送未完成，下次重试（%s）", type(error).__name__)
                        break
            self.wake_notifications.wait(30)

    def scan_forever(self):
        options = SimpleNamespace(cdp=None, headless=True, slow_mo=0, keep_open=False, proxy=None,
                                  ready_timeout=90, dump_dom=False, account_timeout=180,
                                  no_notify=True, notify_first_run=False, verbose_table=False)
        while True:
            self.wake_scan.clear()
            with self.lock:
                accounts = [account for account in self.settings["accounts"].values() if account["enabled"]]
                remaining = self.last_finished + self.settings["interval_minutes"] * 60 - time.monotonic()
                due = bool(accounts) and (not self.last_finished or self.requested or remaining <= 0)
                if due:
                    self.running = True
                    self.requested = False
            if not due:
                self.wake_scan.wait(max(0, remaining) if accounts else None)
                continue

            by_email = {account["email"]: account for account in accounts}

            def on_result(result):
                with self.lock:
                    self.status[result["email"]] = {"ok": result["ok"], "error": result["error"]}
                account = by_email[result["email"]]
                try:
                    self.enqueue(telegram.change_messages(result, TYPES[account["type"]]))
                except OSError:
                    LOG.exception("无法保存 Telegram 待发送消息")

            try:
                results = asyncio.run(monitor.run_round(options, None, accounts=accounts, on_result=on_result))
                monitor.write_report(results)
            except Exception as error:
                LOG.error("扫描失败（%s）", type(error).__name__)
                with self.lock:
                    for account in accounts:
                        self.status[account["email"]] = {"ok": False, "error": f"扫描失败（{type(error).__name__}）"}
            finally:
                with self.lock:
                    self.last_finished = time.monotonic()
                    self.running = False


def create_app(directory, *, background=False):
    credentials = read_json(directory / "admin.json", None)
    if not credentials:
        raise SystemExit("请先运行 python server.py --init-admin 设置管理员")
    service = MonitorService(directory)
    app = Flask(__name__, static_folder=None)
    app.config.update(SECRET_KEY=credentials["secret"], SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Strict", SESSION_COOKIE_SECURE=os.getenv("ADMIN_HTTPS") == "1",
                      PERMANENT_SESSION_LIFETIME=timedelta(hours=8), MAX_CONTENT_LENGTH=2 * 1024 * 1024,
                      MAX_FORM_MEMORY_SIZE=128 * 1024)
    failures = deque(maxlen=8)
    login_lock = Lock()

    @app.before_request
    def authenticate():
        if request.endpoint not in {"login", "style"} and not session.get("administrator"):
            return redirect(url_for("login"))
        if request.method == "POST":
            actual = request.form.get("csrf", "").encode()
            expected = session.get("csrf", "").encode()
            if not expected or not compare_digest(actual, expected):
                abort(403)
        return None

    @app.after_request
    def protect(response):
        response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                                 "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"})
        return response

    @app.context_processor
    def csrf_context():
        return {"csrf": session.setdefault("csrf", secrets.token_urlsafe(32))}

    @app.get("/style.css")
    def style():
        return send_from_directory(Path(app.root_path) / "templates", "admin.css")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "GET":
            return render_template("login.html")
        with login_lock:
            now = time.monotonic()
            if len(failures) == failures.maxlen and now - failures[0] < 60:
                return render_template("login.html", error="尝试次数过多，请稍后再试。"), 429
            password = request.form.get("password", "")
            valid = len(password) <= 256 and check_password_hash(credentials["password_hash"], password)
            if not valid or request.form.get("username") != credentials["username"]:
                failures.append(now)
                return render_template("login.html", error="用户名或密码错误。"), 401
            failures.clear()
        session.clear()
        session.permanent = True
        session["administrator"] = True
        return redirect(url_for("index"))

    @app.post("/telegram-test")
    def telegram_test():
        with service.lock:
            configured = service.settings["telegram_token"] and service.settings["telegram_chat"]
        if configured:
            service.enqueue(["Azure 软件目录监测 · Telegram 测试通知"])
            flash("测试通知已加入发送队列。")
        else:
            flash("请先保存 Bot Token 和 Chat ID。")
        return redirect(url_for("index"))

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.get("/")
    def index():
        with service.lock:
            settings = service.settings
            status = dict(service.status)
            running = service.running
        accounts = []
        for account in settings["accounts"].values():
            email = account["email"]
            accounts.append({**account, "snapshot": snapshot_store.load_latest(email),
                             "has_session": snapshot_store.state_path(email).is_file(), "status": status.get(email)})
        return render_template("index.html", accounts=accounts, types=TYPES, running=running,
                               interval=settings["interval_minutes"], telegram_chat=settings["telegram_chat"],
                               telegram_set=bool(settings["telegram_token"]))

    @app.post("/settings")
    def settings():
        interval = request.form.get("interval", type=int)
        token = request.form.get("telegram_token", "").strip()
        chat = request.form.get("telegram_chat", "").strip()
        if not interval or not 1 <= interval <= 1440:
            flash("扫描间隔应为 1 至 1440 分钟。")
        elif (token and not telegram.TOKEN.fullmatch(token)) or (chat and not telegram.CHAT.fullmatch(chat)):
            flash("请检查 Telegram Bot Token 和 Chat ID 的格式。")
        else:
            with service.lock:
                service.save_settings(interval_minutes=interval, telegram_chat=chat,
                                      telegram_token=token or service.settings["telegram_token"])
            service.wake_notifications.set()
            flash("设置已保存。")
        return redirect(url_for("index"))

    @app.post("/accounts")
    def accounts():
        email = request.form.get("email", "").strip().lower()
        label = request.form.get("label", "").strip()
        kind = request.form.get("type")
        if not EMAIL.fullmatch(email) or kind not in TYPES or len(label) > 80:
            abort(400)
        upload = request.files.get("storage_state")
        state = None
        if upload and upload.filename:
            try:
                state = json.load(upload.stream)
                if not isinstance(state, dict) or not state.get("cookies") or not all(
                    isinstance(state.get(field), list) and all(isinstance(item, dict) for item in state[field])
                    for field in ("cookies", "origins")
                ):
                    raise ValueError
            except (ValueError, RecursionError):
                flash("请上传有效的 Playwright 登录会话 JSON。")
                return redirect(url_for("index"))
        with service.lock:
            if any(other != email and snapshot_store.account_key(other) == snapshot_store.account_key(email)
                   for other in service.settings["accounts"]):
                flash("该邮箱与现有账号的会话文件名冲突。")
                return redirect(url_for("index"))
            if state and service.running:
                flash("当前扫描正在使用登录会话。请等本轮结束后重新导入。")
                return redirect(url_for("index"))
            if state:
                write_json(snapshot_store.state_path(email), state)
            entry = {"email": email, "label": label, "type": kind, "enabled": "enabled" in request.form}
            service.save_settings(accounts={**service.settings["accounts"], email: entry})
            if entry["enabled"] and state:
                service.requested = True
        flash("账号已保存。")
        return redirect(url_for("index"))

    @app.post("/scan")
    def scan():
        with service.lock:
            if service.running:
                flash("已有一轮扫描在运行。")
            elif not any(account["enabled"] for account in service.settings["accounts"].values()):
                flash("请先添加并启用一个账号。")
            else:
                service.requested = True
                service.wake_scan.set()
                flash("已请求扫描。")
        return redirect(url_for("index"))

    if background:
        Thread(target=service.scan_forever, daemon=True, name="catalog-scanner").start()
        Thread(target=service.deliver_forever, daemon=True, name="telegram-sender").start()
    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--init-admin", action="store_true")
    args = parser.parse_args()
    directory = mcfg.DATA_DIR / "server"
    if args.init_admin:
        username = input("管理员用户名 [admin]: ").strip() or "admin"
        password = getpass("管理员密码（至少 12 个字符）: ")
        if not 12 <= len(password) <= 256 or password != getpass("再输入一次: "):
            raise SystemExit("密码长度不符合要求或两次输入不同。")
        write_json(directory / "admin.json", {"username": username, "password_hash": generate_password_hash(password),
                                               "secret": secrets.token_urlsafe(48)})
        return
    logging.basicConfig(level=logging.INFO)
    serve(create_app(directory, background=True), host=os.getenv("ADMIN_HOST", "127.0.0.1"), port=8080,
          max_request_body_size=2 * 1024 * 1024)


if __name__ == "__main__":
    main()
