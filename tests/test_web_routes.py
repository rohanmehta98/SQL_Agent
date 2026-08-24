"""Route contracts: health check, upload validation, and session handling."""
import io

import src.web.app as web_app
from src.core.store import dataset_store


# --------------------------------------------------------------------------
# /healthz
# --------------------------------------------------------------------------

def test_healthz_is_reachable_without_signing_in(make_app, auth_env):
    """A load balancer cannot log in."""
    response = make_app(**auth_env).test_client().get("/healthz")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}


def test_healthz_sets_no_session_cookie(make_app, auth_env):
    """A probe every few seconds must not mint a session on each poll."""
    response = make_app(**auth_env).test_client().get("/healthz")
    assert "Set-Cookie" not in response.headers


def test_healthz_is_not_cached(make_app, auth_env):
    """A cached 'ok' would keep reporting healthy after the worker died."""
    response = make_app(**auth_env).test_client().get("/healthz")
    assert response.headers["Cache-Control"] == "no-store"


def test_healthz_leaks_nothing_about_internal_state(make_app, auth_env):
    """Unauthenticated and internet-reachable: the body is a constant."""
    client = make_app(**auth_env).test_client()
    first = client.get("/healthz").get_data(as_text=True)
    second = client.get("/healthz").get_data(as_text=True)
    assert first == second
    body = first.lower()
    for leak in ("auth", "version", "uptime", "memory", "dataset",
                 "user", "count", "host", "domain", "email"):
        assert leak not in body


def test_healthz_is_never_rate_limited(make_app, auth_env, monkeypatch):
    from src.web.ratelimit import RateLimiter
    monkeypatch.setattr(web_app, "ask_limiter", RateLimiter([(1, 3600)]))
    client = make_app(**auth_env).test_client()
    assert all(client.get("/healthz").status_code == 200 for _ in range(20))


def test_healthz_rejects_other_methods(make_app, auth_env):
    assert make_app(**auth_env).test_client().post("/healthz").status_code == 405


# --------------------------------------------------------------------------
# /upload
# --------------------------------------------------------------------------

def _csv(name="sales.csv"):
    return {"file": (io.BytesIO(b"region,revenue\nNorth,100\nSouth,200\n"), name)}


def test_upload_loads_a_dataset(client):
    response = client.post("/upload", data=_csv(), content_type="multipart/form-data")
    assert response.status_code == 302
    with client.session_transaction() as sess:
        assert dataset_store.get(sess["sid"]) is not None


def test_upload_rejects_an_unsupported_extension(client):
    client.post("/upload", data=_csv("payload.exe"), content_type="multipart/form-data")
    with client.session_transaction() as sess:
        assert dataset_store.get(sess.get("sid")) is None
        assert any("Unsupported file type" in m for m in dict(sess["_flashes"]).values())


def test_upload_with_no_file_is_handled(client):
    response = client.post("/upload", data={}, content_type="multipart/form-data")
    assert response.status_code == 302
    with client.session_transaction() as sess:
        assert any("No file selected" in m for m in dict(sess["_flashes"]).values())


def _files(*names):
    """A multi-file upload: every file posted under the same 'file' field."""
    return {"file": [
        (io.BytesIO(f"region,{n.split('.')[0]}\nNorth,1\nSouth,2\n".encode()), n)
        for n in names
    ]}


def test_upload_accepts_several_files_at_once(client):
    response = client.post(
        "/upload", data=_files("sales.csv", "targets.csv", "costs.csv"),
        content_type="multipart/form-data",
    )
    assert response.status_code == 302
    with client.session_transaction() as sess:
        entry = dataset_store.get(sess["sid"])
    assert entry is not None, "the multi-file upload did not land"
    assert set(entry.tables) == {"sales", "targets", "costs"}


def test_a_bad_file_rejects_the_whole_multi_file_upload(client):
    """Otherwise the user analyzes a dataset quietly missing one of their files."""
    client.post(
        "/upload", data=_files("sales.csv", "payload.exe"),
        content_type="multipart/form-data",
    )
    with client.session_transaction() as sess:
        assert dataset_store.get(sess.get("sid")) is None
        assert any("Unsupported file type" in m
                   for m in dict(sess["_flashes"]).values())


def test_a_single_file_upload_is_still_named_after_that_file(client):
    """One file must not start reporting itself as a batch."""
    client.post("/upload", data=_csv(), content_type="multipart/form-data")
    with client.session_transaction() as sess:
        entry = dataset_store.get(sess["sid"])
        assert entry.name == "sales.csv"
        assert any("Loaded 'sales.csv'" in m for m in dict(sess["_flashes"]).values())


def test_upload_starts_a_fresh_conversation(client):
    with client.session_transaction() as sess:
        sess["conv"] = 5
    client.post("/upload", data=_csv(), content_type="multipart/form-data")
    with client.session_transaction() as sess:
        assert sess["conv"] == 6


def test_clear_evicts_the_dataset(client):
    client.post("/upload", data=_csv(), content_type="multipart/form-data")
    client.post("/clear")
    with client.session_transaction() as sess:
        assert dataset_store.get(sess["sid"]) is None


# --------------------------------------------------------------------------
# /ask
# --------------------------------------------------------------------------

def test_ask_without_a_dataset_streams_an_error(client):
    response = client.post("/ask", data={"question": "total revenue?"})
    assert response.status_code == 200
    assert "upload" in response.get_data(as_text=True).lower()


def test_ask_with_no_question_streams_an_error(client):
    client.post("/upload", data=_csv(), content_type="multipart/form-data")
    response = client.post("/ask", data={"question": "   "})
    assert "enter a question" in response.get_data(as_text=True).lower()


def test_ask_survives_malformed_history(client):
    """history comes from the browser; bad JSON must not 500."""
    response = client.post("/ask", data={"question": "hi", "history": "{not json"})
    assert response.status_code == 200


def test_reset_bumps_the_conversation(client):
    with client.session_transaction() as sess:
        sess["conv"] = 2
    assert client.post("/reset").get_json() == {"ok": True}
    with client.session_transaction() as sess:
        assert sess["conv"] == 3


# --------------------------------------------------------------------------
# Session isolation
# --------------------------------------------------------------------------

def test_two_browsers_do_not_share_a_dataset(make_app, auth_env, login, monkeypatch):
    """Per-session isolation is the privacy promise for a multi-user app."""
    monkeypatch.setattr(web_app, "build_agent", lambda db: object())
    app = make_app(**auth_env)

    first, second = app.test_client(), app.test_client()
    login(first)
    login(second)
    first.post("/upload", data=_csv(), content_type="multipart/form-data")
    second.get("/")          # the second browser must get a session id of its own

    with first.session_transaction() as first_sess:
        first_sid = first_sess["sid"]
    with second.session_transaction() as second_sess:
        second_sid = second_sess.get("sid")

    # Without these two, the assertion below would be dataset_store.get(None),
    # which returns None whatever the store contains -- a test that cannot fail.
    assert second_sid, "second browser has no session id; the check would be vacuous"
    assert second_sid != first_sid

    assert dataset_store.get(second_sid) is None
    assert dataset_store.get(first_sid) is not None, "the upload did not land"

    dataset_store.remove(first_sid)
