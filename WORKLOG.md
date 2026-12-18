# DevOps Agent - Work Log

> Auto-maintained by Claude Code `/memory` skill. Last updated: 2026-12-11
> The previous log (last entry 2026-03-26) is archived at `docs/archive/WORKLOG.md`.

## Current State
- **Last Session:** 2026-12-11: no code changes; helped the owner add credits via `/api/admin/add-credits`. The 2026-10-17 work was committed on 2026-12-17 to branch `direct-tool-execution`.
- **Deploy Status:** Last merged to main: `2389a21` (#276, 2026-10-16). Since 2026-12-08 production runs on the home PC (WSL + Cloudflare Tunnel); EC2 is stopped on purpose. The 2026-10-17 work has not been deployed.
- **Branch:** `direct-tool-execution` (pushed 2026-12-17; PR open, not merged)
- **Uncommitted Work:** None. Committed on `direct-tool-execution` (15 modified files + 2 new tests):
  - `src/agent/core.py`: new `DevOpsAgent.run_tool_direct()`
  - `services/approval_service.py`, `routes/mcp.py`, `routes/api_gateway.py`, `api/v1/tools.py`: now call it instead of the handler directly
  - `src/agent/safety.py`: removed dead `validate_command` / `validate_resource_operation`
  - `src/tools/command_tools.py`: built-in dangerous-command blocklist + `configure_dangerous_commands()`
  - New: `tests/test_direct_tool_execution.py`, `tests/test_dangerous_commands.py`
  - Docs already updated: CLAUDE.md, CLAUDE_RUNBOOK.md, `docs/governance-refactor.md`, `.github/copilot-instructions.md`
  - Targeted tests pass (73 passed, 2026-12-17). Full suite runs in CI on the PR.

## Recent Changes (last 5 sessions)

### 2026-12-11 - Admin credit top-up (no code changes)
- What was done: the owner's add-credits fetch failed with "URL scheme chrome is not supported" because it ran in a new-tab console. Fixed by running it on a devopsagent.io tab while signed in as the owner account.
- Deployed: n/a. Commit: none

### 2026-10-17 - Direct tool execution + dangerous commands (uncommitted)
- What was done: MCP and both direct-execution APIs skipped audit rows, `resource.*` webhooks, read-back verification and cache invalidation. All four out-of-loop callers now go through `run_tool_direct`. `safety.dangerous_commands` had never been enforced; `execute_command` now refuses matches on every path.
- Deployed: No. Commit: none yet

### 2026-10-16 - Sandbox-first, settings, theme, MCP package
- What was done: sandbox stands alone with practice missions, one step per reply, and markdown tables and headings in chat (#271, #273). Email 2FA setup gained Resend code (#272). Settings moved under the profile menu (#274) and the theme switch into that menu (#275). @devopsagent/mcp-server prepared as 1.0.7 (#276; the owner still has to run `npm publish`).
- Deployed: Yes. Commits: `e0f0d34`..`2389a21`

### 2026-10-15 - Audit steps 5-8, AWS permissions, signup tracking
- What was done: honest Dashboard (#259); real alerts: webhooks, Teams, budgets, digest (#260); real status checks (#261); one approval queue and one developer API (#262). Also: monthly free credits (#263), AWS permission requests (#264), AWS access levels (#266), price estimates labelled (#267), signup source plus sandbox-first onboarding (#268).
- Deployed: Yes. Commits: `feba758`..`1a743f4`

### 2026-10-14 - Audit steps 1-4 + approvals overhaul
- What was done: approvals reworked: solo self-confirm, org admins approve, one model for every path (#248-#250). /doctor locked down (#251). AI box fixed and Scaling removed (#252). Phone layouts fixed (#253, #254). Developer API fixed (#255). Public claims made honest (#256). Compliance replaced by security checks (#257). Shell pages removed (#258).
- Deployed: Yes. Commits: `1fc125e`..`84297e9`

## Pending / In Progress
- [ ] Run the full suite, then branch, commit and open a PR for the 2026-10-17 work
- [ ] Re-upload `cloudformation/devops-agent-role.json` to S3 if not done after #264/#266 (the quick-create link serves the old template until then)
- [ ] Owner: `npm publish --access public` from `mcp/` for 1.0.7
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
- The CLI (no signed-in user) still runs risky tools without confirmation.
- The Claude tool loop has no fabricated-action / hallucination check.

## User Preferences
- No Co-Authored-By or "Generated with Claude Code" attribution in commits or PRs
- Work through PRs (main can't be branch-protected on this plan); poll CI and merge explicitly, never `--auto`
- Plain wording in user-facing text; no emojis unless asked
