# DevOps Agent - Work Log

> Auto-maintained by Claude Code `/memory` skill. Last updated: 2026-12-17
> The previous log (last entry 2026-03-26) is archived at `docs/archive/WORKLOG.md`.

## Current State
- **Last Session:** 2026-12-17: committed, merged (#378) and deployed the 2026-10-17 direct-tool-execution work; checked the npm package; tested the claude.ai connector after deploy.
- **Deploy Status:** #378 deployed to the home PC as `dd641ac` on 2026-12-17 22:18 UTC; #346 and #347 were merged after it and deploy the same way (check `/var/log/devops-agent-update.log` for what is live). Production runs on the home PC (WSL + Cloudflare Tunnel) since 2026-12-08; EC2 is stopped on purpose. Deploys: merge to main, wait for CI on the merge commit, then the 5-minute update timer (or `/usr/local/sbin/devops-agent-update`) pulls it.
- **Branch:** main (up to date with origin)
- **Uncommitted Work:** None (only this WORKLOG.md update)

## Recent Changes (last 5 sessions)

### 2026-12-17 - Direct tool execution shipped; npm and connector checks
- npm: `@devopsagent/mcp-server` 1.0.7 is published and `latest`; the published files match `mcp/`. MCP registry lists 1.0.7 as latest. No release needed.
- Committed the 2026-10-17 work on `direct-tool-execution` and opened #378. Local `main` was 195 commits behind, so the PR conflicted and CI never started; merged `origin/main` in (only `CLAUDE_RUNBOOK.md` conflicted, both sides kept) and pushed.
- CI passed on the PR and on the merge commit. Merged as `dd641ac` and deployed to the home PC.
- claude.ai connector after deploy: `devopsagent_health` (1.0.7, 593 tools), `list_vpcs` and `get_ec2_instances` all work, same results as before. No errors in the app log. Read-only connector calls write no `usage_logs` row (only chat does); audit rows and webhooks only fire on create/delete, which was not tested against the live account.
- Deployed: Yes. Commit: `dd641ac`

### 2026-12-11 - Admin credit top-up (no code changes)
- What was done: the owner's add-credits fetch failed with "URL scheme chrome is not supported" because it ran in a new-tab console. Fixed by running it on a devopsagent.io tab while signed in as the owner account.
- Deployed: n/a. Commit: none

### 2026-10-17 - Direct tool execution + dangerous commands
- What was done: MCP and both direct-execution APIs skipped audit rows, `resource.*` webhooks, read-back verification and cache invalidation. All four out-of-loop callers now go through `run_tool_direct`. `safety.dangerous_commands` had never been enforced; `execute_command` now refuses matches on every path.
- Deployed: 2026-12-17 via #378 (`dd641ac`)

### 2026-10-16 - Sandbox-first, settings, theme, MCP package
- What was done: sandbox stands alone with practice missions, one step per reply, and markdown tables and headings in chat (#271, #273). Email 2FA setup gained Resend code (#272). Settings moved under the profile menu (#274) and the theme switch into that menu (#275). @devopsagent/mcp-server prepared as 1.0.7 (#276; the owner still has to run `npm publish`).
- Deployed: Yes. Commits: `e0f0d34`..`2389a21`

### 2026-10-15 - Audit steps 5-8, AWS permissions, signup tracking
- What was done: honest Dashboard (#259); real alerts: webhooks, Teams, budgets, digest (#260); real status checks (#261); one approval queue and one developer API (#262). Also: monthly free credits (#263), AWS permission requests (#264), AWS access levels (#266), price estimates labelled (#267), signup source plus sandbox-first onboarding (#268).
- Deployed: Yes. Commits: `feba758`..`1a743f4`

## Pending / In Progress
- [ ] Re-upload `cloudformation/devops-agent-role.json` to S3 if not done after #264/#266 (the quick-create link serves the old template until then)
- [ ] Extract a shared `enforce_guardrails()` helper (the pipeline is still hand-copied at 8 sites)
- [ ] Concurrency follow-ups under gthread: `PROVIDER_HEALTH` counters, `CreditService.deduct()` row lock
- [ ] `docker-compose.yml` `app` service has `build: .` but no Dockerfile
- [ ] Remove `/api/v1` on or after its sunset date (2027-01-12)
- [ ] TODOS.md P0 #1: verify key ages (Anthropic, Moonshot, Groq, Brevo, Sentry, SECRET_KEY)

## Important Decisions
- 2026-10-14: Free credits refill monthly on every path (owner decision).
- 2026-10-15: AWS access levels use AWS-managed policies (`Read` = ViewOnly + SecurityAudit) with a guardrail deny on data reads.
- 2026-10-17: Every out-of-loop tool run goes through `run_tool_direct`; a direct handler call outside core.py fails the tests.
- Standing rule: no feature may return canned data when no cloud account is connected.

## Known Issues
- `/api/admin/add-credits` (`app.py:2678`) only works from a devopsagent.io tab while signed in as the owner email (403 otherwise). Its target lookup is `filter_by(email=...)`, which is case-sensitive, unlike the rest of the app's email lookups.
- 3 tests are environment-dependent (need public DNS or `ANTHROPIC_API_KEY`); they pass in CI.
- On Windows, 2 tests in `tests/test_aws_permission_requests.py` fail with `UnicodeDecodeError` (they read `core.py` with the cp1252 default). Run with `PYTHONUTF8=1`; CI (Linux) is unaffected.
- Before branching, `git fetch origin`: local `main` can fall far behind (195 commits on 2026-12-17).
- The CLI (no signed-in user) still runs risky tools without confirmation.
- The Claude tool loop has no fabricated-action / hallucination check.

## User Preferences
- No Co-Authored-By or "Generated with Claude Code" attribution in commits or PRs
- Work through PRs (main can't be branch-protected on this plan); poll CI and merge explicitly, never `--auto`
- Plain wording in user-facing text; no emojis unless asked
