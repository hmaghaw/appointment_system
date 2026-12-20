"""
PolyDial account API: sign-up, sign-in, email verification, password reset and
social sign-in (Google, LinkedIn, Microsoft). Mounted at /api/auth.

Replaces the old routes/user.py. Everything runs inside this API: there is no
n8n step left in the account flow, and emails go out over SMTP
(services/email_client.py).

Older paths used by the previous frontend are kept as aliases:
  /request-password-reset  -> /forgot-password
  /resend_verify_email     -> /resend-verification
  GET /verify-email with a Bearer header, and /reset-password with a Bearer header
"""
import hashlib
import json
import logging
import os
import re
import secrets
from datetime import datetime
from typing import Optional
from urllib.parse import urlparse

import jwt
from flask import Blueprint, jsonify, request
from werkzeug.security import check_password_hash, generate_password_hash

from appointment_app.database import get_db_cursor
from appointment_app.services.auth_token_validator import (
    SECRET_KEY,
    decode_purpose_token,
    generate_jwt_token,
    generate_purpose_token,
    verify_bearer_token,
)
from appointment_app.services.oauth_providers import OAuthError, Profile, enabled_providers, get_provider
from appointment_app.services.send_email_notification import send_email_notification

logger = logging.getLogger(__name__)

bp = Blueprint("auth", __name__)

SESSION_TTL = 24 * 60 * 60
VERIFY_TTL = 24 * 60 * 60
RESET_TTL = 30 * 60
OAUTH_STATE_TTL = 10 * 60
MIN_PASSWORD = 8
ADMIN_PERMISSIONS = ["read", "write", "delete", "manage_staff", "manage_appointments", "manage_business"]
EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
DEFAULT_TIMEZONE = "US/Eastern"
DEFAULT_LANGUAGE_VOICE_ID = 14  # Polly.Salli
CALLBACK_PATH_RE = re.compile(r"^/auth/(?:([a-z]+)/callback|callback/([a-z]+))/?$")


def frontend_url() -> str:
    return (os.getenv("FRONTEND_URL") or "https://admin.polydial.com").rstrip("/")


def allowed_redirect_origins() -> set:
    raw = os.getenv("OAUTH_REDIRECT_ORIGINS", "")
    origins = {o.strip().rstrip("/") for o in raw.split(",") if o.strip()}
    origins.add(frontend_url())
    if not raw:
        origins |= {"https://admin.polydial.com", "https://restaurant.polydial.com"}
    return origins


# --------------------------------------------------------------------------- helpers

def error(code: str, message: str, status: int, **extra):
    return jsonify({"success": False, "error": code, "message": message, **extra}), status


def body() -> dict:
    return request.get_json(silent=True) or {}


def bearer_from_header() -> Optional[str]:
    h = request.headers.get("Authorization", "")
    return h.split(" ", 1)[1].strip() if h.startswith("Bearer ") else None


def password_fingerprint(password_hash: Optional[str]) -> str:
    """Changes whenever the password changes, so a reset link works only once."""
    return hashlib.sha256((password_hash or "none").encode()).hexdigest()[:16]


def iso(v):
    return v.isoformat() if isinstance(v, datetime) else v


def find_user_by_email(cursor, email: str):
    cursor.execute("SELECT * FROM users WHERE email = %s", (email,))
    return cursor.fetchone()


def find_user_by_id(cursor, user_id: str):
    cursor.execute("SELECT * FROM users WHERE id = %s", (user_id,))
    return cursor.fetchone()


def linked_providers(cursor, user) -> list:
    providers = ["email"] if user.get("password_hash") else []
    try:
        cursor.execute("SELECT provider FROM user_identities WHERE user_id = %s", (user["id"],))
        providers += [r["provider"] for r in cursor.fetchall()]
    except Exception:  # table not migrated yet
        if user.get("auth_provider") and user["auth_provider"] != "email":
            providers += [p for p in user["auth_provider"].split(",") if p != "email"]
    return sorted(set(providers))


def format_user(user, providers=None) -> dict:
    perms = user.get("permissions")
    if isinstance(perms, str):
        try:
            perms = json.loads(perms)
        except ValueError:
            perms = []
    return {
        "id": user["id"],
        "email": user["email"],
        "first_name": user["first_name"],
        "last_name": user["last_name"],
        "full_name": f"{user['first_name']} {user['last_name']}".strip(),
        "role": user["role"],
        "business_id": user["business_id"],
        "permissions": perms or [],
        "phone": user.get("phone"),
        "avatar_url": user.get("profile_picture_url"),
        "auth_provider": user.get("auth_provider") or "email",
        "providers": providers or [],
        "email_verified": bool(user.get("email_verified")),
        "active": bool(user.get("active")),
        "last_login": iso(user.get("last_login")),
    }


