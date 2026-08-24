"""Auth0 hosted-login authentication with a server-side allowlist.

Login uses Auth0 Universal Login (configured for passwordless email codes in the
Auth0 dashboard): the app never sees a password, and Auth0 sends the codes and
throttles abuse. After Auth0 verifies the email, we enforce our OWN allowlist in
the callback -- only approved addresses get a session, everyone else is refused
even though they received a valid code. This keeps the "who is allowed" decision
in our code, not just in Auth0's.

Auth is active only when ``AUTH0_DOMAIN`` is set. Because an unset domain would
leave every route public, the app REFUSES TO START in that case -- running
without a login has to be asked for explicitly with ``ALLOW_NO_AUTH=1``, which
is for a trusted local machine only. A deployment that forgets the Auth0
variables therefore fails to boot instead of silently serving everyone's data to
the internet. See ``.env.example``.

Env vars:
    AUTH0_DOMAIN           e.g. your-tenant.us.auth0.com   (enables auth)
    AUTH0_CLIENT_ID
    AUTH0_CLIENT_SECRET
    AUTH0_CALLBACK_URL     optional; else derived from the request
    AUTH0_CONNECTION       optional; set to "email" to force the passwordless
                           email-code screen directly
    ALLOWED_EMAILS         comma-separated approved addresses
    ALLOWED_EMAIL_DOMAINS  comma-separated approved domains (e.g. bonn.in)
    ALLOW_NO_AUTH          "1" to run with NO login at all (local dev only)
"""
import os
from functools import wraps
from urllib.parse import urlencode, quote_plus

from flask import (
    session, redirect, url_for, request, jsonify, render_template, current_app
)
from authlib.integrations.flask_client import OAuth

oauth = OAuth()


def _split_env(name):
    return {v.strip().lower() for v in os.getenv(name, "").split(",") if v.strip()}


def _allowed_emails():
    return _split_env("ALLOWED_EMAILS")


def _allowed_domains():
    return {d.lstrip("@") for d in _split_env("ALLOWED_EMAIL_DOMAINS")}


def _open_signup() -> bool:
    return os.getenv("OPEN_SIGNUP", "").lower() in ("1", "true", "yes")


def email_allowed(email: str) -> bool:
    """Whether a verified email may use the app.

    Three modes, in priority order:
    * An allowlist is set (ALLOWED_EMAILS / ALLOWED_EMAIL_DOMAINS) -> only those
      addresses/domains get in (invite-only).
    * Else OPEN_SIGNUP=1 -> any Auth0-verified email may sign up (public,
      multi-tenant SaaS -- each user still only ever sees their own data).
    * Else -> deny everyone, so an unconfigured deployment fails CLOSED rather
      than accidentally exposing sensitive data to the whole internet.
    """
    if not email:
        return False
    email = email.lower()
    emails, domains = _allowed_emails(), _allowed_domains()
    if emails or domains:
        return email in emails or email.rsplit("@", 1)[-1] in domains
    return _open_signup()


def auth_enabled() -> bool:
    return bool(os.getenv("AUTH0_DOMAIN"))


def _no_auth_allowed() -> bool:
    """Whether running with NO login at all has been explicitly requested."""
    return os.getenv("ALLOW_NO_AUTH", "").lower() in ("1", "true", "yes")


def current_user():
    return session.get("user")


