"""
Social sign-in providers (OAuth 2.0 authorization-code flow + OpenID Connect userinfo).

Each provider is switched on by setting its client id and secret in the environment:
  GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET
  LINKEDIN_CLIENT_ID / LINKEDIN_CLIENT_SECRET
  MICROSOFT_CLIENT_ID / MICROSOFT_CLIENT_SECRET   (optional, MICROSOFT_TENANT defaults to "common")

The client secret never leaves the server: the browser only sees the authorization URL
and hands the returned `code` back to POST /api/auth/oauth/<provider>/callback.
"""
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional
from urllib.parse import urlencode

import requests


class OAuthError(Exception):
    """A sign-in failure whose message is safe to show to the user."""


@dataclass
class Profile:
    provider: str
    provider_user_id: str
    email: Optional[str]
    email_verified: bool
    first_name: str
    last_name: str
    picture: Optional[str] = None


@dataclass
class Provider:
    name: str
    label: str
    env_prefix: str
    authorize_url: str
    token_url: str
    userinfo_url: str
    scopes: List[str]
    extra_auth_params: Dict[str, str] = field(default_factory=dict)
    # Whether the provider's email claim can be trusted to link to an existing account.
    trusts_email_verified_claim: bool = True

    @property
    def client_id(self) -> str:
        return os.getenv(f"{self.env_prefix}_CLIENT_ID", "").strip()

    @property
    def client_secret(self) -> str:
        return os.getenv(f"{self.env_prefix}_CLIENT_SECRET", "").strip()

    @property
    def enabled(self) -> bool:
        return bool(self.client_id and self.client_secret)

    def authorization_url(self, redirect_uri: str, state: str) -> str:
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "scope": " ".join(self.scopes),
            "state": state,
            **self.extra_auth_params,
        }
        return f"{self.authorize_url}?{urlencode(params)}"

    def exchange_code(self, code: str, redirect_uri: str, timeout: float = 10.0) -> str:
        """Swap the authorization code for an access token."""
        resp = requests.post(
            self.token_url,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
            headers={"Accept": "application/json"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            raise OAuthError(f"{self.label} rejected the sign-in. Please try again.")
        token = resp.json().get("access_token")
        if not token:
            raise OAuthError(f"{self.label} did not return an access token.")
        return token

    def fetch_profile(self, access_token: str, timeout: float = 10.0) -> Profile:
        resp = requests.get(self.userinfo_url, headers={"Authorization": f"Bearer {access_token}"}, timeout=timeout)
        if resp.status_code != 200:
            raise OAuthError(f"Couldn't read your {self.label} profile.")
        return self.normalize(resp.json())

    def normalize(self, info: dict) -> Profile:
        sub = info.get("sub")
        if not sub:
            raise OAuthError(f"{self.label} did not return an account id.")
        email = (info.get("email") or info.get("preferred_username") or "").strip().lower() or None
        verified = info.get("email_verified")
        verified = (verified is True or str(verified).lower() == "true") and self.trusts_email_verified_claim
        first = info.get("given_name") or ""
        last = info.get("family_name") or ""
        if not first and info.get("name"):
            first, _, last = info["name"].partition(" ")
        return Profile(
            provider=self.name,
            provider_user_id=str(sub),
            email=email,
            email_verified=bool(email) and verified,
            first_name=(first or (email.split("@")[0] if email else "New")).strip()[:100],
            last_name=(last or "User").strip()[:100],
            picture=info.get("picture"),
        )


def _microsoft_tenant() -> str:
    return os.getenv("MICROSOFT_TENANT", "common").strip() or "common"


PROVIDERS: Dict[str, Provider] = {
    "google": Provider(
        name="google",
        label="Google",
        env_prefix="GOOGLE",
        authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
        token_url="https://oauth2.googleapis.com/token",
        userinfo_url="https://openidconnect.googleapis.com/v1/userinfo",
        scopes=["openid", "email", "profile"],
        extra_auth_params={"prompt": "select_account"},
    ),
    "linkedin": Provider(
        name="linkedin",
        label="LinkedIn",
        env_prefix="LINKEDIN",
        authorize_url="https://www.linkedin.com/oauth/v2/authorization",
        token_url="https://www.linkedin.com/oauth/v2/accessToken",
        userinfo_url="https://api.linkedin.com/v2/userinfo",
        scopes=["openid", "profile", "email"],
    ),
    "microsoft": Provider(
        name="microsoft",
        label="Microsoft",
        env_prefix="MICROSOFT",
        authorize_url=f"https://login.microsoftonline.com/{_microsoft_tenant()}/oauth2/v2.0/authorize",
        token_url=f"https://login.microsoftonline.com/{_microsoft_tenant()}/oauth2/v2.0/token",
        userinfo_url="https://graph.microsoft.com/oidc/userinfo",
        scopes=["openid", "email", "profile"],
        extra_auth_params={"prompt": "select_account"},
        # Microsoft doesn't send email_verified; never auto-link on its email alone.
        trusts_email_verified_claim=False,
    ),
}


def get_provider(name: str) -> Provider:
    provider = PROVIDERS.get((name or "").lower())
    if not provider or not provider.enabled:
        raise OAuthError("That sign-in option isn't available.")
    return provider


def enabled_providers() -> List[Dict[str, str]]:
    return [{"id": p.name, "label": p.label} for p in PROVIDERS.values() if p.enabled]