def format_business(cursor, business_id) -> Optional[dict]:
    cursor.execute("SELECT * FROM business WHERE business_id = %s", (business_id,))
    b = cursor.fetchone()
    if not b:
        return None
    return {
        "business_id": b["business_id"],
        "id": b["business_id"],  # legacy frontend field
        "name": b["name"],
        "business_type": b.get("business_type"),
        "timezone": b.get("timezone"),
        "status": b.get("status"),
        "balance_cents": b.get("balance_cents", 0),
        "is_auto_recharge": bool(b.get("is_auto_recharge")),
        "recharge_threshold": b.get("recharge_threshold"),
        "recharge_amount": b.get("recharge_amount"),
        "address": b.get("address"),
        "branch_phone_number": b.get("branch_phone_number"),
        "provider": "polydial",
    }


def session_response(cursor, user, status=200, **extra):
    """Signed-in response. Carries the new shape (token/user) and the legacy one (access_token/admin)."""
    cursor.execute("UPDATE users SET last_login = UTC_TIMESTAMP() WHERE id = %s", (user["id"],))
    user = find_user_by_id(cursor, user["id"])
    token = generate_jwt_token(user, validity=SESSION_TTL)
    u = format_user(user, linked_providers(cursor, user))
    payload = {
        "success": True,
        "token": token,
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": SESSION_TTL,
        "user": u,
        "admin": u,
        "business": format_business(cursor, user["business_id"]),
        **extra,
    }
    return jsonify(payload), status


def create_business_with_admin(cursor, *, business_name, first_name, last_name, email, phone=None,
                               password_hash=None, auth_provider="email", social_id=None,
                               email_verified=False, active=False, picture=None):
    """Create a business, its default hours and language, and its first admin user. Returns the user id."""
    cursor.execute(
        "INSERT INTO business (name, timezone, status) VALUES (%s, %s, %s)",
        (business_name, DEFAULT_TIMEZONE, "active"),
    )
    business_id = cursor.lastrowid
    for day in range(7):
        closed = day >= 5  # Saturday, Sunday
        cursor.execute(
            "INSERT INTO business_hours (business_id, day_of_week, open_time, close_time, is_closed) "
            "VALUES (%s, %s, %s, %s, %s)",
            (business_id, day, None if closed else "09:00:00", None if closed else "17:00:00", closed),
        )
    cursor.execute(
        "INSERT INTO business_languages (business_id, language_code, is_default, language_voice_id) "
        "VALUES (%s, %s, %s, %s)",
        (business_id, "en", True, DEFAULT_LANGUAGE_VOICE_ID),
    )
    user_id = f"user_{secrets.token_hex(8)}"
    cursor.execute(
        """
        INSERT INTO users (id, email, password_hash, first_name, last_name, role, business_id, auth_provider,
                           social_id, profile_picture_url, active, email_verified, permissions, phone,
                           created_at, updated_at)
        VALUES (%s, %s, %s, %s, %s, 'admin', %s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
        """,
        (user_id, email, password_hash, first_name, last_name, business_id, auth_provider, social_id, picture,
         active, email_verified, json.dumps(ADMIN_PERMISSIONS), phone),
    )
    return user_id, business_id


def create_stripe_customer(business_id, user_id, phone, email, name):
    """Best effort: a Stripe outage must not block sign-up."""
    try:
        from appointment_app.routes.stripe import create_stripe_customer_for_business
        return create_stripe_customer_for_business(business_id, user_id, phone, email, name)
    except Exception:
        logger.exception("Stripe customer creation failed for business %s", business_id)
        return None


def send_quietly(trigger_event, to, **kwargs) -> bool:
    try:
        result = send_email_notification(trigger_event=trigger_event, to=to, **kwargs)
        if not result.get("success"):
            logger.error("Email %s to %s failed: %s", trigger_event, to, result.get("error"))
        return bool(result.get("success"))
    except Exception:
        logger.exception("Email %s to %s failed", trigger_event, to)
        return False


def send_verification(user) -> bool:
    token = generate_purpose_token("verify_email", {"user_id": user["id"], "email": user["email"]}, VERIFY_TTL)
    return send_quietly(
        "email_verification", user["email"],
        first_name=user["first_name"],
        verify_url=f"{frontend_url()}/verify-email?token={token}",
        expires_minutes=VERIFY_TTL // 60,
    )


# --------------------------------------------------------------------------- email + password

