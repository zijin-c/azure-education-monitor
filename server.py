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
from cryptography.fernet import InvalidToken
from werkzeug.security import check_password_hash, generate_password_hash

import monitor
import monitor_config as mcfg
from modules import telegram
from modules.scan_schedule import ScanSchedule
from utils import snapshot_store
from utils.credential_store import CredentialStore

TYPES = {"server-only": "纯 Server", "with-components": "带单组件"}
EMAIL = re.compile(r"[a-z0-9][a-z0-9_.+\-]{0,63}@[a-z0-9][a-z0-9.\-]{1,188}", re.IGNORECASE)
ACTIVE_SIGN_IN = {"starting", "verification", "code"}
LOG = logging.getLogger(__name__)
SIGN_IN_ERRORS = {
    "open_login": "服务器未能打开微软登录页。请确认部署服务器可以访问 Azure 门户和微软登录站点。",
    "find_email": "微软登录页没有显示可用的邮箱输入框。请重试，或在本机正常登录后导入会话。",
    "email_rejected": "微软未接受该邮箱。请核对账号邮箱。",
    "find_password": "微软没有打开密码输入页面。该账号可能要求其他登录方式，请在本机登录后导入会话。",
    "password_rejected": "微软未接受本次密码登录。请核对密码及账号状态，再重新登录。",
    "verify_login": "微软验证未完成或超时。请在重新登录后及时完成 Authenticator 确认。",
    "enter_code": "微软验证码验证未完成或超时。请重新登录，并在后台输入当前的有效验证码。",
    "return_portal": "微软处理完验证后没有返回 Azure 门户。请重试，或在本机登录后导入会话。",
    "verify_portal": "已进入 Azure 门户，但未能核对当前登录邮箱。请确认选择了正确的 Azure 账号。",
    "additional_setup": "微软要求补充账号的安全信息。请在本机完成安全设置，再重新登录或导入会话。",
    "external_provider": "该账号需要学校或组织自己的登录页面。请在本机完成登录后导入会话。",
    "unexpected_page": "登录跳转到了未预期的页面。请在本机正常登录后导入会话。",
}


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
        self.credentials = CredentialStore(directory)
        self.lock = Lock()
        self.wake_scan = Event()
        self.wake_notifications = Event()
        self.schedule = ScanSchedule()
        self.running = False
        self.scanning = set()
        self.sign_ins = {}
        self.status = read_json(directory / "status.json", {})
        self.settings = read_json(directory / "settings.json", {
            "interval_minutes": 30, "accounts": {}, "telegram_token": "", "telegram_chat": "",
        })

    def save_settings(self, **changes):
        settings = {**self.settings, **changes}
        write_json(self.directory / "settings.json", settings)
        self.settings = settings
        self.wake_scan.set()

    def remove_account(self, email):
        with self.lock:
            accounts = dict(self.settings["accounts"])
            if email not in accounts:
                return "该账号已从监测列表移除。"
            if email in self.scanning or self.sign_ins.get(email, {}).get("stage") in ACTIVE_SIGN_IN:
                return "该账号正在登录或扫描，请在本次任务结束后删除。"

            state = snapshot_store.state_path(email)
            parked = None
            try:
                if state.exists():
                    parked = state.with_name(f".removed-{secrets.token_hex(8)}")
                    state.replace(parked)
                del accounts[email]
                self.save_settings(accounts=accounts)
            except OSError:
                if parked is not None and parked.exists():
                    parked.replace(state)
                LOG.exception("无法移除账号配置")
                return "删除失败，请稍后重试。"

            self.sign_ins.pop(email, None)
            self.status.pop(email, None)
            try:
                if parked is not None:
                    parked.unlink()
                write_json(self.directory / "status.json", self.status)
            except OSError:
                LOG.exception("移除账号后的会话或状态清理失败")
                return "账号已停止监测，清理本地会话或状态时出错。"
            return "账号已删除，历史报告可供追溯。"

    def record_status(self, email, ok, error):
        with self.lock:
            attempted = self.status.get(email, {}).get("relogin_attempted")
            self.status[email] = {"ok": ok, "error": error, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
            if attempted and not ok:
                self.status[email]["relogin_attempted"] = True
            try:
                write_json(self.directory / "status.json", self.status)
            except OSError:
                LOG.warning("无法保存扫描状态")

    def try_relogin(self, email):
        with self.lock:
            account = self.settings["accounts"].get(email, {})
            status = self.status[email]
            token = account.get("relogin_password")
            if (not account.get("enabled") or not token or status.get("relogin_attempted")
                    or self.sign_ins.get(email, {}).get("stage") in ACTIVE_SIGN_IN):
                return False
            status["relogin_attempted"] = True
            try:
                write_json(self.directory / "status.json", self.status)
                password = self.credentials.decrypt(token)
            except (OSError, ValueError, InvalidToken):
                status["error"] = "无法读取自动重登凭证，请在后台重新填写 Azure 密码。"
                LOG.warning("无法读取自动重登凭证")
                return False
            return self.start_sign_in(email, password, automatic=True)

    def start_sign_in(self, email, password, *, automatic=False):
        job = self.sign_ins.get(email)
        if job and job["stage"] in ACTIVE_SIGN_IN:
            return False
        self.sign_ins[email] = {"stage": "starting", "code": None, "number": None,
                                "can_choose": False, "choose_code": False, "error": "", "automatic": automatic}
        Thread(target=self.complete_sign_in, args=(email, password), daemon=True,
               name="azure-first-login").start()
        return True

    def complete_sign_in(self, email, password):
        def stage(value, number=None, can_choose=False):
            with self.lock:
                self.sign_ins[email].update(stage=value, number=number, can_choose=can_choose)

        def take_code():
            with self.lock:
                job = self.sign_ins[email]
                code, job["code"] = job["code"], None
                return code

        def wants_code():
            with self.lock:
                job = self.sign_ins[email]
                choice, job["choose_code"] = job["choose_code"], False
                return choice

        try:
            from config import AZURE_EDU_SOFTWARE_URL
            from modules.azure_enrollment import sign_in

            state = asyncio.run(sign_in(AZURE_EDU_SOFTWARE_URL, email, password, stage, take_code, wants_code))
            while True:
                with self.lock:
                    if email not in self.scanning:
                        write_json(snapshot_store.state_path(email), state)
                        job = self.sign_ins[email]
                        job.update(stage="ready", code=None, number=None, can_choose=False, choose_code=False)
                        self.status.pop(email, None)
                        if job["automatic"]:
                            self.status[email] = {"relogin_attempted": True}
                            self.schedule.last_finished = time.monotonic()
                        write_json(self.directory / "status.json", self.status)
                        if self.settings["accounts"][email]["enabled"]:
                            self.schedule.prioritize(email)
                        self.wake_scan.set()
                        break
                time.sleep(0.25)
        except Exception as error:
            reason = getattr(error, "reason", "")
            message = SIGN_IN_ERRORS.get(reason, "未能启动浏览器或保存会话。请检查服务器日志后重试。")
            LOG.warning("Azure 登录未完成（%s）", reason if reason in SIGN_IN_ERRORS else type(error).__name__)
            with self.lock:
                job = self.sign_ins[email]
                job.update(stage="failed", code=None, number=None, can_choose=False, choose_code=False, error=message)
                if job["automatic"]:
                    self.schedule.last_finished = time.monotonic()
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

    def eligible_accounts(self):
        return {account["email"]: account for account in self.settings["accounts"].values()
                if account["enabled"] and snapshot_store.state_path(account["email"]).is_file()
                and self.sign_ins.get(account["email"], {}).get("stage") not in ACTIVE_SIGN_IN}

    def scan_forever(self):
        options = SimpleNamespace(cdp=None, headless=True, slow_mo=0, keep_open=False, proxy=None,
                                  ready_timeout=90, dump_dom=False, account_timeout=180,
                                  no_notify=True, notify_first_run=False, verbose_table=False, isolate_browser=True,
                                  catalog_cache={})
        while True:
            self.wake_scan.clear()
            with self.lock:
                if any(job["automatic"] and job["stage"] in ACTIVE_SIGN_IN for job in self.sign_ins.values()):
                    email, delay = None, None
                else:
                    accounts = self.eligible_accounts()
                    for cached_email in options.catalog_cache.keys() - accounts.keys():
                        del options.catalog_cache[cached_email]
                    now = time.monotonic()
                    self.schedule.sync(accounts)
                    email, delay = self.schedule.next_scan(now, self.settings["interval_minutes"] * 60)
                if email is not None and delay == 0:
                    account = accounts[email]
                    self.schedule.start(email, now)
                    self.running = True
                    self.scanning = {email}
            if email is None or delay > 0:
                self.wake_scan.wait(delay)
                continue

            try:
                try:
                    result, = asyncio.run(monitor.run_round(options, None, accounts=[account]))
                except Exception as error:
                    LOG.error("扫描失败（%s）", type(error).__name__)
                    result = {"email": email, "label": account.get("label"), "ok": False,
                              "error": f"扫描流程异常（{type(error).__name__}）"}
                self.record_status(email, result["ok"], result["error"])
                if result.get("error_code") == "session_expired" and self.try_relogin(email):
                    result["error"] += " 已发起自动重登，若微软要求验证，请在后台完成。"
                try:
                    self.enqueue(telegram.scan_messages(result, TYPES[account["type"]]))
                except OSError:
                    LOG.exception("无法保存 Telegram 待发送消息")
                try:
                    monitor.write_report([result])
                except Exception:
                    LOG.exception("无法写入本轮扫描报告")
            finally:
                with self.lock:
                    self.schedule.last_finished = time.monotonic()
                    self.running = False
                    self.scanning.clear()


def protect_response(response):
    response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                             "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"})
    return response


