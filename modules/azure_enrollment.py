"""Sign in to an authorized Azure account through Microsoft's official UI."""

import asyncio
import re
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError, async_playwright

from modules.catalog_reader import InventoryError, verify_account

LOGIN_HOSTS = {"login.microsoftonline.com", "login.microsoft.com", "login.live.com"}
ACTIVE_FIELD = ':not([aria-hidden="true"], [aria-hidden="true"] *, [tabindex="-1"]):visible'
EMAIL_FIELD = ':is(input[name="loginfmt"], input[type="email"])' + ACTIVE_FIELD
PASSWORD_FIELD = ':is(input[name="passwd"], #i0118)' + ACTIVE_FIELD
CODE_FIELD = (':is(input[name="otc"], #idTxtBx_SAOTCC_OTC, #idTxtBx_OTC, '
              'input[name="VerificationCode"], input[autocomplete="one-time-code"])' + ACTIVE_FIELD)
NEXT = 'input[type="submit"]:visible, button[type="submit"]:visible'


class EnrollmentError(InventoryError):
    """Use a fixed reason code so credentials and Microsoft responses stay out of logs."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


async def error_visible(page, selector):
    return any(text.strip() for text in await page.locator(selector).all_inner_texts())


async def submit(page, field, value, *, code=False):
    host = urlsplit(page.url)
    if host.scheme != "https" or host.hostname not in LOGIN_HOSTS:
        raise EnrollmentError("unexpected_page")
    selector = "#idSubmit_SAOTCC_Continue:visible" if code else "#idSIButton9:visible"
    submit_button = page.locator(selector).first
    if not await submit_button.is_visible():
        submit_button = page.locator(NEXT).first
    await field.fill(value, timeout=3000)
    if urlsplit(page.url).hostname != host.hostname:
        raise EnrollmentError("unexpected_page")
    await submit_button.click(timeout=3000)


async def sign_in(portal_url, email, password, set_stage, take_code, wants_code=lambda: False):
    """Perform standard sign-in. OTP codes, if needed, come from the administrator."""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        phase = "open_login"
        try:
            context = await browser.new_context(locale="en-US")
            page = await context.new_page()
            await page.goto(portal_url, wait_until="domcontentloaded", timeout=30000)
            email_sent = password_sent = False
            choose_code = other_method_used = postponed_enrollment = False
            last_prompt = 0.0
            last_email = last_password = last_code = 0.0
            loop = asyncio.get_running_loop()
            async with asyncio.timeout(240):
                while True:
                    current = urlsplit(page.url)
                    if current.scheme != "https":
                        if page.url == "about:blank" and not email_sent:
                            await asyncio.sleep(0.5)
                            continue
                        raise EnrollmentError("unexpected_page")
                    if current.hostname == "portal.azure.com":
                        if password_sent:
                            phase = "verify_portal"
                        try:
                            await verify_account(page, email)
                        except InventoryError:
                            pass
                        except PlaywrightError as exc:
                            if "Execution context was destroyed" not in str(exc):
                                raise
                        else:
                            return await context.storage_state(indexed_db=True)
                    elif current.hostname in LOGIN_HOSTS:
                        user_field = page.locator(EMAIL_FIELD).first
                        password_field = page.locator(PASSWORD_FIELD).first
                        code_field = page.locator(CODE_FIELD).first
                        now = loop.time()
                        if not email_sent:
                            phase = "find_email"
                            if await user_field.is_visible() and await user_field.is_editable():
                                await submit(page, user_field, email)
                                email_sent = True
                                last_email = loop.time()
                        elif not password_sent:
                            phase = "find_password"
                            if now - last_email >= 1:
                                email_editable = await user_field.is_visible() and await user_field.is_editable()
                                if email_editable and await error_visible(page, "#usernameError:visible, #i0116Error:visible"):
                                    raise EnrollmentError("email_rejected")
                                if (not email_editable and await password_field.is_visible()
                                        and await password_field.is_editable()):
                                    await submit(page, password_field, password)
                                    password = ""
                                    password_sent = True
                                    last_password = loop.time()
                                    phase = "verify_login"
                                    set_stage("verification")
                        elif await code_field.is_visible():
                            phase = "enter_code"
                            if loop.time() - last_code >= 4:
                                set_stage("code")
                                code = take_code()
                                if code:
                                    await submit(page, code_field, code, code=True)
                                    last_code = loop.time()
                                    set_stage("verification")
                        elif now - last_prompt >= 3 and (current.path.lower().endswith("/kmsi") or
                                await page.get_by_text("Stay signed in?", exact=False).first.is_visible()):
                            phase = "return_portal"
                            keep_session = page.locator('#idSIButton9:visible, input[value="Yes"]:visible').first
                            if not await keep_session.is_visible():
                                keep_session = page.get_by_role("button", name="Yes", exact=True).first
                            if await keep_session.is_visible():
                                await keep_session.click(timeout=3000)
                                last_prompt = loop.time()
                        elif await page.get_by_text(
                                re.compile(r"^Let['’]s keep your account secure$", re.I), exact=False
                        ).first.is_visible():
                            phase = "additional_setup"
                            not_now = page.get_by_text("Not now", exact=True).first
                            if not postponed_enrollment and await not_now.is_visible():
                                await not_now.click(timeout=3000)
                                postponed_enrollment = True
                        elif password_sent:
                            if (now - last_password >= 1 and await password_field.is_visible()
                                    and await error_visible(page, "#passwordError:visible, #i0118Error:visible")):
                                raise EnrollmentError("password_rejected")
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
                    elif current.hostname:
                        if current.hostname == "mysignins.microsoft.com":
                            raise EnrollmentError("additional_setup")
                        raise EnrollmentError("external_provider")
                    await asyncio.sleep(0.5)
        except TimeoutError as exc:
            raise EnrollmentError(phase) from exc
        except PlaywrightError as exc:
            raise EnrollmentError(phase) from exc
        finally:
            await browser.close()
