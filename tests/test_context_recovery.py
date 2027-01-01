import asyncio
import logging
import os

import httpx
import pytest
from fastapi.testclient import TestClient

from chatgpt_web_provider import context_recovery as cr
from chatgpt_web_provider.app import create_app
from chatgpt_web_provider.backends import BrowserBackend
from chatgpt_web_provider.config import Settings
from chatgpt_web_provider.models import ChatMessage

AUTH = {"Authorization": "Bearer test-token"}
FULL = "full"


def msg(role, content):
    return ChatMessage(role=role, content=content)


class Keyboard:
    async def press(self, key):
        pass


class Page:
    keyboard = Keyboard()

    async def title(self):
        return "ChatGPT"


class FakeBackend(BrowserBackend):
    """Real orchestration; scripted browser primitives."""

    def __init__(self, settings, script=(), has_button=True, button_error=False):
        super().__init__(settings)
        self.script = list(script)
        self.has_button, self.button_error = has_button, button_error
        self.prompts, self.clicks, self.active, self.max_active = [], 0, 0, 0

    async def _ensure_page(self):
        return Page()

    async def _apply_preferences(self, page, model, level):
        pass

    async def _continue_in_new_chat(self, page):
        if self.button_error:
            raise RuntimeError("the New chat button did not open a new conversation")
        self.clicks += self.has_button
        return self.has_button

    async def _run_turn(self, page, prompt):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        await asyncio.sleep(0.01)
        self.active -= 1
        self.prompts.append(prompt)
        step = self.script.pop(0) if self.script else "ok"
        if step == FULL:
            raise cr.ContextExhausted()
        if isinstance(step, Exception):
            raise step
        return step


def make(script=(), **kwargs):
    extra = {k: kwargs.pop(k) for k in ("context_recovery_max_attempts",) if k in kwargs}
    settings = Settings(api_keys=["test-token"], backend="browser", **extra)
    backend = FakeBackend(settings, script, **kwargs)
    return backend, TestClient(create_app(settings, backend=backend))


def ask(client, **extra):
    body = {"messages": [{"role": "user", "content": "the original question"}], **extra}
    return client.post("/v1/chat/completions", json=body, headers=AUTH)


@pytest.mark.parametrize("line", [
    "Context window full",
    "This conversation is too long",
    "You\u2019ve reached the maximum length for this conversation, but you can keep talking by starting a new chat.",
    "Error: context_length_exceeded",
])
def test_detects_context_notices(line):
    assert cr.classify_notice(line) == cr.CONTEXT


@pytest.mark.parametrize("line", [
    "How do I fix a context window full error?",
    "The docs say the conversation is too long sometimes.",
    "Too many requests", "Network error", "Your session has expired", "Verify you are human",
    "The message you submitted was too long",
])
def test_no_false_positives(line):
    assert cr.classify_notice(line) != cr.CONTEXT


def test_other_errors_take_priority_and_echoes_are_ignored():
    assert cr.classify_notices(["Context window full", "Too many requests"]) == "rate_limit"
    assert cr.is_context_error_turn("Context window full", "hello")
    assert not cr.is_context_error_turn("Context window full", "Reply with: context window full")
    assert not cr.is_context_error_turn("Context window full\n" + "explanation\n" * 5, "hello")


def test_recovery_resends_the_same_prompt():
    backend, client = make([FULL, "final"])
    assert ask(client).json()["choices"][0]["message"]["content"] == "final"
    assert backend.prompts == ["USER: the original question"] * 2
    assert backend.clicks == 1


def test_no_new_chat_button():
    backend, client = make([FULL], has_button=False)
    r = ask(client)
    assert r.status_code == 400 and r.json()["error"]["code"] == "context_length_exceeded"
    assert len(backend.prompts) == 1


@pytest.mark.parametrize("attempts", [1, 2])
def test_retry_limit(attempts):
    backend, client = make([FULL] * 5, context_recovery_max_attempts=attempts)
    r = ask(client)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "context_length_exceeded"
    assert len(backend.prompts) == 1 + attempts


def test_recovery_disabled_uses_the_previous_code_path():
    settings = Settings(api_keys=["t"], backend="browser", auto_context_recovery=False)
    backend = FakeBackend(settings)

    async def never(*args):
        raise AssertionError("recovery path used")

    async def previous(page, model, level):
        raise RuntimeError("previous path")

    backend._complete_with_recovery = never
    backend._apply_preferences = previous
    with pytest.raises(RuntimeError, match="previous path"):
        asyncio.run(backend.complete([msg("user", "hi")]))


def test_new_chat_failure():
    backend, client = make([FULL], button_error=True)
    r = ask(client)
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "context_recovery_failed"
    assert not backend._lock.locked()