def create_public_app(service):
    app = Flask(__name__, static_folder=None)
    app.after_request(protect_response)

    @app.get("/style.css")
    def style():
        return send_from_directory(Path(app.root_path) / "templates", "admin.css")

    @app.get("/catalog-search.js")
    def catalog_search():
        return send_from_directory(Path(app.root_path) / "templates", "catalog-search.js")

    @app.get("/")
    def index():
        with service.lock:
            settings = service.settings
            status = dict(service.status)
            stages = {email: job["stage"] for email, job in service.sign_ins.items()}
            running = service.running
        groups = {group: [] for group in TYPES}
        histories = snapshot_store.read_account_changes()
        for account in settings["accounts"].values():
            email = account["email"]
            latest = snapshot_store.load_latest(email) or {}
            attempt = status.get(email, {})
            has_session = snapshot_store.state_path(email).is_file()
            if not account["enabled"]:
                state = "已停用"
            elif stages.get(email) in ACTIVE_SIGN_IN:
                state = "正在登录"
            elif attempt.get("ok") is False or (not has_session and stages.get(email) == "failed"):
                state = "需要管理员处理"
            elif not has_session:
                state = "等待首次登录"
            elif latest:
                state = "正常"
            else:
                state = "等待首次扫描"
            group = groups[account["type"]]
            group.append({"number": len(group) + 1, "state": state,
                          "total": latest.get("summary", {}).get("total"), "captured": latest.get("captured_at"),
                          "checked": attempt.get("at"),
                          "products": [product["name"] for product in latest.get("products") or []],
                          "changes": histories.get(email.lower(), [])})
        return render_template("status.html", groups=groups, types=TYPES, running=running,
                               interval=settings["interval_minutes"])

    return app


