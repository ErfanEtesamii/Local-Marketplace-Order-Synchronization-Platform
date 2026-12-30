"""
Shared HTTP retry policy for every external API client in this project
(marketplace adapters and the Didar CRM client).

Centralized here specifically because the retry predicate used to be
duplicated in each adapter, and one bug (see git history: "fix: correct
retry predicate wiring...") slipped into all three copies at once because
of that duplication. A single shared implementation means a future fix
only has to happen in one place.
"""
from __future__ import annotations

import os

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception

from src.log_redaction import redact_secrets


# Digikala's seller open-api started rejecting every ordinary User-Agent
# (httpx default, Chrome, curl, ...) with 401 {"message":"Invalid User-Agent!"}
# on 2026-10-11 ~17:05 Iran time. Digikala support's reply (2026-10-12): send
# requests with the User-Agent "DigikalaTrustedBot/SelfToken/<seller code>".
# 570891 is the Faraz Honar seller code. Override with DIGIKALA_USER_AGENT in
# .env if Digikala ever changes the format.
DIGIKALA_USER_AGENT = os.environ.get(
    "DIGIKALA_USER_AGENT",
    "DigikalaTrustedBot/SelfToken/570891",
)
# The second store (digikala2, "دیجی کالا سریع") is a separate seller panel
# with its own seller code (1385180), so it needs its own User-Agent.
DIGIKALA2_USER_AGENT = os.environ.get(
    "DIGIKALA2_USER_AGENT",
    "DigikalaTrustedBot/SelfToken/1385180",
)


def is_retryable_http_error(exc: BaseException) -> bool:
    """
    Only retry on server errors / rate limiting - never on 4xx client
    errors (validation, expired auth), which need human intervention
    rather than automatic retries.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500 or exc.response.status_code == 429
    return isinstance(exc, httpx.TransportError)


def raise_for_status_with_body(resp: httpx.Response) -> None:
    """
    Like httpx.Response.raise_for_status(), but includes the response
    body in the raised exception's message. httpx's default leaves the
    body out, which meant a real 400 from Didar (e.g. "MobilePhone
    format invalid") only showed a bare status code in the traceback -
    the actual reason had to be reproduced manually to see at all.
    """
    if resp.is_success:
        return
    # The URL can carry the API key (Didar: ?apikey=...) - redact it so the
    # secret never lands in logs or in sync_failures.error_message.
    message = redact_secrets(
        f"{resp.status_code} {resp.reason_phrase} for url '{resp.url}': {resp.text}"
    )
    raise httpx.HTTPStatusError(message, request=resp.request, response=resp)


def default_retry():
    """
    Standard retry decorator used by every external API client here:
    up to 5 attempts, exponential backoff (1s, 2s, 4s, 8s, capped at 20s).

    Raised from 3/≤10s (2026-12) after repeated "[WinError 10054] An
    existing connection was forcibly closed by the remote host" failures
    against Digikala: the remote side (load balancer / idle keep-alive
    timeout) resets the TCP connection faster than the old 3-attempt/~7s
    budget could ride out, which then surfaced as a hard failure all the
    way up to the customer-SMS batch (see sms_batch.py's status-check
    handling). 5 attempts / up to ~35s gives transient resets more room
    to clear before giving up.
    """
    return retry(
        reraise=True,
        stop=stop_after_attempt(5),
        wait=wait_exponential(multiplier=1, min=1, max=20),
        retry=retry_if_exception(is_retryable_http_error),
    )