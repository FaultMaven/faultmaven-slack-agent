# FaultMaven Slack Agent

A Slack app (Bolt for Python) that turns a Slack thread into a FaultMaven case:
each message becomes a turn against the FaultMaven core API, and the result is
rendered back as Block Kit. Top-level modules, no installed package; Python 3.12.

## Run, test, lint

```bash
pip install -r requirements-dev.txt        # runtime + pytest, ruff, datamodel-code-generator
python -m pytest -q                        # CI "Test (pytest)"; the root conftest.py puts the repo on sys.path
ruff check .                               # CI "Lint (ruff)"; rule set pinned in ruff.toml
python scripts/generate_api_models.py      # CI "API Contract Drift Check" — must leave no diff
python scripts/preflight.py [--full]       # checks env, Slack tokens, backend; --full writes a case
python app.py                              # SLACK_TRANSPORT=socket (default) or http
```

- Run from the repo root: `.env` is read from the cwd, while relative
  `CASE_STORE_PATH` / `CREDENTIAL_STORE_PATH` resolve against the repo.
- The OAuth-store round-trip also runs on Postgres when `TEST_POSTGRES_URL`
  is set (CI sets it to a `postgres:16` service); unset, that case skips. A
  Postgres without TLS needs `?sslmode=disable` in that URL.
- `generate_api_models.py` needs `datamodel-codegen` and `ruff` on `PATH`,
  `pydantic-settings` (it applies the TLS root set first) and network access
  to fetch the pinned spec.
- **Preflight rotates credentials** under the refresh grant: the default run
  renews the default one, `--full` every bound workspace's. Never run it against
  a shared `SLACK_DATABASE_URL` or a copy of a running agent's credential store.

CI (`ci.yml`) runs lint, contract drift and test; the no-push Docker build
`needs: [lint, test]` only, and runs `scripts/check_tls_root_set.py` in the
built image. `publish-docker.yml` publishes to GHCR the commit
CI passed on a push to `main`; a `v*.*.*` tag or a manual dispatch publishes
only a commit with such a green push run. `workflow-lint.yml` runs actionlint
(FaultMaven/ci-actions `lint-workflows`) on any change under
`.github/workflows/`; keep it byte-identical to core's copy. A PR is
done when its check conclusions are green, not when local tests pass.

## Layout

