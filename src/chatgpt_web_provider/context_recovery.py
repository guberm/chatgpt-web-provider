"""Context-window exhaustion detection and recovery helpers.

Everything here is browser-independent, except NOTICE_SCRIPT, which is the
JavaScript the browser worker evaluates to collect UI notices.
"""
from __future__ import annotations

import logging
import re

from .security import redact_secret

logger = logging.getLogger("chatgpt_web_provider.context_recovery")

CONTEXT = "context_exhausted"

# Anchored at the start of a short UI line, so prose that merely mentions the
# condition does not match.
_CONTEXT_PATTERNS = tuple(
    re.compile(r"^(?:error:\s*)?(?:" + pattern + r")", re.IGNORECASE)
    for pattern in (
        r"context window (?:is )?full\b",
        r"(?:this |the |your )?conversation is too long\b",
        r"you(?:'ve| have) reached the maximum length (?:for|of) this conversation\b",
        r"(?:the )?maximum (?:conversation length|length for this conversation) (?:has been )?(?:reached|exceeded)\b",
        r"(?:this )?conversation (?:has )?(?:reached|exceeded) (?:the |its )?max(?:imum)? (?:context )?(?:length|window)\b",
        r"context_length_exceeded\b",
    )
)

# Checked before the context patterns: these are never context exhaustion.
_OTHER_PATTERNS = (
    ("rate_limit", re.compile(r"too many requests|rate limit (?:reached|exceeded)|you(?:'ve| have) (?:reached|hit) .{0,40}\b(?:limit of messages|message limit|usage limit|plan limit)", re.I)),
    ("auth", re.compile(r"session (?:has )?expired|please (?:log|sign) ?in|authentication (?:token )?(?:expired|failed)", re.I)),
    ("cloudflare", re.compile(r"verify you are human|checking your browser|^just a moment\.*$", re.I)),
    ("network", re.compile(r"network error|connection (?:lost|interrupted)|unable to load conversation|check your internet", re.I)),
)

MAX_NOTICE_LINE = 300

# Conversation turns: the previous ChatGPT layout and the current one.
ASSISTANT_TURN = "[data-message-author-role='assistant'], [data-content-search-unit-key$=':assistant']"
USER_TURN = "[data-message-author-role='user'], [data-content-search-unit-key$=':user']"
# The message text inside a current-layout turn, without headings or controls.
MESSAGE_BODY = "[data-response-body], [data-user-message-bubble]"

# Collects text from places where ChatGPT shows UI errors. Conversation turns,
# the composer, code blocks, navigation and sidebars (chat titles) are skipped.
NOTICE_SCRIPT = r"""
() => {
  const skip = "[data-message-author-role], [data-response-body], [data-user-message-bubble], h4, header, nav, aside:not([role='status']):not([aria-live]), pre, code, textarea, input, script, style, [contenteditable='true']";
  const roots = [
    ...document.querySelectorAll("main"),
    ...document.querySelectorAll("[role='alert'], [role='alertdialog'], [role='dialog'], [aria-live]")
  ].filter(Boolean);
  const out = new Set();
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== "hidden" && s.display !== "none";
  };
  for (const root of roots) {
    if (root.closest(skip)) continue;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
      let el = node.parentElement;
      if (!el || el.closest(skip) || !visible(el) || !node.textContent.trim()) continue;
      // Join inline fragments (<b>, <span>) into their enclosing block.
      while (el.parentElement && getComputedStyle(el).display === "inline") el = el.parentElement;
      if (el.querySelector(skip)) { out.add(node.textContent.trim()); continue; }
      for (const line of el.innerText.split("\n")) if (line.trim()) out.add(line.trim());
    }
  }
  return [...out];
}
"""


def _normalize(text: str) -> str:
    return " ".join(text.replace("\u2019", "'").split())


def classify_notice(text: str) -> str | None:
    """Classify one UI line. Returns CONTEXT, another error category or None."""
    line = _normalize(text)
    if not line or len(line) > MAX_NOTICE_LINE:
        return None
    for category, pattern in _OTHER_PATTERNS:
        if pattern.search(line):
            return category
    if any(pattern.match(line) for pattern in _CONTEXT_PATTERNS):
        return CONTEXT
    return None


def classify_notices(notices: list[str]) -> str | None:
    found = [c for c in map(classify_notice, notices) if c]
    # Any other failure wins: never start recovery while one is showing.
    for category in found:
        if category != CONTEXT:
            return category
    return CONTEXT if found else None


def is_context_error_turn(answer: str, prompt: str) -> bool:
    """True when an assistant turn consists only of a context-limit error.

    Guarded against echoes: if the prompt itself contains the phrase, the model
    was probably asked to repeat it.
    """
    lines = [_normalize(line) for line in answer.splitlines() if line.strip()]
    if not lines or len(lines) > 3 or classify_notice(lines[0]) != CONTEXT:
        return False
    if len(" ".join(lines)) > MAX_NOTICE_LINE:
        return False
    return lines[0].rstrip(".!").lower() not in _normalize(prompt).lower()


class ProviderError(RuntimeError):
    def __init__(self, message: str, code: str, status: int = 502, error_type: str = "server_error"):
        super().__init__(message)
        self.code = code
        self.status = status
        self.error_type = error_type


class ContextExhausted(ProviderError):
    def __init__(self, message: str = "ChatGPT conversation context window is full"):
        super().__init__(message, "context_length_exceeded", 400, "invalid_request_error")


def upstream_error(category: str) -> ProviderError:
    status = {"rate_limit": 429, "auth": 503, "cloudflare": 503, "network": 502}[category]
    return ProviderError(f"ChatGPT UI reported a {category} error", f"upstream_{category}", status)


def log_event(event: str, level: int = logging.INFO, **fields) -> None:
    """key=value log line. Pass only lengths, counts and error descriptions."""
    detail = " ".join(f"{k}={redact_secret(str(v))!r}" for k, v in fields.items())
    logger.log(level, "event=%s %s", event, detail)

