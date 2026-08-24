"""Auth must fail CLOSED, the allowlist must hold, and redirects must stay local.

A regression in any of these serves uploaded business data to the internet, so
each test here should fail loudly if the corresponding guard is removed.
"""
import pytest

from src.web import auth


# --------------------------------------------------------------------------
# create_app() refuses to start rather than come up unprotected
# --------------------------------------------------------------------------

def test_refuses_to_start_without_auth0_domain(make_app):
    """The whole point: a deploy that forgets the Auth0 vars must not boot."""
    with pytest.raises(RuntimeError, match="AUTH0_DOMAIN"):
        make_app()


def test_refuses_to_start_without_client_credentials(make_app):
    with pytest.raises(RuntimeError, match="AUTH0_CLIENT_ID"):
        make_app(AUTH0_DOMAIN="test.us.auth0.com")


def test_refuses_to_start_without_an_access_model(make_app):
    """Auth0 configured but nobody allowed in is a misconfiguration, not a state."""
    with pytest.raises(RuntimeError, match="allowlist"):
        make_app(
            AUTH0_DOMAIN="test.us.auth0.com",
            AUTH0_CLIENT_ID="id",
            AUTH0_CLIENT_SECRET="secret",
        )


def test_open_signup_counts_as_an_access_model(make_app):
    app = make_app(
        AUTH0_DOMAIN="test.us.auth0.com",
        AUTH0_CLIENT_ID="id",
        AUTH0_CLIENT_SECRET="secret",
        OPEN_SIGNUP="1",
    )
    assert app is not None


def test_boots_with_a_valid_config(make_app, auth_env):
    app = make_app(**auth_env)
    assert "login" in {rule.endpoint for rule in app.url_map.iter_rules()}


def test_allow_no_auth_is_the_only_way_to_run_without_a_login(make_app):
    app = make_app(ALLOW_NO_AUTH="1")
    assert "login" not in {rule.endpoint for rule in app.url_map.iter_rules()}


# --------------------------------------------------------------------------
# Routes are actually protected
# --------------------------------------------------------------------------

@pytest.mark.parametrize("method,path", [
    ("GET", "/"), ("POST", "/upload"), ("POST", "/clear"),
])
def test_routes_redirect_to_login_when_signed_out(make_app, auth_env, method, path):
    client = make_app(**auth_env).test_client()
    response = client.open(path, method=method)
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


@pytest.mark.parametrize("path", ["/ask", "/reset"])
def test_api_routes_answer_401_when_signed_out(make_app, auth_env, path):
    client = make_app(**auth_env).test_client()
    assert client.post(path).status_code == 401


def test_a_session_cannot_outlive_approval(make_app, auth_env, login):
    """The allowlist is re-checked every request, not just at login."""
    app = make_app(**auth_env)
    client = app.test_client()
    login(client, "owner@example.com")
    assert client.get("/").status_code == 200

    # The owner is removed from the allowlist; the next click must be refused.
    import os
    os.environ["ALLOWED_EMAILS"] = "someone-else@example.com"
    response = client.get("/")
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


def test_signed_in_user_reaches_the_app(client):
    assert client.get("/").status_code == 200


# --------------------------------------------------------------------------
# The allowlist itself
# --------------------------------------------------------------------------

@pytest.mark.parametrize("email,allowed", [
    ("owner@example.com", True),
    ("OWNER@EXAMPLE.COM", True),          # case-insensitive
    ("  owner@example.com", False),       # not trimmed by us; must not match loosely
    ("owner@example.com.evil.com", False),  # domain-suffix trick
    ("attacker@example.com", False),
    ("", False),
    (None, False),
])
def test_allowlist_exact_addresses(set_env, email, allowed):
    set_env(ALLOWED_EMAILS="owner@example.com")
    assert auth.email_allowed(email) is allowed


@pytest.mark.parametrize("email,allowed", [
    ("anyone@corp.io", True),
    ("anyone@CORP.IO", True),
    ("anyone@notcorp.io", False),
    ("anyone@corp.io.evil.com", False),
])
def test_allowlist_domains(set_env, email, allowed):
    set_env(ALLOWED_EMAIL_DOMAINS="corp.io")
    assert auth.email_allowed(email) is allowed


def test_allowlist_accepts_an_at_prefixed_domain(set_env):
    set_env(ALLOWED_EMAIL_DOMAINS="@corp.io")
    assert auth.email_allowed("anyone@corp.io") is True


def test_allowlist_fails_closed_with_no_configuration(set_env):
    set_env()
    assert auth.email_allowed("anyone@example.com") is False


def test_open_signup_allows_any_verified_email(set_env):
    set_env(OPEN_SIGNUP="1")
    assert auth.email_allowed("anyone@example.com") is True


def test_an_allowlist_overrides_open_signup(set_env):
    set_env(OPEN_SIGNUP="1", ALLOWED_EMAILS="owner@example.com")
    assert auth.email_allowed("anyone@example.com") is False
    assert auth.email_allowed("owner@example.com") is True


# --------------------------------------------------------------------------
# Open redirect
# --------------------------------------------------------------------------

@pytest.mark.parametrize("dest,expected", [
    ("/reports", "/reports"),
    ("/a/b?c=1", "/a/b?c=1"),
    ("//evil.tld", "/"),          # protocol-relative: browsers go off-site
    ("/\\evil.tld", "/"),         # backslash variant, same effect
    ("https://evil.tld", "/"),
    ("javascript:alert(1)", "/"),
    ("", "/"),
    (None, "/"),
])
def test_callback_only_redirects_locally(make_app, auth_env, monkeypatch, dest, expected):
    app = make_app(**auth_env)
    monkeypatch.setattr(
        auth.oauth.auth0, "authorize_access_token",
        lambda *a, **k: {"userinfo": {"email": "owner@example.com", "email_verified": True}},
    )
    client = app.test_client()
    url = "/callback" if dest is None else f"/callback?next={dest}"
    response = client.get(url)
    assert response.status_code == 302
    assert response.headers["Location"] == expected


def test_callback_refuses_an_unapproved_email(make_app, auth_env, monkeypatch):
    app = make_app(**auth_env)
    monkeypatch.setattr(
        auth.oauth.auth0, "authorize_access_token",
        lambda *a, **k: {"userinfo": {"email": "attacker@evil.com", "email_verified": True}},
    )
    response = app.test_client().get("/callback")
    assert response.status_code == 403


def test_callback_refuses_an_unverified_email(make_app, auth_env, monkeypatch):
    app = make_app(**auth_env)
    monkeypatch.setattr(
        auth.oauth.auth0, "authorize_access_token",
        lambda *a, **k: {"userinfo": {"email": "owner@example.com", "email_verified": False}},
    )
    response = app.test_client().get("/callback")
    assert response.status_code == 403