@bp.route("/signup", methods=["POST"])
def signup():
    d = body()
    # Accept the new field names and the old onboarding ones.
    business_name = (d.get("business_name") or d.get("businessName") or "").strip()
    first_name = (d.get("first_name") or d.get("adminFirstName") or "").strip()
    last_name = (d.get("last_name") or d.get("adminLastName") or "").strip()
    email = (d.get("email") or "").strip().lower()
    phone = (d.get("phone") or d.get("adminPhone") or "").strip() or None
    password = d.get("password") or ""

    if not all([business_name, first_name, last_name, email, password]):
        return error("missing_fields", "Fill in your name, email, business name and password.", 400)
    if not EMAIL_RE.match(email):
        return error("invalid_email", "Enter a valid email address.", 400)
    if len(password) < MIN_PASSWORD:
        return error("weak_password", f"Use at least {MIN_PASSWORD} characters for your password.", 400)

    try:
        with get_db_cursor(commit=True) as cursor:
            if find_user_by_email(cursor, email):
                return error("user_exists", "An account with this email already exists. Sign in instead.", 409)
            cursor.execute("SELECT business_id FROM business WHERE name = %s", (business_name,))
            if cursor.fetchone():
                return error("business_exists", "A business with this name already exists.", 409)
            user_id, business_id = create_business_with_admin(
                cursor, business_name=business_name, first_name=first_name, last_name=last_name, email=email,
                phone=phone, password_hash=generate_password_hash(password, method="pbkdf2:sha256"),
            )
    except Exception:
        logger.exception("Sign-up failed for %s", email)
        return error("signup_failed", "We couldn't create your account. Please try again.", 500)

    stripe_id = create_stripe_customer(business_id, user_id, phone, email, f"{business_name} - {first_name} {last_name}")
    sent = send_verification({"id": user_id, "email": email, "first_name": first_name})
    return jsonify({
        "success": True,
        "message": "Account created. Check your inbox to verify your email.",
        "verification_email_sent": sent,
        "stripe_status": "customer_created" if stripe_id else "customer_creation_failed",
        "user": {"id": user_id, "email": email, "first_name": first_name, "last_name": last_name,
                 "role": "admin", "business_id": business_id, "business_name": business_name,
                 "active": False, "email_verified": False},
    }), 201


@bp.route("/login", methods=["POST"])
def login():
    d = body()
    email = (d.get("email") or "").strip().lower()
    password = d.get("password") or ""
    if not email or not password:
        return error("missing_credentials", "Enter your email and password.", 400)

    with get_db_cursor(commit=True) as cursor:
        user = find_user_by_email(cursor, email)
        if not user:
            return error("invalid_credentials", "That email and password don't match an account.", 401)
        if not user.get("password_hash"):
            providers = [p for p in linked_providers(cursor, user) if p != "email"]
            names = " or ".join(p.capitalize() for p in providers) or "social sign-in"
            return error("social_login_required",
                         f"This account signs in with {names}. Use that button, or reset your password to add one.",
                         401, providers=providers)
        if not check_password_hash(user["password_hash"], password):
            return error("invalid_credentials", "That email and password don't match an account.", 401)
        if not user.get("email_verified"):
            return error("email_not_verified", "Verify your email first. We can resend the link.", 403)
        if not user.get("active"):
            return error("inactive_user", "This account is turned off. Ask your administrator to turn it back on.", 403)
        return session_response(cursor, user)


@bp.route("/me", methods=["GET"])
def me():
    payload, err = verify_bearer_token(request)
    if err:
        return error("unauthorized", "Sign in to continue.", 401)
    with get_db_cursor() as cursor:
        user = find_user_by_id(cursor, payload.get("user_id"))
        if not user or not user.get("active"):
            return error("unauthorized", "Sign in to continue.", 401)
        return jsonify({
            "success": True,
            "user": format_user(user, linked_providers(cursor, user)),
            "business": format_business(cursor, user["business_id"]),
        })


@bp.route("/logout", methods=["POST"])
def logout():
    # Sessions are stateless JWTs; the client drops its token.
    return jsonify({"success": True})


def _token_from_request() -> Optional[str]:
    return body().get("token") or request.args.get("token") or bearer_from_header()