| Path | Role |
|---|---|
| `app.py` | Builds the Bolt `App`; runs the Socket Mode loop, or hands off to `web.run_http` |
| `web.py` | FastAPI host for HTTP transport: `/slack/events`, `/slack/install`, `/slack/oauth_redirect`, `/faultmaven/callback` (bind return leg), `/health` |
| `config.py` | `Settings` (pydantic-settings, reads `.env`) and per-transport fail-fast validation; `DEFAULT_BOT_SCOPES` |
| `listeners/` | `assistant` (side panel), `events` (mention, thread replies, first plain DM), `shortcuts`, `actions` (buttons, and the data-box modal: `app.view`), `home`, `lifecycle` (`app_uninstalled`, `tokens_revoked`) |
| `listeners/_turn.py` | Shared pipeline: find-or-create case → turn → post; per-thread busy gate |
| `faultmaven/client.py` | Hand-written sync `httpx` client for the core API and its credential handling |
| `faultmaven/api_generated.py` | Generated from the pinned OpenAPI contract — never hand-edit |
| `store.py` | SQLite thread→case map (`thread_cases`), with tombstones for vanished cases |
| `credentials.py` | SQLite store for the rotated process-wide refresh token (`fm_credential`) |
| `oauth_store.py` | Builds every store on `SLACK_DATABASE_URL`: Slack installations, OAuth state, workspace credentials, pending binds |
| `workspace_credentials.py` | `fm_workspace_credentials`: Slack `team_id` → FaultMaven service-account credential |
| `binding.py`, `pending_binds.py`, `install_pages.py` | Install-time workspace binding (Slack OAuth chained to FaultMaven consent) |
| `rendering.py`, `slack_mrkdwn.py`, `slack_text.py` | TurnResult → Block Kit; Markdown → mrkdwn; Slack message → plain text |
| `slack_files.py` | Downloads attached files (bot-token auth) to forward as multipart evidence |
| `tls_root_set.py` | The one TLS root set (OS bundle + `TLS_EXTRA_CA_FILE`), named in `SSL_CERT_FILE`/`PGSSLROOTCERT` before any client is built |
| `scripts/` | `preflight.py`, `push_manifest.py`, `generate_api_models.py`, `check_tls_root_set.py` (the image's handshake check) |
| `manifest.json` / `manifest.dev.json` | Hosted (HTTP/OAuth) / local-dev (Socket Mode) Slack app manifests |

## Talking to Slack

- Two transports, one set of listeners. Listeners use Bolt's per-request
  `client` and `context.team_id`, never a captured global token.
- `socket` needs `SLACK_BOT_TOKEN` + `SLACK_APP_TOKEN`. `http` needs
  `SLACK_CLIENT_ID`, `SLACK_CLIENT_SECRET`, `SLACK_SIGNING_SECRET`,
  `SLACK_DATABASE_URL`; there is no SQLite default for it. `Settings` refuses to
  boot when any are missing.
- A summons (@mention, the Ask shortcut, the assistant panel, a first plain DM
  per `events.is_dm_summons`) opens a case in an unmapped thread. A plain reply
  continues a thread only if the `store` maps it or `events.recover_lost_case`
  re-links it from the thread's own history; otherwise it is ignored.
- A suggestion carrying `prefill` (contract 13.3.0's chat-data offer) is a
  data-box button, not a turn: it opens a modal (`rendering.build_data_box_view`)
  whose submission goes as `pasted_content` with no query. A DECIDE (the
  `save_chat_data` intent included) is a turn button, forwarded as received.
- One turn per thread: a message arriving mid-turn is skipped (⏭️), not queued.
  The gate is the in-memory `_busy` set in `listeners/_turn.py` — per process,
  no cross-replica lock.

## Talking to the FaultMaven core API

- Endpoints used: `POST /api/v1/cases`, `POST /api/v1/cases/{case_id}/turns`
  (multipart), `/api/v1/auth/{oauth/token,oauth/revoke,dev-login,me}`,
  `/api/v1/admin/integrations/slack/workspaces`, and `/health`. A 202 turn
  response is polled by GET of its `Location` (`FaultMavenClient._poll`).
- Default credential (`app.make_fault_client`): the refresh grant if
  `FAULTMAVEN_REFRESH_TOKEN` is set, or if a `CREDENTIAL_STORE_PATH` store exists
  and `FAULTMAVEN_API_TOKEN` is unset (a set API token wins, with a warning). A
  stored token beats the env one, which is only a first-boot seed. Otherwise
  `FAULTMAVEN_API_TOKEN`, then `FAULTMAVEN_DEV_LOGIN_USERNAME` (local auth only).
  Auth is lazy; the agent boots with the backend down.
- Under `SLACK_TRANSPORT=http`, a workspace bound in `fm_workspace_credentials`
  acts as its own service account; an unbound workspace falls back to the
  process-wide credential unless `FAULTMAVEN_REQUIRE_WORKSPACE_BINDING=true`
  refuses it. That setting fails boot under Socket Mode, which has no bindings.
- Every turn carries an `Idempotency-Key` (`listeners._turn`'s
  `message_turn_key` / `click_turn_key` / `shortcut_turn_key`; required by `submit_turn`, no default).
  `submit_turn` re-sends a turn whose outcome is unknown under that key until
  the API answers with it, bounded by the recovery bound; every attempt must
  send the same bytes, or the API refuses the key as reused. Attempt timeout and
  recovery bound derive from `limits.turnResponseBoundSeconds` on
  `GET /api/v1/meta/capabilities` (`FaultMavenClient.turn_timing`; env pins
  `FAULTMAVEN_REQUEST_TIMEOUT` / `FAULTMAVEN_TURN_RECOVERY_SECONDS`, fallback
  150 s / 660 s, used only until a read first succeeds: a failed read keeps
  the last good bound). Once `begin_shutdown` runs, `create_case` opens no case
  and no turn sends its first attempt: `submit_turn` checks before the probe and
  again after the probe and the token fetch, and the thread is told to resend. A labelled 504 (`REQUEST_TIMEOUT` final at once, `LLM_TIMEOUT` re-sent
  after its `Retry-After`, at most twice) committed nothing and surfaces as
  `FaultMavenNothingCommittedError`. Only an unlabelled 502/504 is a gateway.
  A 500 labelled `TURN_OUTCOME_UNKNOWN`, or with no code, may have committed
  (contract 15.1.0: a COMMIT the database did not say it rolled back, a failure
  after the commit, or a failure outside the route) and is the unknown outcome:
  re-sent under its key after `Retry-After`, twice at most, never "nothing was
  saved". A 500 with any other code committed nothing (while recovering an
  earlier attempt it is no answer about that one and keeps the loop going, as
  a 503 does). A turn's 404 means the case is gone only when labelled
  `CASE_NOT_FOUND` (contract 15.0.0); an unlabelled 404 never tombstones. Any other
  coded non-2xx is the app's own answer and commits nothing (a coded 502
  `LLM_PROVIDER_ERROR` is a `FaultMavenAPIError`, retry offered). While
  recovering, a 503 (every one commits nothing, `DATABASE_UNAVAILABLE`
  included) or an uncoded 5xx keeps the loop going; a 429 is waited for its `Retry-After`, or ends the loop at once
  when that outlasts the bound (`turn_cap` set for `TENANT_TURN_CAP_EXCEEDED`),
  and a wait that would reach the bound is cut short for one last ask.