def test_other_errors_are_not_retried():
    backend, client = make([cr.upstream_error("rate_limit")])
    assert ask(client).status_code == 429
    assert len(backend.prompts) == 1 and backend.clicks == 0


def test_streaming_emits_one_final_answer():
    _, client = make([FULL, "final"])
    body = ask(client, stream=True).text
    assert body.count('"content": "final"') == 1
    assert body.count('"finish_reason": "stop"') == 1
    assert body.count("[DONE]") == 1
    _, client = make([FULL, FULL])
    failed = ask(client, stream=True)
    assert failed.status_code == 400 and "finish_reason" not in failed.text


def test_responses_endpoint_recovers():
    _, client = make([FULL, "final"])
    assert client.post("/v1/responses", json={"input": "hi"}, headers=AUTH).json()["output_text"] == "final"


def test_normal_request_unaffected():
    backend, client = make(["hello"])
    assert ask(client).json()["choices"][0]["message"]["content"] == "hello"
    assert (len(backend.prompts), backend.clicks) == (1, 0)


def test_concurrent_requests_stay_serialized_during_recovery():
    settings = Settings(api_keys=["test-token"], backend="browser", max_concurrent_requests=4)
    backend = FakeBackend(settings, [FULL, "a", "b"])

    async def run():
        transport = httpx.ASGITransport(app=create_app(settings, backend=backend))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            body = {"messages": [{"role": "user", "content": "hi"}]}
            return await asyncio.gather(*(client.post("/v1/chat/completions", json=body, headers=AUTH) for _ in range(2)))

    assert [r.status_code for r in asyncio.run(run())] == [200, 200]
    assert backend.max_active == 1 and not backend._lock.locked()


def test_logs_do_not_contain_message_content(caplog):
    cr.logger.propagate = True
    _, client = make([FULL, "final"])
    with caplog.at_level(logging.INFO, logger=cr.logger.name):
        ask(client)
    assert "recovery_succeeded" in caplog.text and "original question" not in caplog.text


@pytest.mark.parametrize("bad", [{"context_recovery_max_attempts": 0}])
def test_config_validation(bad):
    with pytest.raises(ValueError):
        Settings(api_keys=["t"], **bad).validate_for_runtime()


# Real Chromium against fixture HTML: exercises the notice script and _run_turn.
FIXTURE = """<nav><a>Context window full</a></nav><header>Context window full</header><main>
<div data-message-author-role="assistant">Context window full</div>
<div id="thread"></div><div id="prompt-textarea" contenteditable="true" style="min-height:20px"></div></main>
<script>
document.addEventListener("keydown", (e) => {
  if (e.key !== "Enter") return;
  e.preventDefault();
  setTimeout(() => { document.querySelector("#thread").innerHTML = window.reply; }, window.delay || 200);
});
</script>"""


def test_detection_in_real_browser():
    playwright = pytest.importorskip("playwright.async_api")

    async def run():
        async with playwright.async_playwright() as p:
            try:
                browser = await p.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH") or None)
            except Exception as exc:
                pytest.skip(f"chromium unavailable: {type(exc).__name__}")
            page = await browser.new_page()
            backend = BrowserBackend(Settings(api_keys=["t"]))

            async def turn(reply):
                await page.set_content(FIXTURE)
                await page.evaluate("html => { window.reply = html }", reply)
                return await backend._run_turn(page, "hi")

            assert await turn('<div data-message-author-role="assistant">fine</div>') == "fine"
            with pytest.raises(cr.ContextExhausted):
                await turn('<div class="err">You\u2019ve reached the <b>maximum length</b> for this conversation.</div>')
            with pytest.raises(cr.ProviderError) as info:
                await turn('<div role="alert">Too many requests</div>')
            assert info.value.code == "upstream_rate_limit"
            # A slow first token with no Stop button must still be picked up.
            await page.set_content(FIXTURE)
            await page.evaluate("""() => { window.delay = 20000;
                window.reply = '<div data-message-author-role="assistant">slow</div>'; }""")
            assert await backend._run_turn(page, "hi") == "slow"
            await browser.close()

    asyncio.run(run())


# Trimmed from the current ChatGPT DOM (data-content-search-unit-key turns).
def _turn(n, question, answer):
    return f"""<div data-turn-key="t{n}">
<div data-content-search-unit-key="t{n}:0:user"><h4 data-conversation-role="user">You said:</h4>
<div data-user-message-bubble="true">{question}</div></div>
<div data-turn-transcript="live" data-talvt-turn-state="complete">
<div data-content-search-unit-key="t{n}:1:assistant" data-chatgpt-assistant-response="">
<h4 data-conversation-role="assistant">ChatGPT said:</h4>
<div data-response-body="m{n}">{answer}</div></div></div></div>"""


