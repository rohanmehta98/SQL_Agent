"""Per-user request limiting -- the cost brake.

Invite-only bounds WHO may use the app; it does not bound HOW MUCH. One POST
/ask fans out into several Gemini calls (the agent's schema / query / check
turns plus the analyst's presentation plan, and all of that again for every
section a compound question is split into), so one approved user -- or a
duplicated browser tab retrying a 60-second request -- can run up real API cost.
There is a second, sharper cost on this box: each /ask holds one of only 8
gunicorn threads for its whole 15-60s, so a handful of duplicate requests from
one tab can starve the other users.

Hand-rolled on purpose, like the dataset store beside it. This is a single
worker holding all its state in RAM by design, so a limiter is a dict under a
threading.Lock plus a sweep -- the same shape as ``DatasetStore``. The obvious
library solves the multi-process coordination problem this deployment does not
have, and its shared backends (redis, memcached) are ones an app that never
touches disk cannot use anyway.

Memory is bounded by ACTIVE users rather than users ever seen: a key holds at
most the longest window's worth of float timestamps, and keys with nothing left
inside that window are dropped by a lazy sweep.
"""
import os
import threading
import time
from collections import deque
from functools import wraps

from flask import flash, jsonify, redirect, request, session, url_for

# "5/60,40/3600" means 5 per minute AND 40 per hour. An empty value disables the
# limit entirely, which is what the test suite and a local run use.
_ASK_LIMITS = os.getenv("RATE_LIMIT_ASK", "5/60,40/3600,150/86400")
_UPLOAD_LIMITS = os.getenv("RATE_LIMIT_UPLOAD", "3/60,20/3600,60/86400")


def parse_rules(spec: str, name: str = "rate limit") -> list[tuple[int, int]]:
    """Parse ``"5/60,40/3600"`` into ``[(5, 60), (40, 3600)]``.

    Raises ValueError naming the setting. These values come from the host's
    environment, so both other options are worse: silently skipping a rule we
    could not read would run with no limit at all, and letting int() raise on
    its own gives an import-time traceback that never says which variable was
    mistyped. A zero or negative rule is rejected for the same reason -- "0/60"
    reads like "block everything" but would mean an unusable app.
    """
    rules = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        raw_count, separator, raw_window = part.partition("/")
        try:
            count, window = int(raw_count), int(raw_window)
        except ValueError:
            separator = ""
        if not separator:
            raise ValueError(
                f"{name}: {part!r} is not a 'count/seconds' rule. Use e.g. '5/60,40/3600'."
            )
        if count < 1 or window < 1:
            raise ValueError(
                f"{name}: {part!r} must use positive numbers. Use e.g. '5/60'. "
                f"To remove the limit entirely, set {name} to an empty value."
            )
        rules.append((count, window))
    return rules


class RateLimiter:
    """Sliding-window counters keyed by identity, shared across all threads."""

    def __init__(self, rules: list[tuple[int, int]], sweep_interval: int = 600):
        self._rules = rules
        self._longest = max((w for _, w in rules), default=0)
        self._hits: dict[str, deque[float]] = {}
        self._guard = threading.Lock()
        self._sweep_interval = sweep_interval
        self._last_sweep = time.time()

    def check(self, key: str) -> int:
        """Record a hit for ``key`` and return 0, or seconds to wait if refused.

        Checking and recording are ONE step under the lock: doing them
        separately lets several threads each see the same last free slot and all
        take it. A refused call is deliberately not recorded, so a client stuck
        in a retry loop cannot keep pushing its own window forward and lock
        itself out for longer than the window.
        """
        if not self._rules:
            return 0
        now = time.time()
        with self._guard:
            self._sweep(now)
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] > self._longest:
                hits.popleft()
            # Every tripped rule is measured, not just the first: with
            # "5/60,40/3600" someone who has spent the hourly budget also trips
            # the burst rule, and reporting that first would tell them to wait a
            # minute for a wait that is really most of an hour.
            wait = 0
            for count, window in self._rules:
                inside = [t for t in hits if now - t < window]
                if len(inside) >= count:
                    wait = max(wait, int(window - (now - inside[0])) + 1)
            if wait:
                return wait
            hits.append(now)
            return 0

    def _sweep(self, now: float) -> None:
        """Drop keys with no hits left inside the longest window."""
        if now - self._last_sweep < self._sweep_interval:
            return
        self._last_sweep = now
        for key in [
            k for k, hits in self._hits.items()
            if not hits or now - hits[-1] > self._longest
        ]:
            del self._hits[key]


ask_limiter = RateLimiter(parse_rules(_ASK_LIMITS, "RATE_LIMIT_ASK"))
upload_limiter = RateLimiter(parse_rules(_UPLOAD_LIMITS, "RATE_LIMIT_UPLOAD"))


def _identity() -> str:
    """Who to charge this request to.

    The approved email, because that is the unit the allowlist already trusts,
    the unit "~500 approved users" is denominated in, and the thing a Gemini
    bill is attributable to. IP is wrong here: users are spread across companies
    behind corporate NAT, so a whole office would share one budget. The session
    and IP fallbacks only ever run with ALLOW_NO_AUTH set, since require_login
    guarantees a user whenever auth is on.
    """
    user = session.get("user") or {}
    email = (user.get("email") or "").lower()
    if email:
        return f"u:{email}"
    if session.get("sid"):
        return f"s:{session['sid']}"
    return f"ip:{request.remote_addr or 'unknown'}"


def rate_limit(limiter: RateLimiter, api: bool = False):
    """Decorator: refuse a request that is over its budget.

    Mirrors ``require_login(api=bool)``'s two rejection styles -- ``api=True``
    answers the fetch/stream endpoints, everything else flashes and redirects
    like the app's other form errors.
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            # Reading a page costs nothing, so only the methods that actually
            # spend money are charged. This matters for "/", which serves the UI
            # on GET and runs the whole agent on POST.
            if request.method in ("GET", "HEAD", "OPTIONS"):
                return fn(*args, **kwargs)
            retry_after = limiter.check(_identity())
            if not retry_after:
                return fn(*args, **kwargs)
            wait = _humanize(retry_after)
            if api:
                # One NDJSON line, because the browser parses this body as the
                # event stream; the 429 and Retry-After are for proxies and logs.
                body = jsonify({
                    "type": "error",
                    "message": f"You're sending questions faster than we can bill for. "
                               f"Please wait {wait} and try again.",
                })
                return body, 429, {"Retry-After": str(retry_after)}
            flash(f"That's a lot of uploads in a short time. Please wait {wait} and try again.")
            return redirect(url_for("index"))
        return wrapper
    return decorator


def _humanize(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} second{'s' if seconds != 1 else ''}"
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    hours = round(seconds / 3600)
    return f"{hours} hour{'s' if hours != 1 else ''}"
