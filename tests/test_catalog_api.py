import base64
import json
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import monitor
from modules import catalog_api, telegram


EMAIL = "test@example.invalid"
VERSION = (1, 2, 3)
PRODUCTS = [{"normalized": "windows server", "name": "Windows Server"}]
ACCOUNT = {"email": EMAIL, "type": "server-only"}


def payload(*rows):
    return {"errorID": 0, "messages": [], "value": {
        "products": [{"id": identity, "name": name} for identity, name in rows],
    }}


class CatalogApiTest(unittest.IsolatedAsyncioTestCase):
    async def test_calibration_requires_the_same_product_names_as_the_page(self):
        claims = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + 3600}).encode()).decode().rstrip("=")
        authorization = f"Bearer example.{claims}.example"
        request = SimpleNamespace(method="POST", post_data_json=catalog_api.CATALOG_REQUEST,
                                  header_value=AsyncMock(return_value=authorization))
        response = SimpleNamespace(status=200, request=request, json=AsyncMock(return_value=payload(
            (1, "Windows Server"), catalog_api.PORTAL_HIDDEN_PRODUCT,
        )))
        session = await catalog_api.verify_response([response], PRODUCTS, ACCOUNT["type"], VERSION)
        self.assertEqual(session.products, PRODUCTS)
        self.assertNotIn(authorization, repr(session))
        response.json.return_value = payload((1, "Windows Server"), (2, "Another product"))
        self.assertIsNone(await catalog_api.verify_response([response], PRODUCTS, ACCOUNT["type"], VERSION))

    async def test_expiration_new_session_and_unauthorized_evict_cached_token(self):
        for expiry, version, should_request in (
            (time.time() - 1, VERSION, False),
            (time.time() + 3600, (4, 5, 6), False),
            (time.time() + 3600, VERSION, True),
        ):
            with self.subTest(expiry=expiry, version=version):
                cache = {EMAIL: catalog_api.CatalogSession("test", expiry, ACCOUNT["type"], VERSION, PRODUCTS)}
                with patch.object(catalog_api, "_request_names", return_value=None) as request:
                    self.assertIsNone(await catalog_api.read_cached(cache, EMAIL, ACCOUNT["type"], version))
                self.assertEqual(request.called, should_request)
                self.assertNotIn(EMAIL, cache)

    async def test_valid_cached_catalog_skips_playwright(self):
        cache = {EMAIL: catalog_api.CatalogSession("test", time.time() + 3600, ACCOUNT["type"], VERSION, PRODUCTS)}
        args = SimpleNamespace(cdp=None, proxy=None, dump_dom=False, catalog_cache=cache, account_timeout=5)
        with (patch("playwright.async_api.async_playwright") as playwright,
              patch.object(catalog_api, "state_version", return_value=VERSION),
              patch.object(catalog_api, "_request_names", return_value={"windows server"}),
              patch.object(monitor, "run_account", wraps=monitor.run_account),
              patch.object(monitor.snapshot_store, "load_latest", return_value=None),
              patch.object(monitor.snapshot_store, "save_snapshot", return_value="test"),
              patch.object(monitor.snapshot_store, "append_event"),
              patch("modules.catalog_reader.summarize_products", return_value={
                  "total": 1, "by_bucket": {}, "by_category": {}, "bucket_labels": {},
              }),
              patch("modules.inventory_diff.format_console", return_value="test")):
            args.no_notify = True
            args.notify_first_run = False
            args.verbose_table = False
            result, = await monitor.run_round(args, None, accounts=[ACCOUNT])
        self.assertTrue(result["ok"], result.get("error"))
        playwright.assert_not_called()

    async def test_changed_or_failed_api_does_not_save_a_snapshot_or_report_removal(self):
        for response in ({"unexpected product"}, catalog_api.InventoryError("HTTP 503")):
            with self.subTest(response=response):
                cache = {EMAIL: catalog_api.CatalogSession("test", time.time() + 3600, ACCOUNT["type"], VERSION, PRODUCTS)}
                args = SimpleNamespace(cdp=None, proxy=None, dump_dom=False, catalog_cache=cache, account_timeout=5)
                request = Mock(side_effect=[response])
                with (patch("playwright.async_api.async_playwright") as playwright,
                      patch.object(catalog_api, "state_version", return_value=VERSION),
                      patch.object(catalog_api, "_request_names", request),
                      patch.object(monitor.snapshot_store, "save_snapshot") as save):
                    result, = await monitor.run_round(args, None, accounts=[ACCOUNT])
                playwright.assert_not_called()
                save.assert_not_called()
                self.assertFalse(result["ok"])
                self.assertIsNone(result["diff"])
                self.assertIn("扫描失败", telegram.scan_messages(result, "纯 Server")[0])

    def test_error_empty_and_malformed_catalogs_are_rejected(self):
        cases = [payload(), payload((1, None)), {**payload((1, "Windows Server")), "errorID": 401}]
        for response in cases:
            with self.subTest(response=response), self.assertRaises(catalog_api.InventoryError):
                catalog_api.catalog_names(response)