def test_current_chatgpt_layout():
    playwright = pytest.importorskip("playwright.async_api")

    async def run():
        async with playwright.async_playwright() as p:
            try:
                browser = await p.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH") or None)
            except Exception as exc:
                pytest.skip(f"chromium unavailable: {type(exc).__name__}")
            page = await browser.new_page()
            backend = BrowserBackend(Settings(api_keys=["t"]))
            await page.set_content(FIXTURE)
            await page.evaluate("html => { window.reply = html }", _turn(1, "USER: 2+2", "<p>2 + 2 = <strong>4</strong></p>"))
            await page.evaluate("document.querySelector('[data-message-author-role]').remove()")
            assert await backend._run_turn(page, "USER: 2+2") == "2 + 2 = 4"
            # The same answer text in a new turn still counts as a new answer.
            await page.evaluate("html => { window.reply = html }", _turn(2, "again", "<p>2 + 2 = 4</p>"))
            assert await backend._run_turn(page, "again") == "2 + 2 = 4"
            # Message text is never read as a UI error.
            await page.evaluate("html => { document.querySelector('#thread').innerHTML = html }", _turn(3, "Context window full", "Context window full"))
            assert await backend._notice_category(page) is None
            await browser.close()

    asyncio.run(run())


# The real banner: an <aside role="status">, with the prompt left unsent.
BANNER = """<aside aria-live="polite" role="status"><div><h3>Context window full</h3>
<div>Start a new chat with an automatic summary of this conversation, or upgrade to continue here.</div></div>
<div><button type="button" onclick="continueChat()">New chat</button><button type="button">Upgrade to Plus</button></div></aside>"""


def test_context_full_banner_recovers_end_to_end():
    playwright = pytest.importorskip("playwright.async_api")

    async def run():
        async with playwright.async_playwright() as p:
            try:
                browser = await p.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH") or None)
            except Exception as exc:
                pytest.skip(f"chromium unavailable: {type(exc).__name__}")
            page = await browser.new_page()
            backend = BrowserBackend(Settings(api_keys=["t"]))
            await page.set_content(FIXTURE.replace('<div id="thread">', _turn(1, "old question", "old answer") + BANNER + '<div id="thread">'))
            assert await backend._notice_category(page) == cr.CONTEXT

            # What the button does on ChatGPT: old turns and banner go, a divider appears.
            await page.evaluate("""reply => {
                window.continueChat = () => {
                    // ChatGPT keeps the previous page mounted but hidden, composer included.
                    const old = document.querySelector("main");
                    const fresh = document.createElement("main");
                    fresh.innerHTML = '<div>Continued from <a>your past chat</a></div><div id="thread"></div>'
                        + '<div contenteditable="true" style="min-height:20px"></div>';
                    old.querySelector("#thread").id = "old";
                    old.style.display = "none";
                    old.before(fresh);
                    window.reply = reply;
                };
            }""", _turn(2, "USER: 2+2", "4"))

            async def no_preferences(page, model, level):
                pass

            backend._apply_preferences = no_preferences
            assert await backend._complete_with_recovery(page, "USER: 2+2", "m", False, None) == "4"
            await browser.close()

    asyncio.run(run())


def test_response_choice_screen_is_resolved():
    playwright = pytest.importorskip("playwright.async_api")

    async def run():
        async with playwright.async_playwright() as p:
            try:
                browser = await p.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH") or None)
            except Exception as exc:
                pytest.skip(f"chromium unavailable: {type(exc).__name__}")
            page = await browser.new_page()
            backend = BrowserBackend(Settings(api_keys=["t"]))
            await page.set_content(FIXTURE)
            # Two candidates; the button is enabled only after a delay.
            screen = (
                '<div data-paragen-scroll-root="true"><button role="radio" aria-checked="true">Option 1</button>'
                + _turn(1, "q", "first")
                + '<div style="visibility:hidden">' + _turn(2, "q", "second") + "</div>"
                + '<button id="pick" disabled>I prefer this option</button></div>'
            )
            await page.evaluate("""([screen, chosen]) => {
                window.reply = screen;
                new MutationObserver((_, observer) => {
                    const pick = document.querySelector("#pick");
                    if (!pick) return;
                    observer.disconnect();
                    setTimeout(() => { pick.disabled = false; }, 2000);
                    pick.onclick = () => { document.querySelector("#thread").innerHTML = chosen; };
                }).observe(document.querySelector("#thread"), { childList: true });
            }""", [screen, _turn(1, "q", "first")])
            assert await backend._run_turn(page, "q") == "first"
            assert await page.locator("[data-paragen-scroll-root]").count() == 0
            await browser.close()

    asyncio.run(run())
