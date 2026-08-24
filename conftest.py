"""Test bootstrap.

The ORDER in this file is load-bearing. ``src/core/config.py`` calls
``load_dotenv()`` and raises at IMPORT time when GEMINI_API_KEY is unset, and
``src/core/llm.py`` imports it -- so importing anything from ``src`` both needs a
key and pulls the developer's real .env (AUTH0_DOMAIN, ALLOWED_EMAILS, the TTLs)
into the environment, which would make these tests pass or fail for reasons that
have nothing to do with the code. pytest imports this file before any test
module, so this is the one place early enough to prevent that.
"""
import os
import socket

import dotenv
import pytest

# 1. Stop config.py's load_dotenv() from reading the developer's real .env.
#    config.py binds the name at ITS import, which happens below this line, so
#    rebinding the attribute here is what takes effect.
dotenv.load_dotenv = lambda *args, **kwargs: False

# 2. Satisfy config.py's import-time check with a key that cannot work.
os.environ["GEMINI_API_KEY"] = "test-not-a-real-key"
# 3. store.py starts its janitor daemon at import; it sleeps the interval first,
#    so an hour means it provably never fires during a test run.
os.environ["DATASET_SWEEP_SECONDS"] = "3600"
# 4. ratelimit.py reads its budgets at import and builds module-level limiters.
#    Empty means "no limit", so only the tests that explicitly install their own
#    limiter are subject to one.
os.environ["RATE_LIMIT_ASK"] = ""
os.environ["RATE_LIMIT_UPLOAD"] = ""

# Imports below MUST stay after the block above.
import src.web.app as web_app  # noqa: E402
from src.core.store import dataset_store  # noqa: E402
from src.web.app import create_app  # noqa: E402

# Every env var that decides who may use the app, cleared before each test so a
# developer's shell (or a CI runner) can never change an answer.
_ACCESS_KEYS = (
    "AUTH0_DOMAIN", "AUTH0_CLIENT_ID", "AUTH0_CLIENT_SECRET",
    "AUTH0_CALLBACK_URL", "AUTH0_CONNECTION",
    "ALLOWED_EMAILS", "ALLOWED_EMAIL_DOMAINS", "OPEN_SIGNUP",
    "ALLOW_NO_AUTH", "COOKIE_SECURE",
)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """No test may talk to Auth0, Gemini, or anything else.

    Not paranoia: GET /login really does fetch Auth0's OIDC discovery document,
    so without this a stray test would hang on the network rather than fail.
    """
    def blocked(self, address, *args, **kwargs):
        raise RuntimeError(f"a test tried to open a network connection to {address!r}")

    monkeypatch.setattr(socket.socket, "connect", blocked)


@pytest.fixture
def set_env(monkeypatch):
    """Set the access-control env from scratch (everything else is cleared)."""
    def _set(**env):
        for key in _ACCESS_KEYS:
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)

    return _set


@pytest.fixture
def auth_env():
    """A minimal VALID production-shaped config: Auth0 set + invite-only."""
    return {
        "AUTH0_DOMAIN": "test.us.auth0.com",
        "AUTH0_CLIENT_ID": "test-client-id",
        "AUTH0_CLIENT_SECRET": "test-client-secret",
        "ALLOWED_EMAILS": "owner@example.com",
    }


@pytest.fixture
def make_app(set_env):
    """Build an app under an exact access-control config."""
    def _make(**env):
        set_env(**env)
        app = create_app()
        app.config["TESTING"] = True
        return app

    return _make


@pytest.fixture
def login():
    """Fake a signed-in user: require_login only reads session['user']['email']."""
    def _login(client, email="owner@example.com"):
        with client.session_transaction() as sess:
            sess["user"] = {"email": email, "name": email}

    return _login


@pytest.fixture
def client(make_app, auth_env, login, monkeypatch):
    """Signed-in client on an auth-enabled app -- the production shape.

    build_agent() constructs a Gemini client and is irrelevant to the routes
    under test, so it is stubbed; any dataset created is evicted afterwards.
    """
    monkeypatch.setattr(web_app, "build_agent", lambda db: object())
    test_client = make_app(**auth_env).test_client()
    login(test_client)
    yield test_client
    with test_client.session_transaction() as sess:
        if sess.get("sid"):
            dataset_store.remove(sess["sid"])
