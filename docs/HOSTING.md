# Hosting the FaultMaven Slack Agent (HTTP/OAuth transport)

This is the **production** transport: a publicly-hosted HTTP server
with multi-workspace OAuth, so the app installs into many workspaces and is
Slack Marketplace-eligible. (Socket Mode — `SLACK_TRANSPORT=socket` — remains the
local-dev path against a **separate** dev app; it can never satisfy the *Agents
for Organizations* track, which needs a live public server + Marketplace
distribution.)

> **This documents FaultMaven's own hosted Slack app** — how
> `slack.faultmaven.ai` is deployed and operated against `api.faultmaven.ai`
> via `faultmaven-enterprise-infra`, and how its Slack Marketplace listing is
> maintained. If you just want FaultMaven's hosted app in your workspace, don't
> follow this — see [README.md § Getting it](README.md#getting-it) and ask in
> the community workspace instead. Standing up your own deployment of this
> agent? Adapt the hosts, URLs, and infra references below to your own — your
> install flow is served at `https://<your host>/slack/install`.

Public host: **`https://slack.faultmaven.ai`** → serves `/slack/events`,
`/slack/install`, `/slack/oauth_redirect`, `/health`.
Backend: the cluster FM API at **`https://api.faultmaven.ai`**.

> **Where the deploy lives.** This repo owns the **app + `Dockerfile`** (the image
> build). The **Kubernetes manifests, DNS/TLS, Postgres provisioning, Secret
> wiring, and ingress** live in **`faultmaven-enterprise-infra`**, alongside how
> `api.faultmaven.ai` and the dashboard are deployed — one GitOps source of truth
> for cluster facts. This doc is the **app-side contract** the infra repo consumes.

## Architecture

```
Slack  ──HTTPS──▶  ingress (slack.faultmaven.ai, TLS)      [infra repo]
                        │
                        ▼
            faultmaven-slack-agent (FastAPI / uvicorn)      [this repo + Dockerfile]
              /slack/events        → Bolt handler (verifies signing secret)
              /slack/install       → OAuth consent
              /slack/oauth_redirect→ code exchange → InstallationStore
              /health              → liveness (dependency-free)
                        │                         │
              per-team bot token          FM turn pipeline
              (Postgres InstallationStore)  (https://api.faultmaven.ai)
```

One `SLACK_DATABASE_URL` (Postgres) backs both the `InstallationStore` (per-team
bot tokens) and the `OAuthStateStore` (CSRF state). Tables self-create on first
boot.

## Environment contract (what the app reads)

Non-secret values belong in a ConfigMap; secrets in a Secret — both authored in
the infra repo.

| Var | Kind | Notes |
|---|---|---|
| `SLACK_TRANSPORT=http` | config | selects the HTTP/OAuth runtime |
| `SLACK_CLIENT_ID` / `SLACK_CLIENT_SECRET` | secret | Basic Information → App Credentials |
| `SLACK_SIGNING_SECRET` | secret | verifies inbound requests |
| `SLACK_DATABASE_URL` | secret | **required in http mode** — `postgresql://…` (a dedicated Slack DB). Boot fails fast if unset, so installs can never land in ephemeral storage. Naming no `sslmode`, it connects with `verify-full`, and naming no `gssencmode`, with GSSAPI encryption off unless `PGGSSENCMODE` is set ([TLS roots](#tls-roots-and-postgres)) |
| `SLACK_OAUTH_REDIRECT_URI` | config | pinned to `https://slack.faultmaven.ai/slack/oauth_redirect` |
| `FAULTMAVEN_API_URL=https://api.faultmaven.ai` | config | cluster backend |
| `FAULTMAVEN_API_TOKEN` | secret | static FM bearer; cannot be renewed. Superseded by the refresh credential below wherever the backend runs `AUTH_MODE=oauth` |
| `FAULTMAVEN_REFRESH_TOKEN` | secret | **required against an `oauth`-mode backend** — provisioned refresh credential (ADR-012 D10). A one-time seed: the grant rotates and the live token then lives in `CREDENTIAL_STORE_PATH`. See [Service account credentials](#service-account-credentials-oauth-mode-backends) |
| `FAULTMAVEN_OAUTH_CLIENT_ID` | config | client id presented on the refresh grant (default `faultmaven-slack-agent`) |
| `SLACK_BIND_ASSERTION_KEY` | secret | signs the install-time bind's assertion; the same value as the FaultMaven API's `SLACK_BIND_ASSERTION_KEY`, at least 32 bytes, newly generated (e.g. `openssl rand -base64 48`). Without it, install-time binding is not offered |
| `FAULTMAVEN_REQUEST_TIMEOUT` | config | seconds ONE attempt at a turn waits. **Unset (the default): derived** from the API's published `limits.turnResponseBoundSeconds` (`GET /api/v1/meta/capabilities`) plus 15 s, re-read every 5 minutes; `150` when the API publishes none (logged). Set, it pins every attempt; a pin below the bound re-sends a turn the API is still running |
| `FAULTMAVEN_TURN_RECOVERY_SECONDS` | config | seconds a thread waits for one turn in all. **Unset: 3 x the attempt timeout** (the first attempt, a re-send after a doubtful outcome, one more for a `TURN_IN_PROGRESS` wait or an `LLM_TIMEOUT`), and never less than 3 x the API's published bound + 15 s even under a shorter `FAULTMAVEN_REQUEST_TIMEOUT` pin; `660` when nothing is published. A policy bound: past an unanswered attempt the agent re-sends the turn under its `Idempotency-Key` until the API answers with it. Shutdown cuts it short, so it does not size the drain (below) |
| `CASE_STORE_PATH` | config | thread→case SQLite path — **must be on a persistent volume** (see below) |
| `CREDENTIAL_STORE_PATH` | config | rotated refresh credential SQLite path — **must be on a persistent volume** |
| `TLS_EXTRA_CA_FILE` | config | a PEM file of CA certificates added to the OS CA bundle: the one root set every TLS client verifies against (Slack, the FaultMaven API, Postgres). Read once per start. See [TLS roots](#tls-roots-and-postgres) |

Missing http-mode credentials fail fast at boot with a named error
(`config.Settings._validate_transport_requirements`), never as an opaque runtime
error on the first Slack event.

## TLS roots and Postgres

Every TLS client the agent builds verifies against one root set: the OS CA
bundle, plus the certificates in `TLS_EXTRA_CA_FILE` (`tls_root_set.py`). At
start the agent names the set in `SSL_CERT_FILE`, `PGSSLROOTCERT` and the other
variables its clients read, so do not set those in its environment: any other
value refuses the start. So do a `SLACK_DATABASE_URL` whose connection options
name `sslrootcert`, `sslcrl`, `sslcrldir` or a libpq `service` (a `dsn=` alias
included); an inherited `PGSERVICE`, even empty, since a service file's
options, `sslrootcert` among them, apply before the root set's; and an
inherited `PGSSLCRL` or `PGSSLCRLDIR` that names anything but `/dev/null`. libpq loads a CRL source into its trust
store, CA certificates in it included, so the agent names `/dev/null` (an
empty CRL source) in `PGSSLCRL` and libpq never reads its default
`~/.postgresql/root.crl`. Postgres CRL revocation checking is therefore not
available.

A `SLACK_DATABASE_URL` that names no `sslmode` connects with `verify-full`:
the server's certificate must chain to the set and name the URL's host (ruled
2026-11-13, FaultMaven #2733). The agent sets it as `PGSSLMODE` unless its
environment names one, so only a URL `sslmode`, or an inherited `PGSSLMODE`,
is kept (a service is refused). So, **before this image is promoted**, the deployment's
database URL must either:

- reach a Postgres serving TLS with a certificate that names the URL's host
  and chains to the set: a private CA goes in `TLS_EXTRA_CA_FILE`, and a
  public CA's certificate still has to name that host;
- or name an `sslmode` explicitly: `?sslmode=disable` for a Postgres without
  TLS.

With neither, the agent refuses the connection. An explicit `prefer` or
`allow` is kept too, and against a server whose certificate is outside the set
it falls back to plaintext: use `verify-full`, or `disable` for a server with
no TLS.

The agent also sets `PGGSSENCMODE=disable` unless its environment names one
(ruled 2026-11-15, FaultMaven #2788). Under libpq's default `prefer`, a process
with Kerberos credentials negotiates GSSAPI encryption in place of TLS, and
then no `sslmode` applies. A URL `gssencmode=`, or an inherited
`PGGSSENCMODE`, other than `disable` is kept and can replace TLS with GSSAPI
encryption when Kerberos credentials are present. A Kerberos deployment that
wants GSS encryption sets `PGGSSENCMODE=prefer` in the agent's process
environment (the agent reads no `PG*` variable from `.env`), or names
`gssencmode` in the URL, explicitly. Without
it, a connection with `sslmode=disable` that GSSAPI used to encrypt now runs
in plaintext.

The agent writes a set file under `TMPDIR` (default `/tmp`) when
`TLS_EXTRA_CA_FILE` is set, or when the OS bundle has no loadable file and is
built from OpenSSL's certificate directory; `TMPDIR` must then be writable. It
writes no other file.

## Shutdown drain (a deploy requirement for the infra repo)

On SIGTERM the agent stops starting new recovery attempts, then waits for
in-flight turns before closing its stores: up to
the longest attempt timeout in use + 10 seconds (the attempt timeout is the
API's published turn bound + 15 s: 153.5 + 10 at the API's default 120 s
ceiling, about 273 + 10 at a 240 s per-provider ceiling). A turn being
recovered finishes the attempt it is in and then stops (a wait between
attempts ends at once) and tells its thread it stopped waiting, so one attempt
is the most the drain needs.

The bound is approximate: token acquisition or renewal before an attempt counts
against it but is never cut short, and `httpx` applies its timeout per phase
(connect, write, each read), not to the request as a whole. Give the pod's
`terminationGracePeriodSeconds` some slack above it, or a SIGKILL can land
mid-drain and strand a thread at "Working…". The credential keepalive starts no
renewal once SIGTERM arrives, but a turn's own renewal before its attempt still can.

## Turn timeouts follow the API's published bound

Since contract 12.4.0 the API publishes its turn ceiling and the nominal bound
on the turn route's answer (`limits.turnCeilingSeconds`,
`limits.turnResponseBoundSeconds` on `GET /api/v1/meta/capabilities`: ceiling +
commit reserve + auto-title). The agent sizes each attempt as that bound + 15 s
(the bound omits the pre-deadline lookups and the commit's actual duration, and
there is the network), so an attempt outlasts the API's own deadline rather
than abandoning a turn the API is still running. The value is per chat
provider and moves when an operator switches it, so it is re-read every five
minutes. If the capabilities request fails, answers non-JSON, or lacks a usable
number, the agent falls back to 150 s per attempt and 660 s per turn and logs a
warning (re-probed after 30 s).

Retry semantics by `x-error-code` on a 504 (both commit nothing): `REQUEST_TIMEOUT`
(the turn used its whole ceiling on this input; no `Retry-After`) is NOT re-sent:
the user is told nothing was saved and that the request may time out again, and
the buttons re-arm; `LLM_TIMEOUT` (a transient provider timeout,
`Retry-After: 30`) is re-sent after that wait, at most twice, and only if a
whole attempt still fits in the recovery bound. When those run out the user is
told nothing was saved and may try again. An unlabelled gateway
502/504 may front a turn that did commit, and is recovered under the
`Idempotency-Key` instead. Give `terminationGracePeriodSeconds` room for the
derived attempt (see the drain above), not for the old 150 s.

## State that must persist (a deploy requirement for the infra repo)

- **OAuth installs + state** → Postgres (`SLACK_DATABASE_URL`). Replica-safe.
- **thread→case map** → SQLite at `CASE_STORE_PATH`. This is **local disk**, so the
  Deployment **must** mount a PersistentVolume for it (or the infra repo may
  externalize it onto the same Postgres). Without persistence, a restart wipes the
  map and every in-progress investigation is orphaned into a fresh empty case.
- **rotated FaultMaven credential** → SQLite at `CREDENTIAL_STORE_PATH`, on the
  same PersistentVolume. Each renewal revokes the token it presented, so a
  restart that cannot read this file cannot authenticate at all — recovery
  needs an operator (below).

## Service account credentials (oauth-mode backends)

Against a backend running `AUTH_MODE=oauth` (cloud), the agent authenticates as
a FaultMaven **service account** — `users.account_kind='service'` with
`users.service_channel='slack'` (ADR-017 D6 retired `slack` as an account *kind*;
it is the channel a service account serves). For a bound workspace the username
is **derived** from the Slack workspace, never chosen — `slack-<team id>` — and
`users.username` carries a global unique index, so "one service account per
workspace" is a database guarantee rather than a convention. The email is
auto-generated (`<username>@faultmaven.example`), non-routable, and never used to
sign in.

**The principal has no interactive sign-in at all.** Not "dev-login is not served
in oauth mode" — that is a property of the *mode*. This account has no password,
no SSO identity and no login of any kind, in any mode: there is nothing a login
form could accept. Its only credential is a single-use **refresh token** it
presents to mint its own access tokens (ADR-012 D10). That credential and the
account's `is_active` flag are the whole of its access.

**One workspace, one service account, one team.** A bound Slack workspace
resolves to exactly one service account, anchored to exactly one enterprise
(`users.enterprise_id`, the isolation boundary), which is a member of exactly one
FaultMaven **team** inside that enterprise — and that membership is what makes a
Slack case auto-share to the people who should see it. No organization appears
anywhere in this chain: an organization answers "who pays", never "who may see".

**Bootstrap.** On the backend, mint a credential and put it in the agent's
Secret as `FAULTMAVEN_REFRESH_TOKEN`:

```bash
kubectl exec -it deploy/faultmaven-api -- \
    fm-provision-service-account -u slack-agent -o <enterprise-id> --token-only
```

`slack-agent` is the **process-wide default account** — the one principal that
every *unbound* workspace falls back to. The per-workspace form is
`slack-<team id>`, minted by the install-time bind (design.md §10.1a) rather than
by this command, and it is what a multi-tenant deployment runs on. Provisioned
this way, the default account is a service account with a rotating credential,
not a static token, anchored to a single **enterprise** — so against a
multi-tenant backend an unbound workspace answered on it has its cases filed in
that enterprise.
`FAULTMAVEN_REQUIRE_WORKSPACE_BINDING=true` withdraws the default account
entirely, refusing an unbound workspace instead; set it on any multi-tenant
backend.

`fm-provision-service-account` is a console entrypoint shipped with the
installed package. Invoking the source file by path (`python
scripts/auth/provision_service_account.py`) does **not** work in the pod: the
wheel excludes `scripts/` and the image never copies it.

`--enterprise-id` / `-o` names the FaultMaven **enterprise** the credential acts
within — the isolation boundary (ADR-017 D6). It is **required** when the backend
runs `TENANT_PROVIDER=multi` (Cloud) and **must be omitted** on a single-tenant
backend; either mistake is refused at mint with a message naming the fix. The
account is anchored to that enterprise and every rotation re-mints the
`enterprise_id` claim from it, so a credential minted against the wrong
enterprise is valid and wrong — which is why the per-workspace binding records
the enterprise it was provisioned for and the agent refuses any token that
disagrees. `fm-provision-sso-org` reports the enterprise id when it provisions a
tenant.

**Renewal is automatic and rotating.** Every renewal returns a new refresh token
and revokes the presented one. The agent persists the new token before using it,
serializes renewals so two never race, and — because the window is wall-clock —
also renews on an idle timer so a quiet workspace can't age its credential out.

**Lockout and recovery.** If the credential is rejected (expired past the
server's window, or revoked because a rotation was lost), the agent logs a
credential error naming the fix and stops trying. Recovery: re-run the
provisioning command above and update the Secret. Re-provisioning does not
revoke a credential still in use, so it is safe to run against a healthy agent.

**The kill switch.** Deactivating the service account (`is_active=False`) is how
an operator cuts a workspace off: the account's refresh credential is refused,
and a revocation watermark is written so tokens already minted from it stop being
accepted. Because the account has no other way in — no password, no SSO — that
single flag is the complete revocation. There is no session to also drop and no
credential to also reset.

**Blast radius.** A failure here degrades Slack only; the dashboard and Copilot
authenticate through WorkOS/PKCE.

## Runbooks in Slack investigations

A case started in Slack belongs to the workspace's service account, so it searches
the runbooks that account can read. It leaves out the ones that ship with
FaultMaven: those were checked against vendor documentation, but their commands were
not run, so leaving them out is the safer default. Nobody can change that from Slack. Until someone shares a runbook with the workspace's team, there is
usually nothing to search. To give Slack investigations runbooks, on the FaultMaven
side:

- share your own runbooks with the workspace's team; or
- include the shipped ones: set `INVESTIGATION_BUILTIN_RUNBOOKS_DEFAULT=true` on the
  API. It reaches the cases created afterwards, for every account that saved no
  choice of its own.

This is how API contract 19.15.1 and newer behave. From 19.14.0 up to that, the
shipped runbooks are included unless the variable is `false`.

## Single-replica (for now)

The Postgres OAuth store is replica-safe, but the **thread→case map** and the
**in-process drop-if-busy gate + event dedup** are per-process. The infra
Deployment must pin **one replica** (`strategy: Recreate`) until the case store is
externalized. Horizontal scale is a follow-up.

## Deploy sequence (executed from the infra repo)

1. **DNS + TLS** for `slack.faultmaven.ai`; verify `/health` → `{"status":"ok"}`
   before touching Slack.
2. **Postgres** — dedicated database + user; URL into the Secret.
3. **Image** — `ghcr.io/faultmaven/faultmaven-slack-agent`, **pinned tag** (never
   `:latest`). Built from this repo's `Dockerfile`.
4. **Apply** the manifests (ConfigMap, Secret, Deployment+PVC, Service, Ingress).
5. **Point Slack at the host** — apply `manifest.json` (already carries the
   `slack.faultmaven.ai` URLs + `socket_mode_enabled: false`) via
   `scripts/push_manifest.py`. The manifest also carries the `app_directory`
   listing URLs (see below), and the push is a **full-manifest** update — run
   it bare first (which previews and stops) so it cannot silently overwrite
   listing fields set in the App Directory form, then `--apply`.
6. **Install** at `https://slack.faultmaven.ai/slack/install` per workspace (the
   Orgs track needs 5+); confirm a row in the Postgres `slack_installations` table.

## Marketplace listing URLs

Slack requires the listing's landing page, privacy policy, and support URLs to be
hosted on a domain FaultMaven owns — a GitHub-hosted policy or repo README is
rejected. All three are served by `faultmaven-website` (Vercel, deploys from
`main`):

| Listing field | Value | Served by |
| --- | --- | --- |
| Installation landing page | `https://faultmaven.ai/slack` | `src/app/slack/page.tsx` |
| Privacy policy | `https://faultmaven.ai/privacy/slack` | `src/app/privacy/slack/page.tsx` |
| Support | `https://faultmaven.ai/support` | `src/app/support/page.tsx` |
| Support email | `support@faultmaven.ai` | — |
| Categories | Developer Tools, Productivity | — |
| Pricing | `freemium` | — |
| Languages | `en-US` | — |

The listing uses the **apex** host (`faultmaven.ai`), which 301s to `www` — all
three resolve 200. The site canonicalises to `www`, so leave the manifest on the
apex form to match what is set rather than "fixing" it into a mismatch.

**The installation landing page does not currently offer an install path.**
`manifest.json`'s `app_directory.installation_landing_page` is
`https://faultmaven.ai/slack`, and that page (`src/app/slack/page.tsx` in
`faultmaven-website`) offers the community workspace invite, not an install
link. A listing resubmission needs one of the two changed: either the page
adds an install path, or `installation_landing_page` points at a page that has
one.

These pages must be live **before** the listing is submitted — Slack fetches
each URL during review.

These values are also declared in `manifest.json` under `app_directory`, so the
manifest is a complete description of the app and a push is idempotent rather
than a gamble. Every value there is the one already set on the server — none is
a guess.

⚠️ **`app_directory` does not come back from `apps.manifest.export`** (verified
2026-08-07). It is write-only: `apps.manifest.validate` accepts it, but a preview
will always render the whole block as an addition, because the live side has
nothing to compare against. That is expected and is **not** drift. It also means
the block cannot be verified programmatically — after any push that touches it,
confirm the App Directory form by eye.

Because of that, the values here must only ever be **copied from the form**,
never invented.

`use_direct_install` and `direct_install_url` are the two optional fields and are
deliberately **absent**: the form shows no direct-install entry, and an optional
field whose live state is unknown is precisely what forced this block to be
rewritten twice. Add them only after reading them off the form. A guessed value in this block is applied blind over a real
selection, with no way to see the damage first.

The privacy policy is maintained only in `faultmaven-website`. This repo's
`PRIVACY.md` is a pointer to it, deliberately: two copies of a legal document
drift, and only the hosted one satisfies the requirement.

## The manifest must match the live app

The push is a **full-manifest replace**: anything present in the live App Config
but absent from `manifest.json` is reset. `push_manifest.py` therefore previews
by default and mutates only with `--apply`, and aborts rather than applying when
the live config cannot be read.

Because of that, `manifest.json` has to record what the app *actually* holds, not
only what this repo intended. Two entries exist for that reason alone:

- **`incoming-webhook`** (bot scope) — granted on the live app, added by hand in
  **OAuth & Permissions**, never through this file. Nothing here uses it: the
  shortcut handler replies via `response_url`, which is a per-interaction
  callback needing no scope, and `settings.incoming_webhooks` is absent. It is
  recorded because *removing* a granted scope sets `permissions_updated`, which
  forces every installed workspace to reinstall. Dropping it is a deliberate
  least-privilege cleanup with a reinstall cost — not a side effect of an
  unrelated push.
- **`oauth_config.pkce_enabled`** and **`settings.is_mcp_enabled`** — defaults
  Slack populates on the live app. Declared so a preview shows only real drift.

Scopes are listed in Slack's canonical (sorted) order for the same reason: a
reordered list produces a diff that looks like a change and isn't.

⚠️ This drift was invisible until 2026-08-07. `--validate` never read the live
config and `--diff` pushed, so there was no safe way to compare — the
`incoming-webhook` divergence sat undetected for the life of the repo. Run a bare
`push_manifest.py` periodically, not just before a push.

## Deferred (documented, not silently dropped)

- **Per-user FaultMaven account linking (PKCE)** (design.md §10.2). A Slack user
  is not a FaultMaven principal, and the flow that would make one is the part
  that is not built; every turn authenticates as the workspace's service account.
  The workspace→Team binding this used to be paired with **is** built — the
  backend ask is answered (ADR-017 D6), the API exists
  (`POST /api/v1/admin/integrations/slack/workspaces`), and the install-time flow
  lives in `binding.py` / `pending_binds.py` / `workspace_credentials.py`
  (design.md §10.1a).
- **Multi-replica / HA** — gated on externalizing the case store.

## Local development (Socket Mode)

Use a **separate** dev Slack app created from `manifest.dev.json` (Socket Mode
enabled). Set `SLACK_TRANSPORT=socket` + `SLACK_BOT_TOKEN`/`SLACK_APP_TOKEN`. See
`docs/LIVE_TEST.md`.