@bp.route("/verify-email", methods=["POST", "GET"])
def verify_email():
    token = _token_from_request()
    payload, err = decode_purpose_token(token, "verify_email")
    if err and token:
        # Links mailed before this release carry a plain session token. Honour them until they expire.
        try:
            legacy = jwt.decode(token, SECRET_KEY, algorithms=["HS256"], options={"require": ["exp"]})
            if not legacy.get("purpose") and legacy.get("user_id"):
                payload, err = legacy, None
        except jwt.InvalidTokenError:
            pass
    if err:
        return error("verification_failed", f"{err}. Request a new verification email from the sign-in page.", 400)

    with get_db_cursor(commit=True) as cursor:
        user = find_user_by_id(cursor, payload["user_id"])
        if not user or user["email"].lower() != str(payload.get("email", user["email"])).lower():
            return error("verification_failed", "This link is invalid.", 400)
        # First verification activates the account; it must not re-enable one an admin turned off later.
        cursor.execute(
            "UPDATE users SET active = IF(email_verified, active, TRUE), email_verified = TRUE WHERE id = %s",
            (user["id"],),
        )
        user = find_user_by_id(cursor, user["id"])
        if not user.get("active"):
            return error("inactive_user", "Your email is verified, but this account is turned off.", 403)
        return session_response(cursor, user, message="Email verified.")


@bp.route("/resend-verification", methods=["POST"])
@bp.route("/resend_verify_email", methods=["POST"])
def resend_verification():
    email = (body().get("email") or "").strip().lower()
    if email:
        with get_db_cursor() as cursor:
            user = find_user_by_email(cursor, email)
        if user and not user.get("email_verified"):
            send_verification(user)
    return jsonify({"success": True, "message": "If that account still needs verifying, we sent a new link."})


