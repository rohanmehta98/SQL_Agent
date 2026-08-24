"""The per-user cost brake.

Rate limiting exists because one /ask fans out into several billable Gemini
calls and pins one of only 8 worker threads for its duration.
"""
import time

import pytest

import src.web.app as web_app
from src.web.ratelimit import RateLimiter, parse_rules


# --------------------------------------------------------------------------
# Rule parsing
# --------------------------------------------------------------------------

@pytest.mark.parametrize("spec,expected", [
    ("5/60", [(5, 60)]),
    ("5/60,40/3600", [(5, 60), (40, 3600)]),
    (" 5/60 , 40/3600 ", [(5, 60), (40, 3600)]),
    ("5/60,", [(5, 60)]),
    ("", []),
    (None, []),
])
def test_parse_rules(spec, expected):
    assert parse_rules(spec) == expected


@pytest.mark.parametrize("spec", [
    "abc", "5/", "/60", "five/sixty", "5/60/70", "5",
    "0/60",    # reads like "block everything" but would mean an unusable app
    "-1/60",
    "5/0",     # a zero-second window silently never limits anything
])
def test_parse_rules_rejects_malformed_settings(spec):
    """These come from the host env: a typo must not start the app half-working.

    Crashing with a clear message beats both alternatives -- skipping the rule
    would run with NO limit (unbounded API spend), and a bare int() traceback at
    import never says which variable was wrong.
    """
    with pytest.raises(ValueError, match="RATE_LIMIT_ASK"):
        parse_rules(spec, "RATE_LIMIT_ASK")


def test_parse_rules_error_names_the_setting_and_the_format():
    with pytest.raises(ValueError) as excinfo:
        parse_rules("abc", "RATE_LIMIT_UPLOAD")
    message = str(excinfo.value)
    assert "RATE_LIMIT_UPLOAD" in message and "5/60" in message


# --------------------------------------------------------------------------
# The limiter itself
# --------------------------------------------------------------------------

def test_allows_up_to_the_limit_then_refuses():
    limiter = RateLimiter([(3, 60)])
    assert [limiter.check("u:a") for _ in range(3)] == [0, 0, 0]
    assert limiter.check("u:a") > 0


def test_keys_are_independent():
    limiter = RateLimiter([(1, 60)])
    assert limiter.check("u:a") == 0
    assert limiter.check("u:b") == 0, "one user's budget must not spend another's"
    assert limiter.check("u:a") > 0


def test_no_rules_means_no_limit():
    limiter = RateLimiter([])
    assert all(limiter.check("u:a") == 0 for _ in range(100))


def test_every_rule_is_enforced_not_just_the_first():
    """A generous burst rule must not mask a strict hourly one."""
    limiter = RateLimiter([(100, 1), (2, 3600)])
    assert limiter.check("u:a") == 0
    assert limiter.check("u:a") == 0
    assert limiter.check("u:a") > 0


def test_window_expiry_restores_the_budget():
    limiter = RateLimiter([(2, 1)])
    assert limiter.check("u:a") == 0
    assert limiter.check("u:a") == 0
    assert limiter.check("u:a") > 0
    time.sleep(1.05)
    assert limiter.check("u:a") == 0


def test_a_refused_call_is_not_recorded():
    """Otherwise a retry loop keeps pushing its own window forward forever.

    Asserted on the recorded state rather than by sleeping past the window: with
    a short window the hammering finishes inside the same second, so a
    sleep-and-retry version passes whether or not refused calls are recorded.
    """
    limiter = RateLimiter([(1, 60)])
    assert limiter.check("u:a") == 0
    for _ in range(20):          # hammering while refused
        assert limiter.check("u:a") > 0

    assert len(limiter._hits["u:a"]) == 1, "refused calls were recorded, extending the lockout"


def test_retry_after_is_a_sane_positive_number():
    limiter = RateLimiter([(1, 60)])
    limiter.check("u:a")
    retry = limiter.check("u:a")
    assert 1 <= retry <= 61


def test_retry_after_reports_the_binding_rule_not_the_first_tripped():
    """When several rules are tripped at once, the longest wait is the true one.

    Both rules below trip on the third call. Returning at the first match would
    say "1 second" when the caller actually has to wait an hour.
    """
    limiter = RateLimiter([(2, 1), (2, 3600)])   # burst rule listed first
    limiter.check("u:a")
    limiter.check("u:a")

    retry = limiter.check("u:a")
    assert retry > 1000, f"reported the burst rule ({retry}s), not the hourly one"
    assert retry <= 3601


