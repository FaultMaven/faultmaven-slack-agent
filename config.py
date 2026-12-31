"""Application settings for the FaultMaven Slack Agent.

Sourced from environment variables (or a local ``.env`` during development) and
validated on startup, so a missing token fails fast rather than on the first
inbound Slack event. The singleton is built lazily via :func:`get_settings` so
tests can patch the environment before the first access.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Bot scopes requested at install time. Kept in lockstep with manifest.json's
# oauth_config.bot scopes — the manifest is what Slack shows on the consent
# screen; this list is what Bolt's OAuthSettings sends in the authorize URL, and
# a mismatch yields an install that silently lacks a scope a listener needs.
# `tests/test_config.py` asserts that lockstep, because this comment on its own
# did not hold: `users:read` was added to the manifest and not here, which would
# have refused every workspace bind with `missing_scope`.
DEFAULT_BOT_SCOPES: tuple[str, ...] = (
    "assistant:write",
    "chat:write",
    "commands",
    "reactions:write",
    "app_mentions:read",
    "files:read",
    "im:history",
    "channels:history",
    "groups:history",
    # Reads `users.info` so the install can check the installer administers the
    # workspace before offering the FaultMaven bind (see `binding`).
    "users:read",
)

#: In the manifest but deliberately NOT requested at install. `incoming-webhook`
#: is carried by the published App Directory listing, and asking for it makes
#: Slack add a channel-picker step to the consent screen for a capability the
#: agent never uses. Named here so the lockstep test can state the exception
#: rather than be loosened.
MANIFEST_ONLY_BOT_SCOPES: frozenset[str] = frozenset({"incoming-webhook"})


class Settings(BaseSettings):
    """Validated runtime configuration."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        # A refused value is not printed by the error that refuses it: several
        # of these settings are secrets.
        hide_input_in_errors=True,
    )

    # --- Transport ---------------------------------------------------------
    # "http"   → HTTP/Events + multi-workspace OAuth (the hosted, production
    #            transport; installs into many workspaces, Marketplace-eligible).
    # "socket" → Socket Mode against a single dev app (local development only;
    #            no public URL, not multi-workspace).
    slack_transport: str = Field(
        default="socket", validation_alias="SLACK_TRANSPORT"
    )

    # --- Slack credentials -------------------------------------------------
    # Bot User OAuth token ("xoxb-..."): the single static bot token used by
    # Socket Mode. In HTTP/OAuth mode there is NO static bot token — per-team
    # tokens come from the InstallationStore — so this is optional there.
    slack_bot_token: str = Field(default="", validation_alias="SLACK_BOT_TOKEN")
    # Signing secret: verifies inbound HTTP requests (required in HTTP mode).
    slack_signing_secret: str = Field(
        default="", validation_alias="SLACK_SIGNING_SECRET"
    )
    # App-level token ("xapp-..."): required for Socket Mode.
    slack_app_token: str = Field(default="", validation_alias="SLACK_APP_TOKEN")

    # --- Slack OAuth (HTTP mode) -------------------------------------------
    # From "Basic Information → App Credentials". Drive the /slack/install →
    # /slack/oauth_redirect distribution flow that yields per-team bot tokens.
    slack_client_id: str = Field(default="", validation_alias="SLACK_CLIENT_ID")
    slack_client_secret: str = Field(
        default="", validation_alias="SLACK_CLIENT_SECRET"
    )
    # SQLAlchemy URL backing the per-team InstallationStore + OAuthStateStore.
    # REQUIRED in http mode (validated below) — there is deliberately no default:
    # a silent SQLite fallback on the container's ephemeral disk would drop every
    # workspace's bot token on the first restart. A Postgres URL in the cluster;
    # for local http testing, set it explicitly (e.g. sqlite:///data/oauth.db).
    slack_database_url: str = Field(
        default="", validation_alias="SLACK_DATABASE_URL"
    )
    # Optional explicit redirect URI. If empty, Bolt derives it from the inbound
    # request host + the redirect path — correct behind a well-configured proxy,
    # but pin it here when the public host differs from what the app sees.
    slack_oauth_redirect_uri: str = Field(
        default="", validation_alias="SLACK_OAUTH_REDIRECT_URI"
    )
    # Port the HTTP transport binds inside the container (k8s maps the Service
    # to it; the public HTTPS termination happens at the ingress).
    http_port: int = Field(default=3000, validation_alias="HTTP_PORT")

    # --- FaultMaven core API -----------------------------------------------
    faultmaven_api_url: str = Field(
        default="http://localhost:8090", validation_alias="FAULTMAVEN_API_URL"
    )
    # Pre-obtained bearer token. If empty, the agent bootstraps one via
    # /auth/dev-login using ``faultmaven_dev_login_username`` (local auth mode).
    faultmaven_api_token: str = Field(
        default="", validation_alias="FAULTMAVEN_API_TOKEN"
    )
    faultmaven_dev_login_username: str = Field(
        default="admin", validation_alias="FAULTMAVEN_DEV_LOGIN_USERNAME"
    )
    # Provisioned refresh-token credential (ADR-012 D10). Required against an
    # AUTH_MODE=oauth backend, where dev-login 404s. Mint one with the backend's
    # scripts/auth/provision_service_account.py. This is a one-time SEED: the
    # grant rotates, and the rotated token lives in ``credential_store_path``
    # from then on. Takes precedence over dev-login when set.
    faultmaven_refresh_token: str = Field(
        default="", validation_alias="FAULTMAVEN_REFRESH_TOKEN"
    )
    # OAuth client_id presented on the refresh grant. Identifies the agent in
    # the backend's auth logs.
    faultmaven_oauth_client_id: str = Field(
        default="faultmaven-slack-agent",
        validation_alias="FAULTMAVEN_OAUTH_CLIENT_ID",
    )
    # How long ONE attempt at a turn waits for its answer (incl. 202+poll). Runs
    # behind the Slack ack, so it can comfortably exceed Slack's 3s budget.
    #
    # Unset (the default): sized from the backend. The API publishes the nominal
    # bound on the turn route's answer (`limits.turnResponseBoundSeconds` on
    # GET /api/v1/meta/capabilities: its turn ceiling for the chat provider in
    # force, plus the commit reserve and the auto-title), and an attempt waits
    # that plus a 15 s network margin, so an attempt outlasts the API's own
    # deadline instead of abandoning a turn it is still running. Re-read as
    # operators switch providers. When the backend publishes nothing usable the
    # attempt falls back to 150 s (the API's default 120 s ceiling plus its
    # 18.5 s after-ceiling work) and the log says so.
    #
    # Set: pins every attempt to this many seconds, for a proxy that cuts idle
    # connections sooner than the API answers. A pin below the bound reintroduces
    # re-sends of a turn the API is still running.
    faultmaven_request_timeout: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        validation_alias="FAULTMAVEN_REQUEST_TIMEOUT",
    )
    # How long a Slack thread is willing to wait for one turn, every attempt
    # included. When an attempt times out, hits a gateway 502/504 or loses its
    # connection, the agent re-sends the same turn under the same
    # Idempotency-Key until the backend answers with it — the committed turn,
    # replayed — or this runs out; only then is the thread told it gave up. The
    # thread's one-turn gate is held for the whole wait, so replies meanwhile
    # get ⏭️ as usual.
    #
    # Unset (the default): 3 attempts' worth — the first attempt, a
    # re-send after a doubtful outcome, and one more for a re-send that waits
    # out a TURN_IN_PROGRESS claim or an LLM_TIMEOUT — so it scales with the backend's
    # published bound (never less than 3 x that bound + margin, even under a
    # shorter attempt pin); 660 s when nothing is published. Set: pins it.
    #
    # A policy bound, not a derivation of correctness: a turn that outlives it
    # still commits exactly once. It does not size the shutdown drain: at
    # shutdown the loop stops after the attempt it is in (see app.py).
    faultmaven_turn_recovery_seconds: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        validation_alias="FAULTMAVEN_TURN_RECOVERY_SECONDS",
    )

    @field_validator(
        "faultmaven_request_timeout", "faultmaven_turn_recovery_seconds", mode="before"
    )
    @classmethod
    def _blank_pin_is_unset(cls, v: object) -> object:
        """``FAULTMAVEN_REQUEST_TIMEOUT=`` (an empty line in a copied
        ``.env.example``) means unset, not a startup failure."""

        if isinstance(v, str) and not v.strip():
            return None
        return v

    # --- Local state -------------------------------------------------------
    # SQLite file backing the thread→case map (the source of truth for "which
    # FaultMaven case is this Slack thread").
    case_store_path: str = Field(
        default="data/cases.db", validation_alias="CASE_STORE_PATH"
    )
    # SQLite file holding the rotated FaultMaven refresh credential. MUST be on
    # durable storage: the rotation revokes the previous token, so losing this
    # file locks the agent out until an operator re-provisions.
    credential_store_path: str = Field(
        default="data/credentials.db", validation_alias="CREDENTIAL_STORE_PATH"
    )
    # Refuse a turn from a Slack workspace that has no FaultMaven credential
    # bound to it (ADR-017 D6), instead of answering it as the process-wide
    # default account.
    #
    # MUST be true against a multi-tenant (cloud) backend. There, the default
    # account acts for some *particular* enterprise — the isolation boundary —
    # so answering an unbound workspace does not degrade: it files that
    # customer's incident inside another tenant. Off by default so a deployment
    # that has not yet bound its workspaces keeps working; each fallback logs a
    # warning naming the workspace.
    faultmaven_require_workspace_binding: bool = Field(
        default=False,
        validation_alias="FAULTMAVEN_REQUIRE_WORKSPACE_BINDING",
    )
    # Where the installing admin authorizes the bind. This is the DASHBOARD's
    # origin, not the API's: the consent screen is a dashboard page that calls
    # the API behind it. Empty disables install-time binding entirely — the
    # workspace is then bound by an operator instead. It is also where a thread
    # links to the record of its archived case, for which it is enough alone.
    faultmaven_dashboard_url: str = Field(
        default="", validation_alias="FAULTMAVEN_DASHBOARD_URL"
    )
    # Our own OAuth callback, which must be BYTE-IDENTICAL to the value in the
    # backend's OAUTH_REDIRECT_URI_PATTERNS: the token exchange compares the two
    # strings directly, so a trailing slash that differs is an invalid_grant.
    faultmaven_oauth_redirect_uri: str = Field(
        default="", validation_alias="FAULTMAVEN_OAUTH_REDIRECT_URI"
    )
    # Signs the assertion the bind sends (faultmaven-cloud#83): the same value as
    # the Cloud API's SLACK_BIND_ASSERTION_KEY, at least 32 bytes.
    faultmaven_bind_assertion_key: SecretStr = Field(
        default=SecretStr(""), validation_alias="SLACK_BIND_ASSERTION_KEY"
    )

    @field_validator("faultmaven_bind_assertion_key")
    @classmethod
    def _bind_key_is_usable(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if raw and raw != raw.strip():
            raise ValueError("SLACK_BIND_ASSERTION_KEY must not begin or end with whitespace")
        try:
            encoded = raw.encode("utf-8")
        except UnicodeEncodeError:
            # Its message names the character and its position.
            raise ValueError("SLACK_BIND_ASSERTION_KEY must be valid UTF-8") from None
        if raw and len(encoded) < 32:
            raise ValueError("SLACK_BIND_ASSERTION_KEY must be at least 32 bytes")
        return value

    @property
    def install_binding_enabled(self) -> bool:
        """Whether an install can offer to bind the workspace itself.

        All three are required, and none has a safe default: without the
        dashboard origin there is nowhere to send the admin, without our exact
        redirect the exchange cannot succeed, and without the assertion key the
        bind is refused. A deployment missing any falls back to
        operator-provisioned binding rather than starting a flow it cannot
        finish.
        """

        return bool(
            self.faultmaven_dashboard_url
            and self.faultmaven_oauth_redirect_uri
            and self.faultmaven_bind_assertion_key.get_secret_value()
        )

    @property
    def requester_key(self) -> str:
        """The HMAC key of the turn's opaque requester id (``listeners._turn.requester_for``).

        A secret this transport already holds and never sends: the signing
        secret under ``http``, the app token under ``socket``. ``""`` when it is
        unset, and then no turn names its requester.
        """

        if self.slack_transport == "http":
            return self.slack_signing_secret
        return self.slack_app_token

    log_level: str = Field(default="INFO", validation_alias="LOG_LEVEL")

    # A PEM file of CA certificates added to the OS CA bundle, the one root set
    # every TLS client verifies against (tls_root_set.py). Read once per start;
    # a relative path resolves against the repo, like the store paths.
    tls_extra_ca_file: str | None = Field(
        default=None, validation_alias="TLS_EXTRA_CA_FILE"
    )

    @field_validator("slack_transport")
    @classmethod
    def _normalize_transport(cls, value: str) -> str:
        mode = value.strip().lower()
        if mode not in ("http", "socket"):
            raise ValueError(
                f"SLACK_TRANSPORT must be 'http' or 'socket', got {value!r}"
            )
        return mode

    @field_validator("slack_bot_token")
    @classmethod
    def _validate_bot_token(cls, value: str) -> str:
        # Optional overall (HTTP/OAuth mode has no static bot token — per-team
        # tokens come from the InstallationStore). Validate the shape only when
        # one is actually provided; the transport check below enforces presence
        # for Socket Mode.
        if value and not value.startswith(("xoxb-", "xoxp-")):
            raise ValueError(
                "SLACK_BOT_TOKEN must start with 'xoxb-' or 'xoxp-'"
            )
        return value

    @model_validator(mode="after")
    def _validate_transport_requirements(self) -> "Settings":
        """Fail fast at startup when a transport is missing its credentials.

        Each transport needs a disjoint credential set; deferring the check to
        the first inbound Slack event would surface it as an opaque runtime
        error instead of a clear boot failure.
        """

        if self.slack_transport == "socket":
            missing = [
                name
                for name, val in (
                    ("SLACK_BOT_TOKEN", self.slack_bot_token),
                    ("SLACK_APP_TOKEN", self.slack_app_token),
                )
                if not val
            ]
            if missing:
                raise ValueError(
                    "Socket Mode requires "
                    + " and ".join(missing)
                    + " (set SLACK_TRANSPORT=http for the hosted OAuth transport)"
                )
        else:  # http
            missing = [
                name
                for name, val in (
                    ("SLACK_CLIENT_ID", self.slack_client_id),
                    ("SLACK_CLIENT_SECRET", self.slack_client_secret),
                    ("SLACK_SIGNING_SECRET", self.slack_signing_secret),
                    # Required so per-team bot tokens land in durable storage,
                    # never an ephemeral pod-local SQLite file.
                    ("SLACK_DATABASE_URL", self.slack_database_url),
                )
                if not val
            ]
            if missing:
                raise ValueError(
                    "HTTP/OAuth transport requires "
                    + ", ".join(missing)
                    + " (from the app's Basic Information → App Credentials)"
                )

        if (
            self.faultmaven_require_workspace_binding
            and self.slack_transport != "http"
        ):
            # Bindings live in the OAuth store, which only the HTTP transport
            # has. Under Socket Mode nothing could ever be bound, so this would
            # refuse every turn — a silent, total outage. Say so at boot.
            raise ValueError(
                "FAULTMAVEN_REQUIRE_WORKSPACE_BINDING needs SLACK_TRANSPORT=http: "
                "per-workspace credentials live in the OAuth store, which Socket "
                "Mode does not have, so every turn would be refused"
            )
        return self

    @field_validator("faultmaven_api_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @field_validator("log_level")
    @classmethod
    def _normalize_log_level(cls, value: str) -> str:
        # logging.basicConfig only accepts the uppercase names; a lowercase
        # LOG_LEVEL=debug would otherwise crash at startup with an opaque
        # "Unknown level" ValueError that never names the setting.
        level = value.strip().upper()
        if level not in logging.getLevelNamesMapping():
            raise ValueError(
                f"LOG_LEVEL must be one of "
                f"{sorted(logging.getLevelNamesMapping())}, got {value!r}"
            )
        return level

    @field_validator("case_store_path", "credential_store_path")
    @classmethod
    def _anchor_store_path(cls, value: str) -> str:
        # These stores are sources of truth (which case a thread belongs to;
        # the live refresh credential). Anchor a relative path to the repo
        # (this file's parent), not the cwd — starting the agent from a
        # different directory would otherwise silently fork an empty store,
        # orphaning every active thread and losing the rotated credential.
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = Path(__file__).resolve().parent / path
        return str(path)


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings singleton."""

    return Settings()  # type: ignore[call-arg]