@bp.route("/forgot-password", methods=["POST"])
@bp.route("/request-password-reset", methods=["POST"])
def forgot_password():
    email = (body().get("email") or "").strip().lower()
    if not email:
        return error("missing_email", "Enter your email address.", 400)
    with get_db_cursor() as cursor:
        user = find_user_by_email(cursor, email)
    if user and user.get("active") and user.get("email_verified"):
        token = generate_purpose_token(
            "reset_password",
            {"user_id": user["id"], "email": user["email"], "pwd": password_fingerprint(user.get("password_hash"))},
            RESET_TTL,
        )
        send_quietly("password_reset_request", user["email"], first_name=user["first_name"],
                     reset_url=f"{frontend_url()}/reset-password?token={token}", ttl_minutes=RESET_TTL // 60)
    return jsonify({"success": True, "message": "If that email has an account, a reset link is on its way."})


@bp.route("/reset-password", methods=["POST"])
def reset_password():
    d = body()
    password = d.get("password") or ""
    payload, err = decode_purpose_token(_token_from_request(), "reset_password")
    if err:
        return error("invalid_token", f"{err}. Request a new reset link.", 400)
    if len(password) < MIN_PASSWORD:
        return error("weak_password", f"Use at least {MIN_PASSWORD} characters for your password.", 400)

    with get_db_cursor(commit=True) as cursor:
        user = find_user_by_id(cursor, payload["user_id"])
        if not user or password_fingerprint(user.get("password_hash")) != payload.get("pwd"):
            return error("invalid_token", "This reset link was already used. Request a new one.", 400)
        cursor.execute(
            "UPDATE users SET password_hash = %s, updated_at = UTC_TIMESTAMP() WHERE id = %s",
            (generate_password_hash(password, method="pbkdf2:sha256"), user["id"]),
        )
    send_quietly("password_changed", user["email"], first_name=user["first_name"])
    return jsonify({"success": True, "message": "Password updated. You can sign in with it now."})


# --------------------------------------------------------------------------- social sign-in

@bp.route("/oauth/providers", methods=["GET"])
def oauth_providers():
    return jsonify({"success": True, "providers": enabled_providers()})


def _validate_redirect_uri(uri: str, provider: str) -> Optional[str]:
    parsed = urlparse(uri or "")
    origin = f"{parsed.scheme}://{parsed.netloc}"
    m = CALLBACK_PATH_RE.match(parsed.path or "")
    if not m or (m.group(1) or m.group(2)) != provider or parsed.query or parsed.fragment:
        return None
    if origin.rstrip("/") not in allowed_redirect_origins():
        return None
    return uri


@bp.route("/oauth/<provider>/start", methods=["POST"])
def oauth_start(provider):
    try:
        p = get_provider(provider)
    except OAuthError as e:
        return error("provider_unavailable", str(e), 404)
    redirect_uri = _validate_redirect_uri(body().get("redirect_uri") or f"{frontend_url()}/auth/{p.name}/callback", p.name)
    if not redirect_uri:
        return error("invalid_redirect", "This sign-in page isn't allowed to use social sign-in.", 400)
    state = generate_purpose_token(
        "oauth_state",
        {"provider": p.name, "redirect_uri": redirect_uri, "nonce": secrets.token_urlsafe(16),
         # Portals without self sign-up (the restaurant portal) pass allow_signup: false.
         "signup": body().get("allow_signup", True) is not False},
        OAUTH_STATE_TTL,
    )
    return jsonify({"success": True, "authorization_url": p.authorization_url(redirect_uri, state), "state": state})


def _link_identity(cursor, user_id, profile: Profile):
    cursor.execute(
        "INSERT IGNORE INTO user_identities (user_id, provider, provider_user_id, email) VALUES (%s, %s, %s, %s)",
        (user_id, profile.provider, profile.provider_user_id, profile.email),
    )


def _resolve_social_user(cursor, profile: Profile, allow_signup=True):
    """Find or create the PolyDial user for a provider profile. Returns (user, is_new)."""
    cursor.execute(
        "SELECT u.* FROM user_identities i JOIN users u ON u.id = i.user_id "
        "WHERE i.provider = %s AND i.provider_user_id = %s",
        (profile.provider, profile.provider_user_id),
    )
    user = cursor.fetchone()
    if user:
        return user, False

    # Accounts that signed in with Google before user_identities existed.
    cursor.execute("SELECT * FROM users WHERE social_id = %s AND auth_provider LIKE %s",
                   (profile.provider_user_id, f"%{profile.provider}%"))
    user = cursor.fetchone()
    if user:
        _link_identity(cursor, user["id"], profile)
        return user, False

    if not profile.email:
        raise OAuthError("Your account didn't share an email address, so we can't sign you in with it.")

    user = find_user_by_email(cursor, profile.email)
    if user:
        if not profile.email_verified:
            raise OAuthError("An account with this email already exists. Sign in with your password, "
                             "or use a sign-in option that confirms your email.")
        if not user.get("email_verified"):
            # Nobody proved they own this address before. The provider just did, so the unverified
            # password (which could have been set by anyone) is removed.
            cursor.execute(
                "UPDATE users SET password_hash = NULL, auth_provider = %s, social_id = %s, "
                "email_verified = TRUE, active = TRUE WHERE id = %s",
                (profile.provider, profile.provider_user_id, user["id"]),
            )
        _link_identity(cursor, user["id"], profile)
        if profile.picture and not user.get("profile_picture_url"):
            cursor.execute("UPDATE users SET profile_picture_url = %s WHERE id = %s", (profile.picture, user["id"]))
        return find_user_by_id(cursor, user["id"]), False

    if not allow_signup:
        raise OAuthError("There's no PolyDial account for this email yet. Create one on the business portal first.")
    user_id, _ = create_business_with_admin(
        cursor,
        business_name=f"{profile.first_name}'s business",
        first_name=profile.first_name, last_name=profile.last_name, email=profile.email,
        auth_provider=profile.provider, social_id=profile.provider_user_id,
        email_verified=profile.email_verified, active=True, picture=profile.picture,
    )
    _link_identity(cursor, user_id, profile)
    return find_user_by_id(cursor, user_id), True


@bp.route("/oauth/<provider>/callback", methods=["POST"])
def oauth_callback(provider):
    d = body()
    if d.get("error"):
        return error("oauth_cancelled", "Sign-in was cancelled.", 400)
    state, err = decode_purpose_token(d.get("state"), "oauth_state")
    if err or state.get("provider") != provider:
        return error("invalid_state", "This sign-in attempt expired. Please try again.", 400)
    if not d.get("code"):
        return error("oauth_cancelled", "Sign-in was cancelled.", 400)

    try:
        p = get_provider(provider)
        profile = p.fetch_profile(p.exchange_code(d["code"], state["redirect_uri"]))
        with get_db_cursor(commit=True) as cursor:
            user, is_new = _resolve_social_user(cursor, profile, allow_signup=state.get("signup", True))
            if not user.get("active"):
                raise OAuthError("This account is turned off. Ask your administrator to turn it back on.")
            response = session_response(cursor, user, status=201 if is_new else 200, is_new_user=is_new)
    except OAuthError as e:
        return error("oauth_failed", str(e), 400)
    except Exception:
        logger.exception("Social sign-in with %s failed", provider)
        return error("oauth_failed", "Something went wrong signing you in. Please try again.", 500)

    if is_new:
        biz = response[0].get_json()["business"]
        create_stripe_customer(user["business_id"], user["id"], None, user["email"],
                               f"{biz['name']} - {user['first_name']} {user['last_name']}")
        send_quietly("user_signed_up", user["email"], first_name=user["first_name"], business_name=biz["name"])
    return response


@bp.route("/health", methods=["GET"])
def health_check():
    return jsonify({"status": "healthy", "timestamp": datetime.utcnow().isoformat()})
