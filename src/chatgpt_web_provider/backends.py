from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from pathlib import Path

from . import context_recovery as cr
from .config import Settings
from .models import ChatMessage, CompletionResult


COMPOSER = "#prompt-textarea, div[contenteditable='true']"
CHOICE_SCREEN = "[data-paragen-scroll-root]"
STOP_BUTTON = "button[aria-label*='Stop'], button[data-testid*='stop']"


def _visible(page, selector: str):
    """ChatGPT keeps previous pages mounted but hidden; match only what is shown."""
    return page.locator(selector).locator("visible=true")


class Backend(ABC):
    def __init__(self, settings: Settings):
        self.settings = settings

    @abstractmethod
    async def complete(self, messages: list[ChatMessage], model: str | None = None, new_session: bool = False, level: str | None = None) -> CompletionResult:
        raise NotImplementedError

    async def health(self) -> dict:
        return {"ok": True, "backend": self.settings.backend}


class MockBackend(Backend):
    async def complete(self, messages: list[ChatMessage], model: str | None = None, new_session: bool = False, level: str | None = None) -> CompletionResult:
        last_user = next((m.text() for m in reversed(messages) if m.role == "user"), "")
        text = f"[mock:{self.settings.model_id}] {last_user}"
        return CompletionResult(text=text, model=model or self.settings.model_id, level=level, prompt_tokens=sum(len(m.text().split()) for m in messages), completion_tokens=len(text.split()))


