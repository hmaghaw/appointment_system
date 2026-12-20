"""
Integration tests for the account API (routes/auth.py).

They need a MySQL database loaded with db/init/01-schema.sql, the language data
and db/migrations/2026-12-20_social_login.sql. Point at it with
DB_HOST / DB_USER / DB_PASSWORD / DB_NAME and set RUN_DB_TESTS=1.
Email and the Google/LinkedIn HTTP calls are replaced with fakes.
"""
import os
import uuid

import pytest

if os.getenv("RUN_DB_TESTS") != "1":
    pytest.skip("set RUN_DB_TESTS=1 with a MySQL test database to run", allow_module_level=True)

os.environ.setdefault("JWT_SECRET_KEY", "test-secret")
os.environ.setdefault("GOOGLE_CLIENT_ID", "gid")
os.environ.setdefault("GOOGLE_CLIENT_SECRET", "gsecret")
os.environ.setdefault("LINKEDIN_CLIENT_ID", "lid")
os.environ.setdefault("LINKEDIN_CLIENT_SECRET", "lsecret")
os.environ.setdefault("FRONTEND_URL", "https://admin.polydial.com")

from flask import Flask  # noqa: E402

from appointment_app.routes import auth as auth_module  # noqa: E402
from appointment_app.services import oauth_providers  # noqa: E402
from appointment_app.services.auth_token_validator import generate_jwt_token  # noqa: E402

CALLBACK = "https://admin.polydial.com/auth/{}/callback"


@pytest.fixture
def sent(monkeypatch):
    mails = []

    def fake_send(trigger_event, to, **kw):
        mails.append({"event": trigger_event, "to": to, **kw})
        return {"success": True}

    monkeypatch.setattr(auth_module, "send_email_notification", fake_send)
    monkeypatch.setattr(auth_module, "create_stripe_customer", lambda *a, **k: None)
    return mails


@pytest.fixture
def client(sent):
    app = Flask(__name__)
    app.register_blueprint(auth_module.bp, url_prefix="/api/auth")
    return app.test_client()


def unique_email(tag="u"):
    return f"{tag}-{uuid.uuid4().hex[:10]}@example.com"


def token_from(url):
    return url.split("token=", 1)[1]


def signup(client, email, password="password123"):
    return client.post("/api/auth/signup", json={
        "first_name": "Dana", "last_name": "Lee", "email": email,
        "business_name": f"Biz {uuid.uuid4().hex[:8]}", "phone": "+15550001111", "password": password,
    })


def fake_provider(monkeypatch, info):
    monkeypatch.setattr(oauth_providers.Provider, "exchange_code", lambda self, code, redirect_uri: "access")
    monkeypatch.setattr(oauth_providers.Provider, "fetch_profile", lambda self, token: self.normalize(info))


def social_login(client, provider):
    start = client.post(f"/api/auth/oauth/{provider}/start", json={"redirect_uri": CALLBACK.format(provider)})
    assert start.status_code == 200, start.get_json()
    state = start.get_json()["state"]
    return client.post(f"/api/auth/oauth/{provider}/callback", json={"code": "abc", "state": state})


def test_signup_verify_login(client, sent):
    email = unique_email()
    r = signup(client, email)
    assert r.status_code == 201, r.get_json()
    assert "access_token" not in r.get_json()  # no session before the email is verified

    r = client.post("/api/auth/login", json={"email": email, "password": "password123"})
    assert r.status_code == 403 and r.get_json()["error"] == "email_not_verified"

    verify = token_from(sent[-1]["verify_url"])
    # A verification token is not a session token.
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {verify}"}).status_code == 401

    r = client.post("/api/auth/verify-email", json={"token": verify})
    assert r.status_code == 200 and r.get_json()["user"]["email_verified"] is True

    r = client.post("/api/auth/login", json={"email": email.upper(), "password": "password123"})
    assert r.status_code == 200
    data = r.get_json()
    assert data["token"] == data["access_token"]
    assert data["business"]["business_id"] == data["user"]["business_id"]

    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {data['token']}"})
    assert me.status_code == 200 and me.get_json()["user"]["providers"] == ["email"]


def test_duplicate_signup_and_bad_password(client):
    email = unique_email()
    assert signup(client, email).status_code == 201
    assert signup(client, email).status_code == 409
    r = client.post("/api/auth/login", json={"email": email, "password": "wrong-password"})
    assert r.status_code == 401 and r.get_json()["error"] == "invalid_credentials"
    r = client.post("/api/auth/login", json={"email": unique_email(), "password": "whatever123"})
    assert r.status_code == 401


def test_password_reset_is_single_use(client, sent):
    email = unique_email()
    signup(client, email)
    client.post("/api/auth/verify-email", json={"token": token_from(sent[-1]["verify_url"])})

    client.post("/api/auth/forgot-password", json={"email": email})
    reset = token_from(sent[-1]["reset_url"])
    r = client.post("/api/auth/reset-password", json={"token": reset, "password": "newpassword1"})
    assert r.status_code == 200, r.get_json()
    r = client.post("/api/auth/reset-password", json={"token": reset, "password": "another-pass"})
    assert r.status_code == 400
    assert client.post("/api/auth/login", json={"email": email, "password": "newpassword1"}).status_code == 200