- An archived case refuses every turn: 409 `CASE_ARCHIVED` is
  `CaseArchivedError`, final while recovering too. The reply links
  `{FAULTMAVEN_DASHBOARD_URL}/cases/{case_id}`, or names the case id without that
  setting; the thread stays bound and opens no new case. 503
  `CASE_ARCHIVE_IN_PROGRESS` is `CaseArchiveInProgressError`: on a first attempt
  it is not re-sent, and the thread is told to write again.
- When `POST /cases` fails with a timeout, a transport error or a 5xx, or its
  answer cannot be used, `run_turn` raises `CaseNotOpenedError`: no turn was sent, so the reply says that
  the message was not added and quotes nothing of the API. The other replies to a
  5xx or a timeout are about a turn.
- In a channel, a plain reply is ignored while its thread has no case. So
  `run_turn_and_post` adds " @mention me when you do." (`_mention_hint`) to every
  failure reply there that invites a resend and does not ask for a mention
  already. The `app_mention` handler does the same for a file it could not read,
  before any turn. The texts themselves do not say it.
- A turn with a Slack user carries `X-FaultMaven-Requester` (contract 15.6.0):
  `listeners._turn.requester_for(context)`, an HMAC of
  `<enterprise_id or team_id>:<user_id>` keyed by `Settings.requester_key`
  (signing secret under http, app token under socket; installed by
  `register_listeners`), never the raw Slack id. `submit_turn` takes only that
  id, as a required `requester` (None sends none, as preflight does); the core
  client holds neither the key nor the raw id. Core orders one account's
  admission by it: workspaces sharing the default credential rotate together.
  Core keeps a per-requester stamp in memory while busy; nothing persists it.
