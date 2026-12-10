from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import monitor
import server
from modules import telegram
from modules.inventory_diff import diff_snapshots
from utils import snapshot_store


class IsolatedScanTest(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_accounts_do_not_require_a_proxy(self):
        accounts = [{"email": "first@example.com"}, {"email": "second@example.com"}]
        args = SimpleNamespace(cdp=None, proxy=None, isolate_browser=True, account_timeout=5, keep_open=False)
        browser = SimpleNamespace(close=AsyncMock())
        result = {"email": accounts[1]["email"], "ok": True}
        with patch("playwright.async_api.async_playwright"), patch.object(monitor, "_launch_browser", new_callable=AsyncMock) as launch, \
                patch.object(monitor, "run_account", new_callable=AsyncMock) as scan, \
                patch.object(monitor.asyncio, "sleep", new_callable=AsyncMock):
            launch.side_effect = [RuntimeError("browser failed"), (browser, None)]
            scan.return_value = result
            first, second = await monitor.run_round(args, None, accounts=accounts)

        self.assertEqual([call.args[-1] for call in launch.await_args_list], [None, None])
        self.assertEqual(first["email"], accounts[0]["email"])
        self.assertFalse(first["ok"])
        self.assertEqual(second, result)
        scan.assert_awaited_once_with(browser, accounts[1], args, None)
        browser.close.assert_awaited_once()


class AccountDeletionTest(unittest.TestCase):
    def test_delete_requires_admin_and_csrf_and_keeps_history(self):
        email = "fixture@example.com"
        with TemporaryDirectory() as directory:
            directory = Path(directory)
            with patch.multiple(server.mcfg, STATE_DIR=directory / "state", SNAPSHOT_DIR=directory / "snapshots"):
                service = server.MonitorService(directory)
                service.save_settings(accounts={email: {"email": email, "type": "server-only", "enabled": True}})
                service.record_status(email, True, "")
                server.write_json(directory / "admin.json", {"secret": "fixture", "username": "admin"})
                state = snapshot_store.state_path(email)
                server.write_json(state, {"cookies": [], "origins": []})
                history = snapshot_store.save_snapshot(email, {"summary": {"total": 2}})
                admin = server.create_app(directory, service=service).test_client()
                public = server.create_public_app(service).test_client()
                url = "/accounts/delete"

                self.assertEqual(public.post(url).status_code, 404)
                self.assertEqual(admin.post(url, data={"email": email}).status_code, 302)
                with admin.session_transaction() as session:
                    session.update(administrator=True, csrf="fixture-token")
                self.assertEqual(admin.post(url, data={"email": email}).status_code, 403)
                request = {"email": email, "csrf": "fixture-token"}

                service.scanning.add(email)
                self.assertEqual(admin.post(url, data=request).status_code, 302)
                self.assertTrue(state.exists())
                service.scanning.clear()
                self.assertEqual(admin.post(url, data=request).status_code, 302)
                self.assertFalse(state.exists())
                self.assertTrue(history.exists())
                self.assertNotIn(email, service.status)
                self.assertNotIn(email, server.MonitorService(directory).settings["accounts"])
                self.assertNotIn("账号 01".encode(), public.get("/").data)


class PublicCatalogTest(unittest.TestCase):
    def test_anonymous_page_shows_the_last_catalog_with_product_names_only(self):
        email = "fixture@example.com"
        with TemporaryDirectory() as directory:
            directory = Path(directory)
            with patch.multiple(server.mcfg, STATE_DIR=directory / "state", SNAPSHOT_DIR=directory / "snapshots"):
                service = server.MonitorService(directory)
                service.save_settings(accounts={email: {"email": email, "label": "private label",
                                                         "type": "server-only", "enabled": True}})
                server.write_json(snapshot_store.state_path(email), {"cookies": [], "origins": []})
                snapshot_store.save_snapshot(email, {
                    "account": email,
                    "summary": {"total": 1},
                    "products": [{"name": "Windows Server <Preview>", "source": "private source"}],
                })
                service.record_status(email, False, "private scan error")

                response = server.create_public_app(service).test_client().get("/")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertIn(b"<details open>", response.data)
        self.assertIn(b"<li>Windows Server &lt;Preview&gt;</li>", response.data)
        for private in (email, "private label", "private scan error", "private source"):
            self.assertNotIn(private.encode(), response.data)

    def test_anonymous_change_history_is_per_account_and_skips_baselines(self):
        first, second = "first@example.com", "second@example.com"
        with TemporaryDirectory() as directory:
            directory = Path(directory)
            with patch.multiple(server.mcfg, STATE_DIR=directory / "state", SNAPSHOT_DIR=directory / "snapshots",
                                EVENTS_FILE=directory / "events.jsonl"):
                service = server.MonitorService(directory)
                service.save_settings(accounts={email: {"email": email, "type": "server-only", "enabled": True}
                                                for email in (first, second)})
                client = server.create_public_app(service).test_client()
                baseline = {"account": first, "at": "2026-12-03 07:00:00", "added": ["Baseline product"], "removed": []}
                events = [
                    {**baseline, "severity": "info"},
                    {**baseline, "first_run": True, "added": ["New baseline product"]},
                    {**baseline, "first_run": False, "added": []},
                    {"account": first, "at": "2026-12-04 07:00:00", "severity": "warn", "added": ["Older addition"]},
                    {"account": second, "at": "2026-12-05 07:00:00", "first_run": False, "removed": ["Second removal"]},
                ]
                for event in events:
                    snapshot_store.append_event(event)
                self.assertNotIn(b"New addition", client.get("/").data)
                snapshot_store.append_event({"account": first, "at": "2026-12-06 07:00:00", "first_run": False,
                                             "added": ["New addition"], "removed": ["Old removal"],
                                             "label": "private label", "snapshot": "private path"})
                response = client.get("/")

        first_card, second_card = response.data.split(b'<article class="account">')[1:]
        self.assertLess(first_card.index(b"New addition"), first_card.index(b"Older addition"))
        self.assertIn(b"Old removal", first_card)
        self.assertIn(b"2026-12-06 07:00:00", first_card)
        self.assertIn(b"Second removal", second_card)
        self.assertNotIn(b"Second removal", first_card)
        self.assertNotIn(b"New addition", second_card)
        for private in (first, second, "private label", "private path", "Baseline product", "New baseline product"):
            self.assertNotIn(private.encode(), response.data)


class TelegramChangeTest(unittest.TestCase):
    def test_scan_failure_includes_the_reason_without_the_request_url(self):
        result = {"label": "Fixture", "email": "fixture@example.com", "ok": False,
                  "error": "软件目录未加载 https://example.com/redirect?state=private\nprivate debug detail"}
        message, = telegram.scan_messages(result, "带单组件")
        self.assertIn("扫描失败", message)
        self.assertIn("Fixture · 带单组件", message)
        self.assertIn("软件目录未加载", message)
        self.assertNotIn("private", message)

    def test_round_error_alerts_only_accounts_without_a_scan_result(self):
        first, second = "first@example.com", "second@example.com"
        with TemporaryDirectory() as directory:
            directory = Path(directory)
            service = server.MonitorService(directory)
            service.save_settings(accounts={address: {"email": address, "type": "server-only", "enabled": True}
                                            for address in (first, second)}, telegram_token="fixture", telegram_chat="42")

            async def partial_round(_, notifier, *, accounts, on_result):
                on_result({"email": first, "label": "", "ok": True, "error": "", "diff": {}})
                raise RuntimeError("private detail")

            with patch.object(server.mcfg, "STATE_DIR", directory / "state"):
                for address in (first, second):
                    server.write_json(snapshot_store.state_path(address), {})
                with patch.object(monitor, "run_round", side_effect=partial_round), \
                        patch.object(service.wake_scan, "wait", side_effect=StopIteration):
                    with self.assertRaises(StopIteration):
                        service.scan_forever()

            self.assertTrue(service.status[first]["ok"])
            self.assertFalse(service.status[second]["ok"])
            message_file, = (directory / "outbox").glob("*.json")
            message = server.read_json(message_file, {})["text"]
            self.assertIn(second, message)
            self.assertNotIn(first, message)

    def test_same_total_replacement_queues_and_dispatches(self):
        previous = {"products": [{"name": "Old product"}]}
        current = {"products": [{"name": "New product"}]}
        account = {"label": "Fixture", "email": "fixture@example.com", "ok": True}
        result = {**account, "diff": diff_snapshots(previous, current)}
        messages = telegram.change_messages(result, "测试分组")
        self.assertEqual(len(messages), 1)
        for text in ("1 → 1", "新增 · New product", "移除 · Old product"):
            self.assertIn(text, messages[0])
        for unchanged in ({**account, "diff": diff_snapshots(current, current)},
                          {**account, "diff": diff_snapshots(None, current)}, {**result, "ok": False}):
            self.assertEqual(telegram.change_messages(unchanged, "测试分组"), [])

        with TemporaryDirectory() as directory:
            service = server.MonitorService(Path(directory))
            service.save_settings(telegram_token="fixture-token", telegram_chat="42")
            service.enqueue(messages)
            with patch.object(telegram, "send_message", new_callable=Mock) as send, \
                    patch.object(service.wake_notifications, "wait", side_effect=StopIteration):
                with self.assertRaises(StopIteration):
                    service.deliver_forever()
                send.assert_called_once_with("fixture-token", "42", messages[0])
            self.assertEqual(list((Path(directory) / "outbox").glob("*.json")), [])