def test_legacy_aliases(client, sent):
    email = unique_email()
    r = client.post("/api/auth/signup", json={
        "businessName": f"Legacy {uuid.uuid4().hex[:6]}", "adminFirstName": "Old", "adminLastName": "Form",
        "email": email, "password": "password123", "adminPhone": "+15550002222"})
    assert r.status_code == 201
    assert client.post("/api/auth/resend_verify_email", json={"email": email}).status_code == 200
    # A link mailed by the old code carried a plain session JWT.
    old_token = generate_jwt_token({"id": r.get_json()["user"]["id"], "email": email,
                                    "business_id": r.get_json()["user"]["business_id"], "role": "admin"})
    r = client.get("/api/auth/verify-email", headers={"Authorization": f"Bearer {old_token}"})
    assert r.status_code == 200
    assert client.post("/api/auth/request-password-reset", json={"email": email}).status_code == 200


def test_google_signup_creates_business(client, monkeypatch, sent):
    email = unique_email("g")
    fake_provider(monkeypatch, {"sub": f"g-{uuid.uuid4().hex}", "email": email, "email_verified": True,
                                "given_name": "Gail", "family_name": "Ng", "picture": "https://x/p.png"})
    r = social_login(client, "google")
    assert r.status_code == 201, r.get_json()
    data = r.get_json()
    assert data["is_new_user"] is True
    assert data["user"]["providers"] == ["google"]
    assert data["business"]["name"] == "Gail's business"
    assert sent[-1]["event"] == "user_signed_up"

    again = social_login(client, "google")
    assert again.status_code == 200 and again.get_json()["user"]["id"] == data["user"]["id"]

    r = client.post("/api/auth/login", json={"email": email, "password": "password123"})
    assert r.get_json()["error"] == "social_login_required"


def test_linkedin_links_to_existing_verified_account(client, monkeypatch, sent):
    email = unique_email("li")
    signup(client, email)
    client.post("/api/auth/verify-email", json={"token": token_from(sent[-1]["verify_url"])})
    fake_provider(monkeypatch, {"sub": f"li-{uuid.uuid4().hex}", "email": email, "email_verified": True,
                                "given_name": "Dana", "family_name": "Lee"})
    r = social_login(client, "linkedin")
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["user"]["providers"] == ["email", "linkedin"]
    # The password still works.
    assert client.post("/api/auth/login", json={"email": email, "password": "password123"}).status_code == 200


def test_social_takes_over_unverified_account_and_drops_its_password(client, monkeypatch):
    email = unique_email("squat")
    signup(client, email, password="squatter-pass")
    fake_provider(monkeypatch, {"sub": f"g-{uuid.uuid4().hex}", "email": email, "email_verified": True,
                                "given_name": "Real", "family_name": "Owner"})
    r = social_login(client, "google")
    assert r.status_code == 200 and r.get_json()["user"]["providers"] == ["google"]
    r = client.post("/api/auth/login", json={"email": email, "password": "squatter-pass"})
    assert r.get_json()["error"] == "social_login_required"


def test_unverified_provider_email_does_not_link(client, monkeypatch, sent):
    email = unique_email("nv")
    signup(client, email)
    fake_provider(monkeypatch, {"sub": f"li-{uuid.uuid4().hex}", "email": email, "email_verified": False})
    r = social_login(client, "linkedin")
    assert r.status_code == 400


def test_oauth_rejects_foreign_redirect_and_bad_state(client):
    r = client.post("/api/auth/oauth/google/start", json={"redirect_uri": "https://evil.example/auth/google/callback"})
    assert r.status_code == 400
    r = client.post("/api/auth/oauth/google/start", json={"redirect_uri": CALLBACK.format("linkedin")})
    assert r.status_code == 400
    r = client.post("/api/auth/oauth/google/callback", json={"code": "abc", "state": "forged"})
    assert r.status_code == 400
    start = client.post("/api/auth/oauth/linkedin/start", json={"redirect_uri": CALLBACK.format("linkedin")})
    r = client.post("/api/auth/oauth/google/callback", json={"code": "abc", "state": start.get_json()["state"]})
    assert r.status_code == 400  # state minted for a different provider
    assert client.post("/api/auth/oauth/microsoft/start", json={}).status_code == 404  # not configured


def test_social_signup_can_be_turned_off_per_portal(client, monkeypatch):
    fake_provider(monkeypatch, {"sub": f"g-{uuid.uuid4().hex}", "email": unique_email("r"), "email_verified": True})
    start = client.post("/api/auth/oauth/google/start",
                        json={"redirect_uri": CALLBACK.format("google"), "allow_signup": False})
    r = client.post("/api/auth/oauth/google/callback", json={"code": "abc", "state": start.get_json()["state"]})
    assert r.status_code == 400 and "no PolyDial account" in r.get_json()["message"]


def test_providers_list(client):
    ids = [p["id"] for p in client.get("/api/auth/oauth/providers").get_json()["providers"]]
    assert ids == ["google", "linkedin"]