class BrowserBackend(Backend):
    """Browser-backed ChatGPT.com worker.

    This intentionally keeps the first implementation conservative. It launches a
    persistent Chromium profile and drives ChatGPT through Playwright. Real
    production use should pin selectors with browser-level regression tests.
    """

    def __init__(self, settings: Settings):
        super().__init__(settings)
        self._lock = asyncio.Lock()
        self._playwright = None
        self._context = None
        self._page = None
        # Model/level already applied to the current chat; avoids reopening menus.
        self._applied_preferences = None

    async def _ensure_page(self):
        if self._page:
            return self._page
        try:
            from playwright.async_api import async_playwright
        except Exception as exc:  # pragma: no cover - depends on optional browser env
            raise RuntimeError("playwright is not installed") from exc

        Path(self.settings.profile_dir).mkdir(parents=True, exist_ok=True)
        self._playwright = await async_playwright().start()
        self._context = await self._playwright.chromium.launch_persistent_context(
            self.settings.profile_dir,
            headless=self.settings.headless,
            # A visible window sizes the page itself, so nothing is cut off.
            viewport={"width": 1400, "height": 1000} if self.settings.headless else None,
            no_viewport=not self.settings.headless,
            args=["--disable-blink-features=AutomationControlled"],
        )
        self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()
        await self._page.goto("https://chatgpt.com/", wait_until="domcontentloaded", timeout=60_000)
        return self._page

    async def complete(self, messages: list[ChatMessage], model: str | None = None, new_session: bool = False, level: str | None = None) -> CompletionResult:
        async with self._lock:
            page = await self._ensure_page()
            prompt = self._render_prompt(messages)
            if "log in" in (await page.title()).lower():
                raise RuntimeError("ChatGPT browser profile is not logged in; run setup with a visible browser first")
            if self.settings.auto_context_recovery:
                text = await self._complete_with_recovery(page, prompt, model or self.settings.model_id, new_session, level)
                return CompletionResult(text=text, model=model or self.settings.model_id, level=level)
            if new_session:
                await self._start_new_session(page)
            await self._apply_preferences(page, model or self.settings.model_id, level)
            await self._resolve_response_choice(page)

            composer = page.locator("#prompt-textarea, div[contenteditable='true']").last
            await composer.wait_for(timeout=30_000)
            await composer.fill(prompt)
            await page.keyboard.press("Enter")
            await self._wait_until_idle(page)
            await self._resolve_response_choice(page)
            text = await self._extract_last_answer(page)
            return CompletionResult(text=text, model=model or self.settings.model_id, level=level)

    async def _complete_with_recovery(self, page, prompt: str, model: str, new_session: bool, level: str | None) -> str:
        """Send the prompt; if the chat is full, press "New chat" and send it again.

        ChatGPT carries a summary of the old conversation into the new one.
        """
        if new_session:
            await self._open_new_chat(page)
        await self._prepare_chat(page, model, level)
        try:
            return await self._run_turn(page, prompt)
        except cr.ContextExhausted:
            cr.log_event("context_exhausted_detected", logging.WARNING, prompt_chars=len(prompt))

        try:
            text = await self._recover(page, prompt, model, level)
        except cr.ProviderError as exc:
            cr.log_event("recovery_failed", logging.ERROR, code=exc.code)
            raise
        except Exception as exc:
            cr.log_event("recovery_failed", logging.ERROR, error=exc.__class__.__name__, detail=str(exc)[:300])
            raise cr.ProviderError(f"context window recovery failed: {cr.redact_secret(str(exc))[:300]}", "context_recovery_failed") from exc
        cr.log_event("recovery_succeeded", answer_chars=len(text))
        return text

    async def _recover(self, page, prompt: str, model: str, level: str | None) -> str:
        for attempt in range(1, self.settings.context_recovery_max_attempts + 1):
            if not await self._continue_in_new_chat(page):
                raise cr.ContextExhausted('context window is full and ChatGPT offers no "New chat" button')
            cr.log_event("new_conversation_created", attempt=attempt)
            await self._prepare_chat(page, model, level)
            cr.log_event("original_request_retried", attempt=attempt, prompt_chars=len(prompt))
            try:
                return await self._run_turn(page, prompt)
            except cr.ContextExhausted:
                cr.log_event("context_exhausted_after_retry", logging.WARNING, attempt=attempt)
        raise cr.ContextExhausted("context window is still full after recovery; shorten the request")

    async def _prepare_chat(self, page, model: str, level: str | None) -> None:
        if self._applied_preferences == (model, level):
            return
        await self._apply_preferences(page, model, level)
        # Close a menu that an unsuccessful selection may have left open.
        await page.keyboard.press("Escape")
        self._applied_preferences = (model, level)

    async def _open_new_chat(self, page) -> None:
        self._applied_preferences = None
        await self._start_new_session(page)
        if (await self._assistant_state(page))[0]:
            raise RuntimeError("could not create a new ChatGPT conversation")

    async def _continue_in_new_chat(self, page) -> bool:
        """Click "New chat" on the context-full banner. False if there is no such button."""
        banner = page.locator("aside[role='status'], aside[aria-live]").filter(has_text="Context window full")
        button = banner.get_by_role("button", name="New chat", exact=True).locator("visible=true")
        if not await button.count():
            return False
        await button.first.click(timeout=10_000)
        self._applied_preferences = None
        divider = page.get_by_text("Continued from").locator("visible=true")
        for _ in range(120):
            await page.wait_for_timeout(500)
            fresh = await divider.count() or not await _visible(page, cr.ASSISTANT_TURN).count()
            if fresh and not await button.count() and await _visible(page, COMPOSER).count():
                await page.wait_for_timeout(1000)
                return True
        raise RuntimeError("the New chat button did not open a new conversation")

    @staticmethod
    async def _turn_text(turn) -> str:
        body = turn.locator(cr.MESSAGE_BODY)
        if await body.count():
            return "\n".join(await body.all_inner_texts()).strip()
        # Current layout without a body yet: only headings and status text.
        if await turn.get_attribute("data-content-search-unit-key"):
            return ""
        return (await turn.inner_text()).strip()

    @classmethod
    async def _assistant_state(cls, page) -> tuple[str, str]:
        """(identity, text) of the last assistant turn; ("", "") if there is none."""
        turns = _visible(page, cr.ASSISTANT_TURN)
        count = await turns.count()
        if not count:
            return "", ""
        last = turns.nth(count - 1)
        # The turn key survives list virtualization; the count may not.
        key = await last.get_attribute("data-content-search-unit-key") or str(count)
        return key, await cls._turn_text(last)

    @staticmethod
    async def _notice_category(page) -> str | None:
        return cr.classify_notices(await page.evaluate(cr.NOTICE_SCRIPT))

    async def _run_turn(self, page, prompt: str) -> str:
        """Send one prompt and return its new answer, or raise a classified error."""
        # A comparison left open by an earlier turn would block the composer.
        await self._resolve_response_choice(page)
        # A conversation that is already full shows its notice before we send.
        if await self._notice_category(page) == cr.CONTEXT:
            raise cr.ContextExhausted()
        before = await self._assistant_state(page)
        try:
            composer = _visible(page, COMPOSER).last
            await composer.wait_for(timeout=30_000)
            await composer.fill(prompt)
            await page.keyboard.press("Enter")
        except Exception:
            if await self._notice_category(page) == cr.CONTEXT:
                raise cr.ContextExhausted() from None
            raise

        await self._wait_for_outcome(page, before)

        after = await self._assistant_state(page)
        answer = after[1] if after != before else ""
        if answer and not cr.is_context_error_turn(answer, prompt):
            return answer
        category = cr.CONTEXT if answer else await self._notice_category(page)
        if category == cr.CONTEXT:
            raise cr.ContextExhausted()
        if category:
            raise cr.upstream_error(category)
        raise cr.ProviderError("ChatGPT produced no new answer", "no_response")

    async def _wait_for_outcome(self, page, before: tuple[str, str]) -> None:
        """Wait until a new answer stops changing, or an error or silence settles it."""
        stop = _visible(page, STOP_BUTTON)
        unfinished = _visible(page, "[data-turn-transcript][data-talvt-turn-state]:not([data-talvt-turn-state='complete'])")
        last, stable, silent = before, 0, 0
        finished = _visible(page, "[data-turn-transcript][data-talvt-turn-state='complete'] [data-final-response]")
        for _ in range(self.settings.request_timeout_seconds * 2):
            await page.wait_for_timeout(500)
            if await _visible(page, CHOICE_SCREEN).count():
                # Two candidate answers: wait until one can be picked, then read the thread.
                await self._resolve_response_choice(page)
                stable, silent = 0, 0
                continue
            state = await self._assistant_state(page)
            notice = await self._notice_category(page)
            if notice == cr.CONTEXT and state == before:
                return
            if await stop.count() or await unfinished.count():
                last, stable, silent = state, 0, 0
                continue
            if state != before and state[1]:
                stable = stable + 1 if state == last else 0
                # 1s unchanged if the page marks the turn final, otherwise 3s.
                done = await finished.count() and await finished.last.get_attribute("data-content-search-unit-key") == state[0]
                if stable >= (2 if done else 6):
                    return
            else:
                silent += 1
                # Give an error notice 10s, and a silent page 60s.
                if silent >= (20 if notice else 120):
                    return
            last = state

    @staticmethod
    async def _resolve_response_choice(page) -> None:
        """Answer "Which option do you prefer?" by keeping Option 1."""
        screen = _visible(page, CHOICE_SCREEN)
        if not await screen.count():
            return
        button = page.get_by_role("button", name="I prefer this option", exact=True).locator("visible=true")
        if not await button.count() or not await button.first.is_enabled():
            return
        option = page.get_by_role("radio", name="Option 1", exact=True).locator("visible=true")
        if await option.count():
            await option.first.click(timeout=5_000)
        await button.first.click(timeout=5_000)
        await screen.first.wait_for(state="hidden", timeout=10_000)
        cr.log_event("response_choice_resolved", chosen="option_1")

    async def health(self) -> dict:
        try:
            page = await self._ensure_page()
            title = await page.title()
            return {"ok": True, "backend": "browser", "title": title, "logged_in_hint": "log in" not in title.lower()}
        except Exception as exc:
            return {"ok": False, "backend": "browser", "error": str(exc)}

    async def _apply_preferences(self, page, model: str, level: str | None) -> None:  # pragma: no cover - browser integration
        """Best-effort model / reasoning-level selection in the ChatGPT UI.

        ChatGPT UI changes often. Failure to locate a control is non-fatal: the
        request still runs with the currently selected browser model, while the
        API response records the requested model/level.
        """
        await self._try_select_label(page, self.settings.model_label(model))
        if level:
            await self._try_select_label(page, self.settings.level_label(level))

    @staticmethod
    async def _try_select_label(page, label: str) -> bool:  # pragma: no cover - browser integration
        if not label:
            return False
        candidates = (
            f"button:has-text('{label}')",
            f"[role='button']:has-text('{label}')",
            f"[role='menuitem']:has-text('{label}')",
            f"text={label}",
        )
        # First try a direct visible option (already expanded menu or direct button).
        for selector in candidates:
            try:
                loc = page.locator(selector).first
                if await loc.count() > 0 and await loc.is_visible(timeout=1000):
                    await loc.click(timeout=3000)
                    await page.wait_for_timeout(500)
                    return True
            except Exception:
                continue
        # Then try common model/menu buttons and search again.
        for opener in (
            "[data-testid='model-switcher-dropdown-button']",
            "button[aria-haspopup='menu']",
            "button:has-text('ChatGPT')",
            "button:has-text('GPT')",
        ):
            try:
                button = page.locator(opener).first
                if await button.count() > 0 and await button.is_visible(timeout=1000):
                    await button.click(timeout=3000)
                    await page.wait_for_timeout(700)
                    for selector in candidates:
                        loc = page.locator(selector).first
                        if await loc.count() > 0 and await loc.is_visible(timeout=1000):
                            await loc.click(timeout=3000)
                            await page.wait_for_timeout(500)
                            return True
            except Exception:
                continue
        return False

    @staticmethod
    def _render_prompt(messages: list[ChatMessage]) -> str:
        return "\n\n".join(f"{m.role.upper()}: {m.text()}" for m in messages)

    @staticmethod
    async def _wait_until_idle(page) -> None:  # pragma: no cover - browser integration
        stop = page.locator("button[aria-label*='Stop'], button[data-testid*='stop']")
        for _ in range(240):
            try:
                if await stop.count() == 0:
                    await page.wait_for_timeout(1500)
                    return
            except Exception:
                return
            await page.wait_for_timeout(1000)

    @staticmethod
    async def _start_new_session(page) -> None:  # pragma: no cover - browser integration
        """Move ChatGPT to a fresh conversation before sending the prompt."""
        await page.goto("https://chatgpt.com/", wait_until="domcontentloaded", timeout=60_000)
        await page.wait_for_timeout(1500)
        if await page.locator("#prompt-textarea, div[contenteditable='true']").count() > 0:
            return
        for selector in (
            "[data-testid='create-new-chat-button']",
            "button[aria-label*='New chat']",
            "a[aria-label*='New chat']",
            "a[href='/']",
        ):
            candidate = page.locator(selector).first
            try:
                if await candidate.count() > 0:
                    await candidate.click(timeout=5_000)
                    await page.wait_for_timeout(1500)
                    return
            except Exception:
                continue

    @classmethod
    async def _extract_last_answer(cls, page) -> str:  # pragma: no cover - browser integration
        key, text = await cls._assistant_state(page)
        if not key:
            body = await page.locator("body").inner_text(timeout=5000)
            return body[-4000:]
        return text


def build_backend(settings: Settings) -> Backend:
    if settings.backend == "browser":
        return BrowserBackend(settings)
    return MockBackend(settings)
