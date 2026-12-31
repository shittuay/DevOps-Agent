# TODOS

Tracked from CEO plan review — 2026-03-15. Updated 2026-03-24 (EXPANSION mode review). Updated 2026-06-10 (no-bs project analysis). **Last updated 2026-07-18.**

**July 2026 status:** the runway for P0 #2 (customer acquisition) is clear —
payments verified working (Stripe key rotated 2026-07-17, test checkout incl.
webhook confirmed), UI unified onto one app shell (PRs #55–#59), two full
Playwright functional audits pass clean across all 46 pages (3 production bugs
found+fixed: health-score/onboarding-scan crash, dead Skills feature, missing
deployments endpoint), and P0 #3 (trust) is complete. Distribution remains the
gap — execute MARKETING_PLAN.md.

---

## P0 — From 2026-06-10 project analysis (in priority order)

### [ ] 1. Verify and complete API key rotation from April security incident
April's post-hack scan flagged all API keys for rotation (manual). Confirm it happened: check age/last-changed of AWS IAM keys, Anthropic, Moonshot, Groq, Stripe, Brevo, Sentry, SECRET_KEY, CREDENTIAL_ENCRYPTION_KEY (rotating this one requires re-encrypting stored user credentials). Sources: AWS Secrets Manager `devops-agent/production`, `.env`, GitHub secrets. Rotate anything pre-dating the incident.

**Progress 2026-06-12 (found while debugging role-ARN save):**
- Dead April-incident key (`AKIAU4YZ…`, old account) was still in `/var/www/devops-agent/config/.env` on prod and was being loaded into the app env at startup, breaking all platform STS calls. Removed (backup `config/.env.bak-stale-keys` on the box). Audit `config/.env` for other stale values.
- [x] **Secrets Manager load fails in production** — FIXED 2026-06-12: root cause was that the `devops-agent/production` secret never existed in the new account (188046727805) after the June 5 migration. Rebuilt it on the box from `.env` via `scripts/rebuild_secret_from_env.py` (24 keys, AWS keys deliberately excluded) using a temporary scoped write policy on the instance role (since revoked). `init_secrets()` now loads in all workers. Note: managed keys are now sourced from the secret at startup and override `.env` — when changing one of them, update the secret too (re-run the rebuild script).
- [x] `CREDENTIAL_ENCRYPTION_KEY` set in prod — DONE 2026-06-12. Set to the PBKDF2-derived Fernet key the SECRET_KEY fallback was already producing (NOT the raw SECRET_KEY — the two code paths derive differently), so existing encrypted credentials stay decryptable and SECRET_KEY can now be rotated freely. Verified key-equality before writing, added to `.env` + the `devops-agent/production` secret (25 keys), live decrypt + AssumeRole confirmed via `/api/aws/test`, no more fallback warnings.
- Platform AWS auth is now the EC2 instance profile (`devops-agent-ssm-role`, new inline policy `devops-agent-assume-customer-roles` for `sts:AssumeRole`) — no static platform keys should exist anywhere.

**Progress 2026-07-17/18:**
- [x] Stripe keys rotated (all 10 STRIPE_* values). Root-caused why the rotation initially didn't take: server `config/.env` overrode Secrets Manager — precedence inverted in `stripe_integration.py` (PR #61), instance role granted `GetSecretValue` on the production secret, and **Secrets Manager is now authoritative for Stripe**. Quarterly rotation procedure documented in CLAUDE_RUNBOOK.md; a scheduled routine creates a calendar reminder every quarter (next: 2026-10-15).
- [x] AWS deploy credentials: old key deactivated during rotation broke deploys (GitHub secrets held it); replaced, then eliminated entirely via GitHub OIDC (see checked item below).
- [ ] STILL TO VERIFY: ages of Anthropic, Moonshot, Groq, Brevo, Sentry keys and SECRET_KEY / CREDENTIAL_ENCRYPTION_KEY against the April incident date.

### [ ] 2. Customer acquisition — first 20 paying users
Distribution, not code, is the gap. Execute MARKETING_PLAN.md + March Brevo campaign: launch email to contact list, Product Hunt / HN / r/devops posts, daily outreach, pricing page review. **Feature freeze until 20 paying users.**
**2026-07-18: fully unblocked** — payments verified end-to-end, onboarding scan crash fixed (was breaking the first-run experience), trust page + role-ARN + sandbox all live, app audits clean. This is now the only open P0 besides the key-age verification sub-item of #1.

### [x] 3. Trust/social proof to overcome the credential barrier — DONE (last sub-item, CI OIDC, closed 2026-07-18)
Biggest conversion blocker: handing an unknown vendor cloud credentials. Build a public `/security` page (encryption, role-ARN mode, guardrails stack), promote "start in sandbox — no credentials needed" onboarding, publish auditable least-privilege IAM policy JSON for role-ARN setup.

**Role ARN over access keys (expanded):** Access-key mode means storing long-lived secrets that can do anything the IAM user can until manually rotated — the same failure mode as the April incident. Role ARN + External ID (the Datadog/Vanta model) means the customer creates a role in their own account that trusts ours, scoped by External ID against confused-deputy attacks; `get_user_boto_client()` already does STS AssumeRole with 1-hour temp creds, and the customer can revoke instantly by deleting the role. Code support exists (`credential_service.py` dual-mode) — the work is:
- [x] Make role-ARN the recommended/default option in the settings UI and onboarding (access keys demoted to "simple/self-hosted" fallback) — DONE 2026-06-10: settings toggle reordered + role-ARN default with trust-policy JSON shown; onboarding AWS panel got an IAM Role/Access Keys toggle (role default) wired to `/api/aws/config`; platform account ID exposed via `PLATFORM_AWS_ACCOUNT_ID` env (default 188046727805)
- [x] Write and publish the least-privilege IAM policy JSON customers can audit before connecting — DONE 2026-06-10: `static/iam/devops-agent-readonly.json` (metadata only — no s3:GetObject, no GetSecretValue, no ssm:GetParameter) + `static/iam/devops-agent-management.json` (full capability, IAM read-only, PassRole conditioned to AWS services, secret values still excluded); explained in `docs/iam-policies.md`, linked from settings + onboarding, guarded by `tests/test_iam_policies.py` (8 tests)
- [x] CloudFormation quick-create link that provisions role + policy + external ID in two clicks — DONE 2026-06-10: `cloudformation/devops-agent-role.json` generated from the policy files by `scripts/build_cf_template.py`, hosted at s3://devopsagent-cf-templates (public read, validated via CloudFormation API); "Create role with CloudFormation" buttons in settings + onboarding auto-generate an External ID and open the console quick-create page; drift guarded by tests
- [x] Feature "we never need your access keys" on the `/security` page as a trust selling point — DONE 2026-06-10: public `/security` page (`templates/security.html`) covering role delegation, auditable policies, sandbox mode, encryption/isolation, guardrails, account security, vulnerability reporting; linked from landing + about footers; onboarding step 1 gained a "Start in sandbox" callout that enables `sandbox_mode` and completes onboarding (no credentials needed); `tests/test_security_page.py`
- [x] Related (ties into P0 #1): switch our own CI (`ci.yml`/`deploy.yml`) from stored `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` GitHub secrets to GitHub OIDC → AssumeRole, eliminating long-lived keys — DONE 2026-07-18: OIDC provider + `github-actions-deploy` role (SSM-only, repo-scoped trust); both workflows use `role-to-assume`; AWS key secrets removed from GitHub after verification

### [ ] 4. Decompose app.py (5,904 lines, 123 routes) into blueprints
Move route clusters into `routes/` blueprints group by group (chat APIs, dashboard, settings, onboarding, model switching). app.py becomes app factory + registration. Run pytest after each cluster. Target: under ~1,500 lines.

### [ ] 5. Tool reliability — smoke-test the 745-tool surface
(1) Registration integrity test: valid schemas, handler signatures match, every `delete_*`/`terminate_*` classified high-risk. (2) Live smoke test of ~30 most-used read-only tools against the real AWS account. (3) Error-path test: handlers return `{'success': False}` instead of raising.

### [ ] 6. Classify the five caller-supplied-URL tools as medium risk

**What:** Add `get_prometheus_targets`, `get_prometheus_alerts`, `get_grafana_datasources`, `get_sonar_projects`, and `nexus_list_repositories` to `medium_risk_tools` in `src/agent/safety.py`.

**Why:** All five take a caller-supplied `prometheus_url` / `grafana_url` / `base_url` and are absent from every risk list, so `safety.py` classifies them LOW risk — no confirmation, immediate execution. `assert_safe_url()` deliberately permits RFC1918 (these tools exist to reach self-hosted internal infra), so any authenticated user can make the production EC2 instance issue HTTP requests to arbitrary private addresses inside the VPC. This is live today via `routes/mcp.py`'s `_handle_tools_call`, which dispatches handlers directly with no sandbox and no confirmation for low-risk tools.

**Context:** Found by the 2026-09-02 CEO plan review while threat-modelling an anonymous MCP trial endpoint. The `get_` prefix is not in `safety.py`'s auto-detection list, which is the same `<provider>_<verb>_<noun>` blind spot CLAUDE.md already documents for `git_delete_branch` and `pagerduty_update_incident`. Fix is five names added to the `medium_risk_tools` set; the confirmation gate then routes non-approver callers through `services/approval_service.create_request` exactly as it does for the existing medium-risk git tools. Note this makes five read-only tools require confirmation, which is the intended trade.

**Effort:** S
**Priority:** P1
**Depends on:** None

### [x] 0. Root directory cleanup — DONE 2026-06-10
115 → 59 root entries. Junk scripts/screenshots deleted, contacts.csv untracked + purged from git history on both remotes, blog drafts moved to docs/blog/, stale remote branches deleted.

---

## P1 — Must fix before public launch

### [x] Wire scheduler to autonomous services — DONE
`services/scheduler.py`: PID file lock prevents duplicate scheduler threads under gunicorn. Added `_run_monitoring_tick()` (every 60s) — calls `ProactiveMonitoringService.check_now(user_id)` for every active user with cloud credentials. `_run_infra_sync()` now calls `sync_user_infrastructure(user_id)` for stale users (was only logging). Per-user sync runs in isolated daemon threads.

### [x] Fix scheduler multi-worker race condition — DONE
`services/scheduler.py`: `_acquire_scheduler_lock()` takes an OS file lock (`flock`) at startup. If another gunicorn worker holds it, the new worker skips `start_scheduler()` silently. The kernel releases the lock when the owner exits, so crashed workers leave nothing stale.

### [x] Stripe webhook atomicity — already correct (no fix needed)
`routes/billing.py`: `handle_checkout_completed()` subscription and credit_pack paths already have `try: db.session.commit() except Exception: db.session.rollback(); raise`. Outer handler returns 500 (triggering Stripe retry). Verified 2026-03-24.

### [x] Build guided onboarding flow — DONE
`templates/onboarding.html`: 4-step wizard — Welcome → Connect cloud (AWS/Azure/GCP credential forms) → Scanning (animated progress + real scan) → Results (resources found, cost findings, security findings, pre-filled first message). `app.py /chat`: redirects new users with no cloud credentials to `/onboarding`. `/api/onboarding/scan` endpoint runs `sync_user_infrastructure()` + queries findings summary.

### [x] First scan moment — DONE (part of onboarding)
`app.py /api/onboarding/scan`: After credentials saved in onboarding wizard, calls `sync_user_infrastructure(user_id)`, queries `CostOptimization` and `SecurityFinding` counts, returns summary with resource count, monthly cost, potential savings, critical security findings. Wizard shows real numbers in Step 3 and generates a personalised first chat message.

### [x] Sentry error tracking — DONE
`app.py:74-89`: `sentry_sdk.init()` with `FlaskIntegration` + `SqlalchemyIntegration`, `traces_sample_rate=0.1`. Set `SENTRY_DSN` env var to enable.

### [x] Log rotation — DONE
`src/utils/logging.py:139-143`: `RotatingFileHandler` with configurable `max_size_mb` (default 100MB) and 5 backups.

---

## P2 — Fix before paying customers

### [x] Per-tier chat rate limiting — DONE
`app.py`: `_chat_rate_limit()` callable + `@limiter.limit(_chat_rate_limit, key_func=lambda: str(current_user.id))` on both `/api/chat` and `/api/chat/stream`. Limits: free 10/hr, starter 60/hr, professional 200/hr, business 1000/hr.

### [x] Streaming in-flight guard — DONE
`models.py`: `Conversation.is_streaming` column. `api_chat_stream` checks and sets it before commit; `generate()` clears it in success path and `finally` safety net covers all error paths.

### [x] Dashboard sync async — DONE
`tasks/cloud_tasks.sync_user_infrastructure_task`: full sync + cost explorer + notifications. Route returns `{task_id}` immediately. `GET /api/dashboard/sync/status/<task_id>` polls state. Frontend polls every 3s (60 attempts max).

---

## P2 — Build for retention and growth

### [x] Weekly infrastructure digest email — DONE
`services/scheduler.py`: `_run_weekly_digest()` fires every Sunday (168h interval, weekday guard). Queries each user's past-7-day incidents, resolved count, cost savings, critical security findings. Calls `calculate_health_score()` for the grade. Sends HTML email via `EmailService.send_email()`. `_build_digest_html()` renders a branded dark-mode email with grade, stats table, and "View Dashboard" CTA.

### [x] Infrastructure health score on dashboard — DONE
`services/health_score.py`: `calculate_health_score(user_id)` returns `{grade, score, color, breakdown, last_updated}`. Deducts: critical security (-20pts each, max 60), high security (-8pts, max 24), cost waste (-10 per $100, max 30), unresolved incidents (-5pts, max 20), critical alerts (-5pts, max 15). `GET /api/dashboard/health-score`. Dashboard rebuilt from "Coming Soon" placeholder to full real-time dashboard: health grade front-and-center, 4 metric cards, health breakdown panel, recent incidents, cost-by-service, quick actions.

### [x] Publish DevOps Agent as MCP server — DONE
`routes/mcp.py`: Flask blueprint at `/mcp` prefix. `GET /mcp/sse` — SSE stream with session registry (in-memory queue per session, 10min TTL). `POST /mcp/messages?sessionId=` — JSON-RPC 2.0 dispatch. Handlers: `initialize`, `tools/list` (returns all 258 tools in MCP `inputSchema` format), `tools/call` (runs handler with user context + safety check), `ping`. Auth: `Authorization: Bearer <api-key>` via `APIGatewayService`. Registered in `app.py` with `csrf.exempt(mcp_bp)`.

---

## P2 — Swarm observability (from CEO plan review 2026-05-11)

### [x] Add swarm activation logging — DONE (commit 5dea5b5)
`src/agent/core.py:1124`: `self.logger.info(f"Swarm: {effective_swarm} agents | score={swarm_score} | tier={swarm_max_agents}")` — added after `_compute_swarm_agents()` call.

### [x] Swarm metadata badge on message (🐝 N agents · Xs) — DONE
`templates/index.html`: strips `🐝 *Swarm active — N agents*` header from response text, appends `<div class="swarm-meta">🐝 N agents · Xs</div>` below the bubble using `Date.now()` delta from fetch start.

### [x] Auto-suggest swarm tip for follow-up queries — DONE
`templates/index.html`: tracks `_lastSwarmAgents`/`_lastSwarmElapsedSec` after each Kimi response. On next `oninput`, `_maybeShowSwarmTip()` inserts a dismissible `🐝 Tip: Add "across all regions"...` banner above the input if previous response took >30s with swarm active.

---

## P3 — Architecture improvements

### [x] Extract CreditService
**What:** Create `services/credit_service.py` that wraps all reads/writes of `credits_remaining`.
**Why:** Credits are accessed in 30+ places across app.py, routes, and services. Per-tool pricing or team credit pools would require touching all 30 places.
**How to start:** Create `CreditService.deduct(user, amount, reason)`, `CreditService.grant(user, amount, reason)`, `CreditService.balance(user)`. Replace usages gradually.
**Effort:** M | **Depends on:** Green test suite (to catch regressions)

### [x] Fix `json.JSONDecodeError` and `BrokenPipeError` catches in chat stream — DONE
`app.py` `generate()`: explicit `except _json.JSONDecodeError` clause added before `except Exception`. Logs the malformed response with user context and yields a clear client-facing error message. `BrokenPipeError` was already caught at the earlier disconnect clause.

### [x] Extract `_ensure_subscription()` helper — DONE
`routes/billing.py`: `_ensure_subscription(user_id, initial_credits, stripe_customer_id, payment_gateway)` added after `_get_ngn_price_id()`. Two call sites replaced: `billing()` route (get-or-create free sub on page load) and `handle_checkout_completed` credit_pack branch (seed free sub when user has no subscription at time of credit pack purchase).

### [x] Move credit pack prices to config/DB — DONE (already implemented)
`models.py`: `NGNPriceConfig` already has `price_usd = db.Column(db.Numeric(10,2))`. `routes/billing.py` already reads `cfg.price_usd` with USD hardcode fallbacks. No additional work needed.

---

## Curriculum / Quiz

### [x] Cache Claude-generated quiz questions per module — DONE
`routes/curriculum.py`: `_quiz_cache: dict[str, tuple[list, float]]` at module level. `api_quiz_generate` checks cache first (TTL 1h); serves from cache if fresh, calls Claude on miss and populates cache. Questions are per-module (shared across users).

### [x] Auto-mark module complete on quiz pass — DONE
`routes/curriculum.py` `api_quiz_submit`: after `db.session.commit()`, if `passed` (pct ≥ 70): upserts `UserCurriculumProgress(completed=True, completed_at=datetime.utcnow())` for the module.