- A turn says who wrote its `query` (`query_source`, contract
  15.18.0): a button click `chosen` (`actions.apply_action`);
  every query this agent writes `generated` (the shortcut's seed, the summons
  and its empty-turn fallback re-send, a files-only message's query from
  `resolve_query` or a thread reply, preflight's smoke turn). The user's own
  text, the empty turn and the data box's paste-only turn send none: core
  reads absent as `typed`, the only query it searches for system output to
  offer back as data. Deploy window: a turn the previous release committed
  with no field, redelivered by Slack to this one with `chosen` or
  `generated` under the same key, is refused as a key reuse (409
  `IDEMPOTENCY_KEY_REUSE`, shown as `KEY_REUSE_TEXT`) instead of replayed:
  a one-time cost of the deploy.
- The contract is pinned in `api-contract.pin.json` (`ref` + `contractVersion`,
  which must agree). Adopting a new contract = move the pin and commit the
  regenerated `faultmaven/api_generated.py` in the same PR. The one exception
  (owner ruling, faultmaven#2717): an additive optional field an older core
  ignores may be sent ahead of the pin, as `query_source` was.

## Hard rules

- **Refresh tokens rotate.** Each renewal revokes the old token, so the new one
  is written (`credentials.py` / `fm_workspace_credentials`) before use. A failed
  write keeps the token, sets `cred.unpersisted` and keepalive retries it; never
  make that arm raise (it would discard the only live token). A missing
  workspace row means unbound, and drops the credential. `CREDENTIAL_STORE_PATH`
  and `SLACK_DATABASE_URL` must be durable; losing either needs re-provisioning or reinstalls.
- **Tenant check.** `FaultMavenClient._assert_expected_enterprise` rejects a
  workspace credential's minted token whose enterprise claim is absent or
  differs from the one recorded at bind. It skips the process-wide default
  principal and opaque (non-JWT) tokens; only
  `FAULTMAVEN_REQUIRE_WORKSPACE_BINDING` constrains the default. In the bind
  tables `enterprise_id` is Slack's Grid id; the tenant is `fm_enterprise_id`.
- **No migration tool.** Every table is created at startup if absent:
  `thread_cases`, `fm_credential`, `fm_workspace_credentials`, `fm_pending_binds`
  and the Slack SDK tables. Only `store.py` evolves a schema (guarded
  `ALTER TABLE ADD COLUMN`); any other shape change needs its own upgrade path
  or a table drop (plus re-binding, for `fm_workspace_credentials`).
- **Scopes stay in lockstep.** `config.DEFAULT_BOT_SCOPES` must match
  `manifest.json` bot scopes, apart from `MANIFEST_ONLY_BOT_SCOPES`
  (`tests/test_config.py` enforces this).
- **Untrusted text is escaped.** Engine output and backend error text are
  external input: `rendering.py` / `slack_mrkdwn.py` neutralize `<!channel>`-style
  broadcasts and raw link entities, and Block Kit chunking respects Slack's
  section limits (`tests/test_hardening.py`).
- **Sanitized filenames.** Slack-supplied filenames pass through
  `slack_files._safe_name` (basename only, no control chars, ≤255 chars, never
  `.`/`..`). Downloads are capped by `MAX_FILE_BYTES` (streamed) and `MAX_FILES`;
  a Slack sign-in page served instead of the file counts as a failed download.
- **Install pages** (`install_pages.py`) render only server-established values,
  HTML-escaped, never request input.
- **Manifest pushes are full replaces.** `scripts/push_manifest.py` mutates the
  live app only with `--apply`, and uses `SLACK_CONFIG_TOKEN` + `SLACK_APP_ID`
  (ops-only; not agent settings).

## Docs

- `docs/design.md`: design intent. §0 lists built vs not built; §12's tree is
  the planned layout (use the Layout table above). Backend contract §8, auth and
  multi-tenancy §10.
- `docs/HOSTING.md`: hosted deployment; `docs/LIVE_TEST.md`: real-workspace smoke test
- `docs/USER_GUIDE.md`: end-user behavior; `PRIVACY.md`: privacy policy pointer