def test_idle_keys_are_swept_so_memory_does_not_grow():
    limiter = RateLimiter([(5, 1)], sweep_interval=0)
    for i in range(50):
        limiter.check(f"u:{i}")
    assert len(limiter._hits) == 50
    time.sleep(1.05)
    limiter.check("u:trigger-the-sweep")
    assert len(limiter._hits) == 1


def test_is_thread_safe():
    """Concurrent callers must not all take the same last slot.

    The barrier is what makes this a real test: without it each worker finishes
    before the next starts, so the threads never contend and a non-atomic
    check-then-record would pass.
    """
    import threading
    limiter = RateLimiter([(10, 60)])
    workers = 50
    barrier = threading.Barrier(workers)
    allowed = []
    lock = threading.Lock()

    def worker():
        barrier.wait()                     # all 50 hit check() together
        result = limiter.check("u:shared")
        with lock:
            allowed.append(result == 0)

    threads = [threading.Thread(target=worker) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(allowed) == workers
    assert sum(allowed) == 10, f"{sum(allowed)} calls allowed through a limit of 10"


# --------------------------------------------------------------------------
# Wiring into the routes
# --------------------------------------------------------------------------

def test_ask_answers_429_with_a_readable_message(make_app, auth_env, login, monkeypatch):
    monkeypatch.setattr(web_app, "ask_limiter", RateLimiter([(2, 3600)]))
    client = make_app(**auth_env).test_client()
    login(client)

    assert client.post("/ask", data={"question": "hi"}).status_code == 200
    assert client.post("/ask", data={"question": "hi"}).status_code == 200

    response = client.post("/ask", data={"question": "hi"})
    assert response.status_code == 429
    assert "Retry-After" in response.headers
    body = response.get_json()
    # The browser renders {"type":"error"} lines, so the reason reaches the user.
    assert body["type"] == "error"
    assert "wait" in body["message"].lower()


def test_upload_over_the_limit_redirects_with_a_flash(make_app, auth_env, login, monkeypatch):
    monkeypatch.setattr(web_app, "upload_limiter", RateLimiter([(1, 3600)]))
    client = make_app(**auth_env).test_client()
    login(client)

    client.post("/upload", data={})                       # spends the budget
    response = client.post("/upload", data={})
    assert response.status_code == 302
    with client.session_transaction() as sess:
        assert any("wait" in m.lower() for m in dict(sess["_flashes"]).values())


def test_limits_are_charged_per_user_not_per_app(make_app, auth_env, login, monkeypatch):
    monkeypatch.setattr(web_app, "ask_limiter", RateLimiter([(1, 3600)]))
    monkeypatch.setenv("ALLOWED_EMAILS", "owner@example.com,second@example.com")
    app = make_app(**{**auth_env, "ALLOWED_EMAILS": "owner@example.com,second@example.com"})

    first = app.test_client()
    login(first, "owner@example.com")
    second = app.test_client()
    login(second, "second@example.com")

    assert first.post("/ask", data={"question": "hi"}).status_code == 200
    assert first.post("/ask", data={"question": "hi"}).status_code == 429
    assert second.post("/ask", data={"question": "hi"}).status_code == 200


def test_post_to_index_shares_the_ask_budget(make_app, auth_env, login, monkeypatch):
    """The non-JS fallback runs the same billable agent, so it must be charged.

    Regression: "/" was unlimited while /ask was limited, so posting the form
    bypassed the cost brake entirely.
    """
    monkeypatch.setattr(web_app, "ask_limiter", RateLimiter([(1, 3600)]))
    client = make_app(**auth_env).test_client()
    login(client)

    assert client.post("/", data={"question": "hi"}).status_code == 200
    response = client.post("/", data={"question": "hi"})
    assert response.status_code == 302, "POST / must be rate limited"


def test_reading_a_page_is_never_charged(make_app, auth_env, login, monkeypatch):
    """GET / is the UI, not billable work; it must not spend the ask budget."""
    monkeypatch.setattr(web_app, "ask_limiter", RateLimiter([(1, 3600)]))
    client = make_app(**auth_env).test_client()
    login(client)

    assert all(client.get("/").status_code == 200 for _ in range(10))
    # The budget is untouched, so a real POST still gets through.
    assert client.post("/ask", data={"question": "hi"}).status_code == 200


def test_unauthenticated_requests_are_rejected_before_being_charged(
    make_app, auth_env, monkeypatch
):
    """A signed-out caller gets 401, not 429 -- auth runs first."""
    monkeypatch.setattr(web_app, "ask_limiter", RateLimiter([(1, 3600)]))
    client = make_app(**auth_env).test_client()
    for _ in range(5):
        assert client.post("/ask", data={"question": "hi"}).status_code == 401
