from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import monitor
import server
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