def create_app(directory, *, background=False, service=None):
    credentials = read_json(directory / "admin.json", None)
    if not credentials:
        raise SystemExit("请先运行 python server.py --init-admin 设置管理员")
    service = service if service is not None else MonitorService(directory)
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

    app.after_request(protect_response)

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
            stages = {email: job["stage"] for email, job in service.sign_ins.items()}
            running = service.running
        accounts = []
        for account in settings["accounts"].values():
            email = account["email"]
            accounts.append({**account, "snapshot": snapshot_store.load_latest(email),
                             "has_session": snapshot_store.state_path(email).is_file(), "status": status.get(email),
                             "login_stage": stages.get(email)})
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
        password = request.form.get("azure_password", "")
        if not EMAIL.fullmatch(email) or kind not in TYPES or len(label) > 80 or len(password) > 256:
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
            if (state or password) and service.sign_ins.get(email, {}).get("stage") in ACTIVE_SIGN_IN:
                flash("这个账号正在登录，请等登录结束后再更新。")
                return redirect(url_for("azure_login"))
            token = None
            if "auto_relogin" in request.form:
                token = service.settings["accounts"].get(email, {}).get("relogin_password")
                if password:
                    try:
                        token = service.credentials.encrypt(password)
                    except (OSError, ValueError):
                        flash("无法保存自动重登凭证，请检查服务器配置。")
                        return redirect(url_for("index"))
                if not token:
                    flash("开启自动重登时，请输入一次 Azure 密码。")
                    return redirect(url_for("index"))
            if state and email in service.scanning:
                flash("当前扫描正在使用登录会话。请等本轮结束后重新导入。")
                return redirect(url_for("index"))
            if state:
                write_json(snapshot_store.state_path(email), state)
                service.sign_ins.pop(email, None)
                service.status.pop(email, None)
                write_json(service.directory / "status.json", service.status)
            entry = {"email": email, "label": label, "type": kind, "enabled": "enabled" in request.form}
            if token:
                entry["relogin_password"] = token
            service.save_settings(accounts={**service.settings["accounts"], email: entry})
            if entry["enabled"] and state:
                service.schedule.prioritize(email)
            if password and not state:
                started = service.start_sign_in(email, password)
                if not started:
                    flash("这个账号的登录已在进行中。")
                return redirect(url_for("azure_login"))
        flash("账号已保存。")
        return redirect(url_for("index"))

    @app.route("/azure-login", methods=["GET", "POST"])
    def azure_login():
        if request.method == "POST":
            email = request.form.get("email", "")
            code = request.form.get("code", "").strip()
            with service.lock:
                job = service.sign_ins.get(email)
                if job and job["stage"] == "verification" and job["can_choose"] and request.form.get("action") == "choose-code":
                    job["choose_code"] = True
                elif job and job["stage"] == "code" and re.fullmatch(r"[0-9]{6,8}", code):
                    job["code"] = code
                else:
                    abort(400)
            return redirect(url_for("azure_login"))
        with service.lock:
            stages = {email: job["stage"] for email, job in service.sign_ins.items()}
            numbers = {email: job.get("number") for email, job in service.sign_ins.items()}
            choices = {email: job["can_choose"] for email, job in service.sign_ins.items()}
            errors = {email: job.get("error", "") for email, job in service.sign_ins.items()}
        return render_template("azure-login.html", stages=stages, numbers=numbers, choices=choices, errors=errors)

    @app.post("/accounts/delete")
    def delete_account():
        email = request.form.get("email", "").strip().lower()
        if not EMAIL.fullmatch(email):
            abort(400)
        flash(service.remove_account(email))
        return redirect(url_for("index"))

    @app.post("/scan")
    def scan():
        with service.lock:
            if service.running:
                flash("已有账号正在扫描，请等当前扫描完成。")
            elif not service.eligible_accounts():
                flash("请先启用一个已登录 Azure 的账号。")
            else:
                service.schedule.manual = True
                service.wake_scan.set()
                flash("已请求扫描下一个账号。")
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
    service = MonitorService(directory)
    admin = create_app(directory, background=True, service=service)
    public = create_public_app(service)
    Thread(target=serve, kwargs={"app": public, "host": os.getenv("STATUS_HOST", "127.0.0.1"),
                                 "port": 8081, "max_request_body_size": 1024}, daemon=True,
           name="public-status").start()
    serve(admin, host=os.getenv("ADMIN_HOST", "127.0.0.1"), port=8080, max_request_body_size=2 * 1024 * 1024)


if __name__ == "__main__":
    main()
