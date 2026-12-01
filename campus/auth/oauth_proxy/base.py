"""campus.auth.oauth_proxy.base

Base class for oauth proxies.

An oauth proxy carries out OAuth2 authorization flows with third-party
authentication providers to obtain access tokens for user authentication.
"""

import contextlib
from abc import ABC, abstractmethod
from typing import Any, Iterator, Literal, Self

import flask
import werkzeug

import campus.config
import campus.model
from campus.common import schema
from campus.common.errors import auth_errors
from campus.common.errors.base import ErrorConstant

from .. import resources

HttpScheme = Literal["basic", "bearer"]
OAuth2Flow = Literal[
    "authorizationCode",
    "clientCredentials",
    "implicit",
    "password"
]
Security = Literal[
    "http",
    "apiKey",
    "oauth2",
    "openIdConnect"
]


class AuthProxy(ABC):
    """Base authorization proxy class for OAuth2 integrations.

    This class encapsulates the metadata and core OAuth2 operations
    for a third-party authentication proxy.
    The proxy generates the authorization URL, manages tokens, and
    provides a context manager for authorizing API calls on behalf
    of a user.
    """
    provider: str
    title: str
    description: str
    version: str
    openapi_version: str
    _token: campus.model.OAuthToken | None = None
    _CLIENT_ID: str
    _CLIENT_SECRET: str

    def __init__(self) -> None:
        self._CLIENT_ID = resources.vault[self.provider]["CLIENT_ID"]
        self._CLIENT_SECRET = resources.vault[self.provider]["CLIENT_SECRET"]

    @property
    @abstractmethod
    def authorization_url(self) -> schema.Url: ...

    @property
    @abstractmethod
    def token_url(self) -> schema.Url: ...

    @property
    @abstractmethod
    def user_info_url(self) -> schema.Url | None: ...

    @property
    @abstractmethod
    def headers(self) -> dict[str, str]: ...

    @property
    @abstractmethod
    def scopes(self) -> list[str]: ...

    @property
    def _session_key(self) -> str:
        return f"oauth2_{self.provider}_session_id"

    def finalize_authsession(
            self,
            authsession: campus.model.AuthSession
    ) -> schema.Url | None:
        """Finalize the OAuth2 authorization flow and
        return a redirect_uri to the target.
        """
        resources.session[self.provider][authsession.id].delete()
        flask.session.pop(self._session_key, None)
        return authsession.target

    def get_authsession(self) -> campus.model.AuthSession:
        """Retrieve and validate an AuthSession by state."""
        session_id = flask.session.get(self._session_key)
        if session_id is None:
            raise auth_errors.InvalidRequestError("No OAuth session found.")
        authsession = resources.session[self.provider][session_id].get()
        return authsession

    def init_authsession(
            self,
            *,
            expiry_seconds: int = (
                campus.config.DEFAULT_OAUTH_EXPIRY_MINUTES * 60
            ),
            redirect_uri: schema.Url,
            scopes: list[str],
            target: schema.Url,
    ) -> campus.model.AuthSession:
        """Initialize and return a new AuthSession for the OAuth2 flow."""
        authsession = resources.session[self.provider].new(
            expiry_seconds=expiry_seconds,
            client_id=self._CLIENT_ID,  # type: ignore[arg-type]
            redirect_uri=redirect_uri,
            scopes=scopes,
            target=target
        )
        # Session id used as state parameter for CSRF protection
        flask.session[self._session_key] = str(authsession.id)
        return authsession

    @staticmethod
    def validate_authsession(
            authsession: campus.model.AuthSession,
            state: str,
    ) -> None:
        """Validate the AuthSession against the provided state."""
        if authsession.is_expired():
            raise auth_errors.InvalidRequestError("OAuth session has expired.")
        if authsession.id != state:
            raise auth_errors.InvalidRequestError(
                "Invalid OAuth state parameter."
            )

    def with_token(self, token: campus.model.OAuthToken) -> Self:
        """A chainable method for passing a token to the instance."""
        self._token = token
        return self

    def release_token(self) -> campus.model.OAuthToken:
        """Release the token held by the provider, if any."""
        token = self._token
        if token is None:
            raise RuntimeError("No token loaded.")
        self._token = None
        return token

    @abstractmethod
    def redirect_for_authorization(
            self,
            target: schema.Url,
            **kwargs
    ) -> werkzeug.Response:
        """Return a 302 Redirect response to the provider's
        authorization URL.

        Providers may accept additional parameters via kwargs.
        """

    @contextlib.contextmanager
    def authorize_for_user(
            self: Self,
            user_id: schema.UserID
    ) -> Iterator[Self]:
        """Context manager to authorize a user API use."""
        credentials = (
            resources.credentials[self.provider][user_id].get(self._CLIENT_ID)
        )
        token = credentials.token
        try:
            yield self.with_token(token)
        finally:
            self.release_token()


def refresh_stored_token(
        proxy: Any,
        token: campus.model.OAuthToken,
        *,
        user_id: schema.UserID,
        integration: str | None = None,
) -> campus.model.OAuthToken:
    """Silently refresh a stored upstream access token (invariant B2).

    ``proxy`` is untyped on purpose, like the broker's _get_proxy and
    the integration-action loader's get_integration_proxy: the
    importlib seam carries no stubs, and ``_oauth2`` is the concrete
    proxies' OAuth2 scheme — the broker-established refresh surface.

    The one refresh surface shared by the broker routes and the
    integration-action credential loader: refreshes from the stored
    refresh token via the proxy's OAuth2 session so callers only ever
    see a live access token, translating a provider-side revocation
    into the UPSTREAM_GRANT_REVOKED contract — 403 with
    provider/integration/user_id details, the code downstream apps
    (campus-classroom) key their reconnect UX on. Before this
    translation an upstream revocation surfaced as an unhandled oauthlib
    exception (a 500 whose envelope stripped every remediation detail —
    observed live 2026-12-01 with a Google-revoked classroom grant).

    The refresh token itself never leaves the process (invariant B2).
    """
    from campus.common.errors import api_errors, token_errors

    provider = proxy.provider
    try:
        return proxy._oauth2.refresh_token(
            token,
            client_id=proxy._CLIENT_ID,
            client_secret=proxy._CLIENT_SECRET,
        )
    except token_errors.InvalidGrantError:
        # The webauth scheme translates the provider's token-endpoint
        # {"error": "invalid_grant"} into the campus TokenError taxonomy
        # — a revoked/expired REFRESH token (Google's "Token has been
        # expired or revoked"). Other token errors (invalid_client =
        # vault secret mismatch, ...) are genuine configuration bugs and
        # keep their generic handling.
        details: dict[str, object] = {
            "provider": provider,
            "user_id": str(user_id),
        }
        if integration:
            details["integration"] = integration
        raise api_errors.ForbiddenError(
            f"The user's {provider} grant was revoked or has expired at "
            "the provider; reconnect via the integration connect flow "
            "to restore it",
            error_code=ErrorConstant.UPSTREAM_GRANT_REVOKED,
            **details,
        ) from None
