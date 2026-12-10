"""Sign in to an authorized Azure account through Microsoft's official UI."""

import asyncio
import re
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError, async_playwright

from modules.catalog_reader import InventoryError, verify_account

LOGIN_HOSTS = {"login.microsoftonline.com", "login.microsoft.com", "login.live.com"}
EMAIL_FIELD = 'input[name="loginfmt"]:visible, input[type="email"]:visible'
PASSWORD_FIELD = 'input[name="passwd"]:visible, #i0118:visible'
CODE_FIELD = ('input[name="otc"]:visible, #idTxtBx_SAOTCC_OTC:visible, '
              'input[autocomplete="one-time-code"]:visible')
NEXT = '#idSIButton9:visible, #idSubmit_SAOTCC_Continue:visible, input[type="submit"]:visible, button[type="submit"]:visible'


async def submit(page, field, value):
    host = urlsplit(page.url)
    if host.scheme != "https" or host.hostname not in LOGIN_HOSTS:
        raise InventoryError("Microsoft sign-in page changed during authentication.")
    submit_button = page.locator(NEXT).first
    await field.fill(value, timeout=3000)
    if urlsplit(page.url).hostname != host.hostname:
        raise InventoryError("Microsoft sign-in page changed before submission.")
    await submit_button.click(timeout=3000)


async def sign_in(portal_url, email, password, set_stage, take_code, wants_code=lambda: False):
    """Perform standard sign-in. OTP codes, if needed, come from the administrator."""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            context = await browser.new_context(locale="en-US")
            page = await context.new_page()
            await page.goto(portal_url, wait_until="domcontentloaded", timeout=30000)
            email_sent = password_sent = prompt_declined = False
            choose_code = other_method_used = False
            last_code = 0.0
            loop = asyncio.get_running_loop()
            async with asyncio.timeout(240):
                while True:
                    current = urlsplit(page.url)
                    if current.scheme != "https":
                        raise InventoryError("Azure sign-in reached an unexpected page.")
                    if current.hostname == "portal.azure.com":
                        try:
                            await verify_account(page, email)
                        except InventoryError:
                            pass
                        except PlaywrightError as exc:
                            if "Execution context was destroyed" not in str(exc):
                                raise
                        else:
                            return await context.storage_state()
                    elif current.hostname in LOGIN_HOSTS:
                        user_field = page.locator(EMAIL_FIELD).first
                        password_field = page.locator(PASSWORD_FIELD).first
                        code_field = page.locator(CODE_FIELD).first
                        if await user_field.is_visible() and not email_sent:
                            await submit(page, user_field, email)
                            email_sent = True
                        elif await password_field.is_visible() and not password_sent:
                            await submit(page, password_field, password)
                            password = ""
                            password_sent = True
                            set_stage("verification")
                        elif await code_field.is_visible():
                            if loop.time() - last_code >= 4:
                                set_stage("code")
                                code = take_code()
                                if code:
                                    await submit(page, code_field, code)
                                    last_code = loop.time()
                                    set_stage("verification")
                        elif not prompt_declined and await page.get_by_text("Stay signed in?", exact=False).first.is_visible():
                            no_button = page.locator('#idBtn_Back:visible, #declineButton:visible').first
                            if await no_button.is_visible():
                                await no_button.click(timeout=3000)
                                prompt_declined = True
                        elif password_sent:
                            use_code = page.get_by_text("Use a verification code", exact=True).first
                            other_method = page.get_by_text(
                                re.compile(r"^I can['’]t use my Microsoft Authenticator app right now\.?$", re.I)
                            ).first
                            code_available = await use_code.is_visible()
                            other_available = not other_method_used and await other_method.is_visible()
                            can_choose = code_available or other_available
                            choose_code = choose_code or wants_code()
                            if choose_code and can_choose:
                                if code_available:
                                    await use_code.click(timeout=3000)
                                    choose_code = False
                                else:
                                    await other_method.click(timeout=3000)
                                    other_method_used = True
                                await asyncio.sleep(0.5)
                                continue
                            number_box = page.locator('#idRichContext_DisplaySign:visible').first
                            number = (await number_box.inner_text()).strip() if await number_box.is_visible() else ""
                            set_stage("verification", number if re.fullmatch(r"[0-9]{2,3}", number) else None,
                                      can_choose)
                        errors = await page.locator("#usernameError:visible, #passwordError:visible").all_inner_texts()
                        if any(message.strip() for message in errors):
                            raise InventoryError("Microsoft did not accept the username or password.")
                    elif current.hostname:
                        raise InventoryError("This account requires sign-in through another identity provider.")
                    await asyncio.sleep(0.5)
        except PlaywrightError as exc:
            raise InventoryError("Unable to finish the Microsoft sign-in flow.") from exc
        finally:
            await browser.close()
