#!/usr/bin/env python3
"""Azure Education 软件目录监测器。"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack
import json
import os
import random
import sys
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _bootstrap_browsers_path() -> None:
    """定位已安装的 Playwright Chromium，避免 import config 时触发重复下载。"""
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        return
    candidates = [
        ROOT / "ms-playwright",
        ROOT.parent / "ms-playwright",
        Path(os.environ.get("LOCALAPPDATA", "") or ".") / "ms-playwright",
        Path.home() / "AppData" / "Local" / "ms-playwright",
        Path.home() / ".cache" / "ms-playwright",
    ]
    for base in candidates:
        try:
            if base.is_dir() and any(base.glob("chromium-*")):
                os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(base)
                return
        except OSError:
            continue


_bootstrap_browsers_path()

import monitor_config as mcfg  # noqa: E402
from utils import snapshot_store  # noqa: E402


_LOG_STREAM = None


def _say(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=_LOG_STREAM, flush=True)


def _proxy_config(raw: str | None):
    """代理串 → Playwright launch(proxy=...) 结构。"""
    if not raw:
        return None
    import config as _cfg

    parsed = _cfg.parse_proxy_list(raw)
    url = parsed[0] if parsed else raw.strip()
    if "://" not in url:
        url = "http://" + url
    u = urlparse(url)
    if not u.hostname:
        return None
    server = f"{u.scheme}://{u.hostname}" + (f":{u.port}" if u.port else "")
    cfg = {"server": server}
    if u.username:
        cfg["username"] = unquote(u.username)
    if u.password:
        cfg["password"] = unquote(u.password)
    return cfg


# ══════════════════════════════════════════════════════════════
# 账号配置
# ══════════════════════════════════════════════════════════════
def load_accounts(args) -> list[dict]:
    accounts: list[dict] = []
    if args.accounts:
        path = Path(args.accounts)
        if not path.is_file():
            raise SystemExit(f"账号文件不存在: {path}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            raise SystemExit(f"账号文件不是合法 JSON: {e}")
        items = data.get("accounts") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise SystemExit('账号文件格式应为数组，或 {"accounts": [...]}')
        for item in items:
            if not isinstance(item, dict) or not item.get("email"):
                continue
            if item.get("enabled") is False:
                continue
            accounts.append({
                "email": str(item["email"]).strip(),
                "label": str(item.get("label") or ""),
                "type": str(item.get("type") or "auto"),
                "proxy": str(item.get("proxy") or ""),
            })

    if args.email:
        accounts.append({
            "email": args.email.strip(),
            "label": args.label or "",
            "type": args.account_type or "auto",
            "proxy": args.proxy or "",
        })

    seen, unique = set(), []
    for acc in accounts:
        key = acc["email"].lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(acc)

    if not unique:
        raise SystemExit("没有可跑的账号：加 --accounts accounts.json 或 --email")
    return unique


# ══════════════════════════════════════════════════════════════
# 单账号盘点
# ══════════════════════════════════════════════════════════════
async def _read_portal(browser, email, account_type, args, cache):
    import config as _cfg
    from modules import catalog_api, catalog_reader

    state_file = None
    if args.cdp:
        ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
    else:
        state_file = snapshot_store.state_path(email)
        if not state_file.is_file():
            raise catalog_reader.InventoryError("请由管理员导入 Azure 登录会话。")
        ctx = await browser.new_context(
            viewport={"width": 1920, "height": 1080}, locale="en-US",
            timezone_id="America/New_York", storage_state=str(state_file),
        )
    page = None
    try:
        page = ctx.pages[0] if args.cdp and ctx.pages else await ctx.new_page()
        page.set_default_timeout(int(getattr(_cfg, "ELEMENT_TIMEOUT", 25000)))
        responses = []
        if cache is not None:
            def record_catalog(response):
                if response.url == catalog_api.BATCH_URL:
                    responses.append(response)
            page.on("response", record_catalog)

        _say("  🌐 打开 Azure Education → Software ...")
        await page.goto(_cfg.AZURE_EDU_SOFTWARE_URL, wait_until="domcontentloaded",
                        timeout=_cfg.PAGE_LOAD_TIMEOUT)
        _say("  📋 读取产品目录 ...")
        try:
            products = await catalog_reader.collect_products(page, timeout=args.ready_timeout)
        finally:
            if args.dump_dom:
                stamp = time.strftime("%Y%m%d_%H%M%S")
                out = mcfg.DOM_DUMP_DIR / f"{stamp}_{snapshot_store.account_key(email)}.html"
                try:
                    await catalog_reader.dump_dom(page, out)
                    _say(f"  🧾 DOM 已存: {out}")
                except Exception:
                    _say("  ⚠️  DOM 保存失败")
        await catalog_reader.verify_account(page, email)

        if not args.cdp:
            try:
                snapshot_store.save_state(email, await ctx.storage_state(indexed_db=True))
            except Exception:
                _say("  ⚠️  无法刷新本地登录会话")
        if cache is not None:
            session = await catalog_api.verify_response(
                responses, products, account_type, catalog_api.state_version(state_file),
            )
            if session is not None:
                cache[email] = session
        return products
    except Exception:
        if page is not None and catalog_reader.is_login_page(page):
            raise catalog_reader.SessionExpired from None
        raise
    finally:
        if not args.cdp:
            try:
                await ctx.close()
            except Exception:
                pass


async def run_account(browser, account: dict, args, notifier, *, open_browser=None) -> dict:
    """跑一个账号的完整流程，返回结果字典。"""
    import config as _cfg
    from modules import catalog_api, catalog_reader
    from modules.inventory_diff import (
        diff_snapshots,
        format_console,
        format_full_table,
        format_markdown,
    )

    email = account["email"]
    label = account.get("label") or ""
    started = time.time()
    result = {"email": email, "label": label, "ok": False, "error": "",
              "snapshot": None, "diff": None, "sent": []}

    _say("")
    _say(f"  ┌─ 账号 {email}" + (f"（{label}）" if label else ""))

    try:
        account_type = account.get("type") or "auto"
        cache = getattr(args, "catalog_cache", None) if open_browser is not None else None
        products = None
        if cache is not None:
            version = catalog_api.state_version(snapshot_store.state_path(email))
            products = await catalog_api.read_cached(cache, email, account_type, version)
        if products is None:
            if open_browser is not None:
                browser = await open_browser()
            products = await _read_portal(browser, email, account_type, args, cache)
        else:
            _say("  📋 已通过 Azure 目录接口核对清单。")
        summary = catalog_reader.summarize_products(products)
        now = time.localtime()
        snapshot = {
            "schema": mcfg.SNAPSHOT_SCHEMA,
            "account": email,
            "label": label,
            "account_type_declared": account_type,
            "captured_at": time.strftime("%Y-%m-%d %H:%M:%S", now),
            "captured_at_compact": time.strftime("%Y%m%d_%H%M%S", now),
            "source_url": _cfg.AZURE_EDU_SOFTWARE_URL,
            "products": products,
            "summary": summary,
            "elapsed_sec": round(time.time() - started, 1),
        }

        prev = snapshot_store.load_latest(email)
        legacy_baseline = prev is not None and prev.get("schema", 0) < mcfg.SNAPSHOT_SCHEMA
        diff = diff_snapshots(None if legacy_baseline else prev, snapshot)
        if legacy_baseline:
            diff["notes"].append("软件目录统计已更新，本次重新建立基线。")
        hist = snapshot_store.save_snapshot(email, snapshot)

        _say(f"  📊 产品条目 {summary['total']} 个")
        for bucket, count in summary["by_bucket"].items():
            _say(f"      · {mcfg.build_bucket_label(bucket)}: {count}")
        _say("  " + format_console(email, label, snapshot, diff).replace("\n", "\n  "))

        snapshot_store.append_event({
            "at": snapshot["captured_at"],
            "account": email,
            "label": label,
            "headline": diff["headline"],
            "severity": diff["severity"],
            "first_run": diff["first_run"],
            "total_prev": diff["total_prev"],
            "total_cur": diff["total_cur"],
            "added": [p["name"] for p in diff.get("added") or []],
            "removed": [p["name"] for p in diff.get("removed") or []],
            "snapshot": str(hist),
        })

        should_notify = diff["has_changes"] or (diff["first_run"] and args.notify_first_run)
        if should_notify and not args.no_notify:
            title = f"Azure 软件目录变动 · {email}"
            body = format_markdown(email, label, snapshot, diff)
            sent = notifier.notify(title, body, diff["severity"], {"account": email, "label": label})
            result["sent"] = sent
            if sent:
                _say(f"  📣 已通知: {', '.join(sent)}")
        elif diff["has_changes"]:
            _say("  🔇 变动已记录，但按 --no-notify 未推送")

        if args.verbose_table:
            _say("")
            _say(format_full_table(snapshot))

        result.update({"ok": True, "snapshot": snapshot, "diff": diff})

    except Exception as e:
        if isinstance(e, catalog_reader.SessionExpired):
            err = "Azure 登录会话已失效。"
            result["error_code"] = "session_expired"
        else:
            err = f"{type(e).__name__}: {e}"
        result["error"] = err
        _say(f"  ❌ 失败: {err}")
    _say(f"  └─ 用时 {time.time() - started:.1f}s")
    return result


# ══════════════════════════════════════════════════════════════
# 一轮：所有账号
# ══════════════════════════════════════════════════════════════
async def _launch_browser(pw, args, proxy_raw: str | None = None):
    """启动 Chromium（Playwright 的 proxy 只能挂在 browser 级，多代理要分别 launch）。"""
    import config as _cfg

    launch_kwargs = {
        "headless": bool(args.headless),
        "slow_mo": int(args.slow_mo),
        "args": ["--no-first-run"],
    }
    exe = _cfg.get_chromium_path()
    if exe and os.path.exists(exe):
        launch_kwargs["executable_path"] = exe
    proxy = _proxy_config(proxy_raw or args.proxy)
    if proxy:
        launch_kwargs["proxy"] = proxy
    browser = await pw.chromium.launch(**launch_kwargs)
    return browser, proxy


async def run_round(args, notifier, *, accounts=None, on_result=None) -> list[dict]:
    from playwright.async_api import async_playwright

    if accounts is None:
        accounts = load_accounts(args)
    if args.cdp and len(accounts) > 1:
        raise SystemExit("--cdp 只适合单账号（会共用同一个浏览器会话），请逐个跑")

    results: list[dict] = []
    async with AsyncExitStack() as stack:
        pw = None

        async def runtime():
            nonlocal pw
            if pw is None:
                pw = await stack.enter_async_context(async_playwright())
            return pw

        cdp_browser = None
        if args.cdp:
            pw = await runtime()
            cdp_browser = await pw.chromium.connect_over_cdp(args.cdp)
            _say(f"  🔗 已接管浏览器: {args.cdp}")

        shared = {"browser": None}

        try:
            for idx, account in enumerate(accounts, 1):
                _say(f"\n  ━━━ [{idx}/{len(accounts)}] {account['email']} ━━━")
                own_browser = None
                account_proxy = account.get("proxy")
                use_cache = (
                    getattr(args, "catalog_cache", None) is not None
                    and not (args.cdp or account_proxy or args.proxy or args.dump_dom)
                )

                async def open_browser():
                    nonlocal own_browser
                    if cdp_browser is not None:
                        return cdp_browser
                    instance = await runtime()
                    if getattr(args, "isolate_browser", False) or (account_proxy and account_proxy != args.proxy):
                        own_browser, proxy = await _launch_browser(instance, args, account_proxy)
                        if proxy:
                            _say(f"  🌐 该账号独立代理: {proxy['server']}")
                        return own_browser
                    if shared["browser"] is None:
                        shared["browser"], proxy = await _launch_browser(instance, args)
                        if proxy:
                            _say(f"  🌐 共享代理: {proxy['server']}")
                    return shared["browser"]

                try:
                    if use_cache:
                        scan = run_account(None, account, args, notifier, open_browser=open_browser)
                    else:
                        browser = await open_browser()
                        scan = run_account(browser, account, args, notifier)
                    res = await asyncio.wait_for(scan, timeout=float(args.account_timeout))
                except asyncio.TimeoutError:
                    res = {"email": account["email"], "label": account.get("label", ""),
                           "ok": False, "error": f"单账号超时（>{args.account_timeout}s）",
                           "snapshot": None, "diff": None, "sent": []}
                    _say(f"  ⏱️  {account['email']} 超时 [{args.account_timeout}s]")
                except Exception as exc:
                    res = {"email": account["email"], "label": account.get("label", ""),
                           "ok": False, "error": f"无法打开账号会话（{type(exc).__name__}）",
                           "snapshot": None, "diff": None, "sent": []}
                finally:
                    if own_browser is not None and not args.keep_open:
                        try:
                            await own_browser.close()
                        except Exception:
                            pass

                results.append(res)
                if on_result is not None:
                    on_result(res)

                if idx < len(accounts):
                    await asyncio.sleep(random.uniform(2.0, 4.0))
        finally:
            if shared["browser"] is not None and not args.keep_open:
                try:
                    await shared["browser"].close()
                except Exception:
                    pass
    return results


# ══════════════════════════════════════════════════════════════
# 报告 / 历史
# ══════════════════════════════════════════════════════════════
def write_report(results: list[dict], path: Path | None = None) -> Path:
    from modules.inventory_diff import format_full_table, format_markdown

    mcfg.ensure_dirs()
    path = path or (mcfg.REPORT_DIR / f"inventory_{time.strftime('%Y%m%d_%H%M%S')}.md")
    lines = [
        "# Azure Education 软件目录报告",
        "",
        f"- 生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 账号数：{len(results)}",
        f"- 成功：{sum(1 for r in results if r['ok'])}　失败：{sum(1 for r in results if not r['ok'])}",
        "",
    ]
    for r in results:
        lines.append(f"## {r['email']}" + (f"（{r['label']}）" if r.get("label") else ""))
        lines.append("")
        if not r["ok"]:
            lines.append(f"- ❌ 失败：{r['error']}")
            lines.append("")
            continue
        snap, diff = r["snapshot"], r["diff"]
        lines.append(format_markdown(r["email"], r.get("label", ""), snap, diff))
        lines.append("")
        lines.append("```")
        lines.append(format_full_table(snap))
        lines.append("```")
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def show_report() -> int:
    """离线查看：每账号 latest + 最近事件。"""
    from modules.inventory_diff import format_full_table

    mcfg.ensure_dirs()
    dirs = [d for d in mcfg.SNAPSHOT_DIR.iterdir() if d.is_dir()] if mcfg.SNAPSHOT_DIR.is_dir() else []
    if not dirs:
        _say("还没有任何快照，先跑一次 --once")
        return 1

    for d in sorted(dirs):
        latest = snapshot_store.load_latest_by_dir(d)
        if not latest:
            continue
        summary = latest.get("summary") or {}
        _say("")
        legacy = "，旧版统计" if latest.get("schema", 0) < mcfg.SNAPSHOT_SCHEMA else ""
        _say(f"  ┌─ {latest.get('account')}（{latest.get('captured_at')}，共 {summary.get('total', 0)} 项{legacy}）")
        for bucket, count in summary.get("by_bucket", {}).items():
            _say(f"  │   {mcfg.build_bucket_label(bucket)}: {count}")
        for line in format_full_table(latest).splitlines()[2:]:
            _say(f"  │   {line}")
        _say("  └─")

    events = snapshot_store.read_recent_events(20)
    if events:
        _say("")
        _say("  最近变动事件：")
        for ev in events:
            _say(f"    [{ev.get('at')}] {ev.get('account')}: {ev.get('headline')} "
                 f"({ev.get('total_prev')}→{ev.get('total_cur')})")
    return 0


def show_history(email: str) -> int:
    files = snapshot_store.list_snapshots(email, limit=50)
    if not files:
        _say(f"{email} 还没有历史快照")
        return 1
    _say(f"  {email} 历史快照 {len(files)} 份：")
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        summary = data.get("summary") or {}
        _say(f"    {data.get('captured_at')}  共 {summary.get('total', 0)} 项  {f.name}")
    return 0


# ══════════════════════════════════════════════════════════════
# main
# ══════════════════════════════════════════════════════════════
def main() -> int:
    global _LOG_STREAM
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(
        description="Azure Education Key 清单监测器（只数产品条目与类型，不提取 Key）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python monitor.py --accounts accounts.json --once\n"
            "  python monitor.py --accounts accounts.json --loop --interval 21600\n"
            "  python monitor.py --email a@x.com --cdp http://127.0.0.1:9222 --once\n"
            "  python monitor.py --report\n"
            "  python monitor.py --history a@x.com\n"
        ),
    )
    ap.add_argument("--accounts", help="账号配置文件（accounts.json）")
    ap.add_argument("--email", help="单账号邮箱")
    ap.add_argument("--label", help="单账号标签，如 server-only")
    ap.add_argument("--account-type", choices=["auto", "server-only", "with-components"], default="auto",
                    help="账号形态（仅作记录）")
    ap.add_argument("--proxy", help="代理，如 socks5://user:pass@1.2.3.4:1080")
    ap.add_argument("--cdp", help="接管已登录的 Chrome：http://127.0.0.1:9222")
    ap.add_argument("--headless", action="store_true", help="无头模式（默认有头，便于观察）")
    ap.add_argument("--slow-mo", default="0", help="每步操作延时毫秒")
    ap.add_argument("--keep-open", action="store_true", help="结束后不关浏览器")

    ap.add_argument("--once", action="store_true", help="跑一轮就退出（默认）")
    ap.add_argument("--loop", action="store_true", help="常驻循环")
    ap.add_argument("--interval", type=float, default=21600, help="循环间隔秒数，默认 21600（6 小时）")
    ap.add_argument("--jitter", type=float, default=0.08, help="循环抖动比例，默认 0.08")
    ap.add_argument("--rounds", type=int, default=0, help="循环模式最多跑几轮，0=无限")

    ap.add_argument("--dump-dom", action="store_true", help="保存列表 HTML 便于校准解析")
    ap.add_argument("--verbose-table", action="store_true", help="结束时打印完整清单")
    ap.add_argument("--ready-timeout", type=int, default=90, help="软件列表就绪等待秒数")
    ap.add_argument("--account-timeout", type=float, default=600, help="单账号总超时秒数")

    ap.add_argument("--notify-config", help="通知配置路径，默认 ./notify.json")
    ap.add_argument("--no-notify", action="store_true", help="只记录不推送")
    ap.add_argument("--notify-first-run", action="store_true", help="首次基线也推送")
    ap.add_argument("--json", action="store_true", help="结束时输出机器可读 JSON")

    ap.add_argument("--report", action="store_true", help="离线查看已有快照（不登录）")
    ap.add_argument("--history", metavar="EMAIL", help="查看某账号历史快照")

    args = ap.parse_args()
    _LOG_STREAM = sys.stderr if args.json else sys.stdout
    if args.loop and args.json and not args.rounds:
        ap.error("--loop --json 需要指定有限的 --rounds")
    mcfg.ensure_dirs()

    if args.report:
        return show_report()
    if args.history:
        return show_history(args.history)

    from modules.notifier import Notifier

    notify_cfg = mcfg.load_notify_config(args.notify_config)
    notifier = Notifier(notify_cfg)

    all_results: list[dict] = []
    any_success = False
    round_idx = 0
    while True:
        round_idx += 1
        _say(f"═══ 第 {round_idx} 轮盘点　{time.strftime('%Y-%m-%d %H:%M:%S')} ═══")
        try:
            results = asyncio.run(run_round(args, notifier))
        except KeyboardInterrupt:
            _say("  ⏹️  已取消")
            return 130
        if args.json:
            all_results.extend(results)
        any_success = any_success or any(result["ok"] for result in results)

        ok = [r for r in results if r["ok"]]
        bad = [r for r in results if not r["ok"]]
        _say("")
        _say(f"═══ 本轮完成：成功 {len(ok)}，失败 {len(bad)} ═══")

        report_path = write_report(results)
        _say(f"  📝 报告: {report_path}")

        if not args.loop:
            break
        if args.rounds and round_idx >= args.rounds:
            break
        sleep_s = max(60.0, args.interval * random.uniform(1 - args.jitter, 1 + args.jitter))
        _say(f"  😴 下一轮 {sleep_s / 60:.1f} 分钟后")
        try:
            time.sleep(sleep_s)
        except KeyboardInterrupt:
            _say("  ⏹️  已取消")
            break

    if args.json:
        payload = [
            {
                "email": r["email"],
                "label": r["label"],
                "ok": r["ok"],
                "error": r["error"],
                "headline": (r["diff"] or {}).get("headline", ""),
                "severity": (r["diff"] or {}).get("severity", ""),
                "total": ((r["snapshot"] or {}).get("summary") or {}).get("total"),
                "products": (r["snapshot"] or {}).get("products"),
                "added": (r["diff"] or {}).get("added"),
                "removed": (r["diff"] or {}).get("removed"),
                "by_bucket": ((r["snapshot"] or {}).get("summary") or {}).get("by_bucket", {}),
            }
            for r in all_results
        ]
        print(json.dumps(payload, ensure_ascii=False, indent=2))

    return 0 if any_success else 1


if __name__ == "__main__":
    raise SystemExit(main())