def require_login(api: bool = False):
    """Decorator: block a route unless a user is signed in.

    ``api=True`` returns a 401 JSON line (for the fetch/stream endpoints);
    otherwise it redirects to the Auth0 login. A no-op when auth is disabled.
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not auth_enabled():
                return fn(*args, **kwargs)
            user = session.get("user")
            # Re-check the allowlist on EVERY request, not just at login. This way
            # removing someone from the list (or tightening it) revokes their
            # access on their very next click -- an existing session can never
            # outlive approval, and any stale session from a looser earlier config
            # is dropped immediately.
            if not user or not email_allowed(user.get("email", "")):
                session.clear()
                if api:
                    return jsonify({"type": "error", "message": "Your session ended. Please sign in again."}), 401
                return redirect(url_for("login", next=request.path))
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def init_auth(app):
    """Wire up Auth0 + the login/callback/logout routes, if configured."""
    domain = os.getenv("AUTH0_DOMAIN")
    if not domain:
        # Fail CLOSED. Without a domain there is no login, so every route -- upload,
        # ask, clear -- would be open to the internet. A deployment that forgets the
        # Auth0 vars must break loudly here rather than come up unprotected.
        if not _no_auth_allowed():
            raise RuntimeError(
                "AUTH0_DOMAIN is not set, so no one could be signed in and every route "
                "would be PUBLIC. Set AUTH0_DOMAIN, AUTH0_CLIENT_ID, AUTH0_CLIENT_SECRET "
                "and ALLOWED_EMAILS (see .env.example). To run with no login at all on a "
                "trusted local machine, set ALLOW_NO_AUTH=1."
            )
        app.logger.warning(
            "ALLOW_NO_AUTH is set -- running WITHOUT authentication. Every route is "
            "public. Never use this for a deployment."
        )
        return

    missing = [
        name for name in ("AUTH0_CLIENT_ID", "AUTH0_CLIENT_SECRET")
        if not os.getenv(name)
    ]
    if missing:
        raise RuntimeError(
            f"AUTH0_DOMAIN is set but {', '.join(missing)} missing -- login cannot work. "
            "Set the full set of Auth0 credentials (see .env.example)."
        )
    if not _allowed_emails() and not _allowed_domains() and not _open_signup():
        raise RuntimeError(
            "No allowlist configured: set ALLOWED_EMAILS (and/or ALLOWED_EMAIL_DOMAINS) "
            "so approved users can sign in, or OPEN_SIGNUP=1 for a public deployment. "
            "Starting without either would let nobody in."
        )

    oauth.init_app(app)
    oauth.register(
        "auth0",
        client_id=os.environ["AUTH0_CLIENT_ID"],
        client_secret=os.environ["AUTH0_CLIENT_SECRET"],
        client_kwargs={"scope": "openid profile email"},
        server_metadata_url=f"https://{domain}/.well-known/openid-configuration",
    )

    @app.route("/login")
    def login():
        redirect_uri = os.getenv("AUTH0_CALLBACK_URL") or url_for("callback", _external=True)
        params = {}
        connection = os.getenv("AUTH0_CONNECTION")
        if connection:  # e.g. "email" -> go straight to the passwordless code screen
            params["connection"] = connection
        return oauth.auth0.authorize_redirect(redirect_uri=redirect_uri, **params)

    @app.route("/callback")
    def callback():
        token = oauth.auth0.authorize_access_token()  # validates the ID token
        info = token.get("userinfo") or {}
        email = (info.get("email") or "").lower()

        # Only a verified email that is on our allowlist gets in.
        if not email or not info.get("email_verified") or not email_allowed(email):
            session.clear()
            return render_template("denied.html", email=email), 403

        # Fresh session on login (prevents session fixation).
        session.clear()
        session["user"] = {"email": email, "name": info.get("name") or email}
        # Only allow local redirects. "/foo" is ours, but "//evil.tld" and
        # "/\evil.tld" are protocol-relative URLs a browser sends off-site, so a
        # leading-slash test alone is an open redirect.
        dest = request.args.get("next") or ""
        if not dest.startswith("/") or dest[:2] in ("//", "/\\"):
            dest = url_for("index")
        return redirect(dest)

    @app.route("/logout")
    def logout():
        session.clear()
        params = {
            "returnTo": url_for("index", _external=True),
            "client_id": os.environ["AUTH0_CLIENT_ID"],
        }
        return redirect(f"https://{domain}/v2/logout?" + urlencode(params, quote_via=quote_plus))
