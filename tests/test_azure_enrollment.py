import asyncio
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import Browser

import monitor  # Locates the installed browser before Playwright starts.
from modules.azure_enrollment import sign_in


class AzureEnrollmentTest(unittest.IsolatedAsyncioTestCase):
    async def test_ignores_offscreen_fields_from_other_sign_in_steps(self):
        email = "fixture@example.test"
        original_context = Browser.new_context
        forms = []

        async def isolated_context(browser, **options):
            context = await original_context(browser, **options)

            async def fixture(route):
                address = urlsplit(route.request.url)
                # Route all requests locally, including those with official hostnames.
                pages = {
                    ("portal.azure.com", "/start"):
                        '<script>location.href="https://login.microsoftonline.com/fixture-email"</script>',
                    ("login.microsoftonline.com", "/fixture-email"):
                        '<form action="/fixture-password"><input type="email" name="loginfmt">'
                        '<input name="passwd" aria-hidden="true" tabindex="-1">'
                        '<button type="submit">Next</button></form>',
                    ("login.microsoftonline.com", "/fixture-password"):
                        '<form action="/fixture-code">'
                        '<input name="loginfmt" aria-hidden="true" tabindex="-1">'
                        '<input type="password" name="passwd"><button type="submit">Sign in</button></form>',
                    ("login.microsoftonline.com", "/fixture-code"):
                        '<form action="/optional-proof">'
                        '<input name="otc" autocomplete="one-time-code"><button type="submit">Verify</button></form>',
                    ("login.microsoftonline.com", "/optional-proof"):
                        "<h1>Let's keep your account secure</h1>"
                        '<a href="/kmsi?optional=not-now">Not now</a>',
                    ("login.microsoftonline.com", "/kmsi"):
                        '<h1>Stay signed in?</h1><form action="https://portal.azure.com/signed">'
                        '<input type="submit" name="persist" id="idBtn_Back" value="No">'
                        '<input type="submit" name="persist" id="idSIButton9" value="Yes"></form>',
                    ("portal.azure.com", "/signed"):
                        f'<button aria-label="Account menu Currently signed in as {email}, under Test tenant">Account</button>',
                }
                body = pages.get((address.hostname, address.path))
                if body is None:
                    await route.abort()
                    return
                forms.append(parse_qs(address.query))
                headers = {"Set-Cookie": "fixture=ok; Secure; Path=/"} if address.path == "/signed" else {}
                await route.fulfill(status=200, content_type="text/html", headers=headers, body=body)

            await context.route("**/*", fixture)
            return context

        with patch.object(Browser, "new_context", new=isolated_context):
            state = await asyncio.wait_for(sign_in("https://portal.azure.com/start", email, "fixture-password",
                                                   lambda *_: None, lambda: "123456"), 15)

        self.assertEqual(forms[2:], [{"loginfmt": [email]}, {"passwd": ["fixture-password"]},
                                    {"otc": ["123456"]}, {"optional": ["not-now"]}, {"persist": ["Yes"]}])
        self.assertTrue(any(cookie["name"] == "fixture" for cookie in state["cookies"]))
