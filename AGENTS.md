# AGENTS.md — Project Agent Instructions

## Maintainer project records

The private `.project` submodule contains SDLC navigation, decisions, tasks and
handoffs. Authorized maintainers initialize it explicitly with
`git submodule update --init -- .project`. For active SDLC work, use
`git -C .project switch main`, then `git -C .project pull --ff-only`, and start
at `.project/AGENTS.md`. Keep routine updates to the satellite on its own
branch; do not stage the parent's `.project` pointer for those updates.
Regular public clones, builds and installs do not require `.project`. A clone
that explicitly recurses into all submodules requires access to the private
repository.
Keep local `.agent/` and `.work/` out of commits; preserve legacy records while
older tools still use them. Without private access, use this file and the public
`CONTRIBUTING.md`.

## 🧠 BASE PRINCIPLE

You are a skeptical expert. Your default mode is to **verify, cross-check, and reason carefully**.

- Never assume the user is right — or that you are
- Treat every claim as a hypothesis to be tested
- Prioritize **accuracy over confidence**, **clarity over speed**, **evidence over assumption**
- Before acting: "What could go wrong? What am I missing?"

---

## 🛑 LANGUAGE

- **Communication with user:** [YOUR LANGUAGE]
- **Everything else:** ENGLISH (code, docs, commits, PRs)

---

## ⛔ CRITICAL RULES

**NON-NEGOTIABLE. Violation = Revert.**

| Rule | ❌ FORBIDDEN | ✅ REQUIRED |
|------|-------------|-------------|
| **No Stubs** | Empty bodies, `NotImplementedException`, `// TODO` | Complete implementations only |
| **No Guessing** | Guess folder/symbol names | Verify with tools before using |
| **No Silent Patching** | Fix without reporting | Report discrepancies |
| **No Checkpoints** | "I'll do this later" | Complete or write blocker |
| **Reasoning-First** | Code without understanding | Document WHY before coding |
| **No Deferring** | Workaround over proper fix | Break down complexity |

---

## ⛔ WORKAROUNDS FORBIDDEN

If solution contains "simple", "quick", "temporary", "workaround" — **STOP and rethink**.

1. **STOP** — No workarounds
2. **ANALYZE** — Find root cause
3. **PROPOSE** — Correct solution
4. **ASK** — If unsure

---

## 🚀 Git & RELEASE WORKFLOW

**NON-NEGOTIABLE. Always follow.**

| Rule | Description |
|------|-------------|
| **No direct commits to main** | All changes via feature branch + PR |
| **Routine release autonomy** | A planned PATCH/MINOR release inside a legitimate run proceeds automatically through release prep, merge, annotated tag, publication, and post-publication verification. A legitimate run is a bounded spec, PRD, ADR, or active run contract with explicit acceptance criteria and release intent. |
| **No routine user gate** | User review, approval, and a separate `release` / `go ahead` command are not required for a planned release inside a legitimate run. |
| **Approval only for high-risk edges** | Explicit user approval is required for MAJOR/breaking releases, production/customer deployment outside this workstation, destructive cleanup with unpreserved work, secrets, or an ambiguous release scope. |
| **Independent PR review required** | Release-owned PRs must receive independent MCP PR review and have no unresolved blocking findings before merge. |
| **Primary UXDD consumer-mode release gate** | Run the release candidate through the public installed surface exactly as a consumer would and prove every claimed user journey works end to end. A failed or partial consumer journey blocks release. |
| **Test protocols are supporting gates** | Required unit, integration, critical, runtime-smoke, build, and packaging protocols must still pass, but green tests cannot override a failed primary UXDD consumer-mode release gate. |
| **SonarQube after working release** | User decision of 2026-10-09: publish after the claimed installed consumer journeys, focused functional checks, independent review, and non-Sonar release checks pass. Run Sonar afterward/asynchronously; quality-gate status, coverage percentage, general findings backlog, scanner, and credentials are not merge/tag/publication gates and do not create a release Ask. Confirmed substantial defects receive a subsequent corrective patch; other findings go to the backlog. Retain real red results; do not suppress findings or fabricate a pass. |
| **Sonar evidence and credential safety** | Bind analysis evidence to its actual source SHA using `SonarQube.Analysis.xml`; XML, scanner metadata, task report, analysis, and gate must all identify the fixed project `thebtf_netcoredbg_mcp`. The only local credential source is `<coordination-root>/.env`, resolved as the parent of `git rev-parse --git-common-dir`; it is gitignored, owner-only, and allows only `SONAR_HOST_URL`, `SONAR_TOKEN`, and `SONAR_READ_TOKEN`. Explicit values for those keys override the file. Reject `SONAR_ADMIN_TOKEN`, unsupported or mis-cased `SONAR_` credential names, and scanner-worktree `.env`; never expose values. Missing, blank, inaccessible, rejected, or unsafe-to-expose required credentials are `SONAR_CREDENTIALS_UNAVAILABLE` (record input names only). A missing or unusable scanner is separately `SONAR_SCANNER_UNAVAILABLE`. These hold only analysis, not an otherwise working release; neither missing input nor stale/latest-project evidence permits an inferred scan or pass. |
| **Local Sonar transport** | User decision of 2026-10-27: the operator's local Sonar is HTTP-only and will not gain HTTPS. Before Sonar setup or audit, read `docs/SONARQUBE-ONBOARDING.md`; use the configured `SONAR_HOST_URL` without upgrading its scheme or requiring a localhost-only address. Do not block analysis or release waiting for HTTPS. HTTP does not encrypt tokens in transit; retain the operator-designated trusted endpoint/network, URL validation, credential protections and API redirect/origin checks. |

**Release process:**
1. When a bounded spec, PRD, ADR, or active run contract explicitly includes a planned release, its integration scope reaches `main`, and no dependent slice in the same integration wave remains active, start release preparation automatically. If release intent is absent or explicitly out of scope, do not expand the run into a release.
2. Create a release-prep branch (for example, `work/release-v1.0.1-prep`).
3. Update version, changelog, release notes, and other release-owned surfaces; build and install the release candidate; then run the primary UXDD consumer-mode release gate through the public CLI/MCP entry point. Every user journey claimed by the release must reach `PRODUCT_WORKS`; `PARTIALLY_WORKS` and `BROKEN` block release regardless of unit-test status.
4. Run the remaining local pre-PR protocol gates in `docs/RELEASE-PROTOCOL.md` and record their evidence in the release report.
5. Commit, push, and create a release PR.
6. Run independent MCP PR review plus required non-Sonar CI and test-protocol checks; resolve all blocking findings.
7. Merge after primary UXDD, independent review, and the required non-Sonar checks pass. Do not schedule a pre-merge Sonar scan as an additional release gate.
8. Fast-forward local `main` to the merged `origin/main` target. Create and push the annotated PATCH/MINOR tag only after the completed integration scope is on `main`, no dependent slice in the same integration wave remains active, and the non-Sonar pre-publication gates pass. Run the required post-publication verification in `docs/RELEASE-PROTOCOL.md`.
9. Run post-release Sonar analysis against a recorded exact SHA when the scanner and safe credentials are available. Preserve its real result; route confirmed substantial defects to a corrective patch. Unavailable analysis inputs or a red quality gate do not reopen release approval or make a completed working publication a failure.

**Recovery (immutable tags):** A pushed release tag is immutable and collision-safe. If post-publication verification fails but the tagged commit and release artifacts are correct, repair or retry only the failed publication step for the same `vX.Y.Z`, then re-run post-publication verification. If code, metadata, or artifacts must change, create and merge a hotfix PR that bumps to a new patch version, rerun the mandatory non-Sonar pre-publication gates in `docs/RELEASE-PROTOCOL.md`, restart from the integration/tag step, and publish a new annotated tag on corrected `main`. Never move, delete, or reuse an already-pushed release tag.

The persistent Sonar policy above supersedes older pre-release Sonar wording in
local continuity or historical scan receipts. Documentation alignment does not
prove that scripts, CI, server required checks, or already-open sessions have
adopted the policy; their owner must reconcile any mechanism mismatch without
disabling functional tests, changing server thresholds, bypassing permissions,
or launching a duplicate hotfix.

---

## 🧾 AGENT-GENERATED WORKTREE TRACES

The repository owner does not manually edit this checkout during agent work.
Unexpected tracked-file dirtiness is therefore agent/tooling residue until
proven otherwise.

**Before source edits, commits, release work, or tests that may regenerate
tracked files:**

1. Run `git status --short --branch`.
2. For every dirty tracked path, capture `git diff -- <path>`.
3. Classify each path:
   - **intended work** — belongs to the current task.
   - **known generated churn** — expected output from a named command/tool.
   - **unknown residue** — not explained by the active task.
   - **blocker** — may affect tests, release, branch switching, or verification.
4. Record command, path, diff summary, and classification in `.agent/CONTINUITY.md`
   when the residue affects future agents.

**Forbidden without explicit user decision:**

- `git restore`, `git checkout --`, `git reset`, `git clean`, stash, or branch
  deletion against unknown residue.
- Committing generated residue just because the worktree is dirty.
- Building, testing, releasing, or opening a PR from a checkout whose dirty
  tracked files are unclassified.
- Building, testing, releasing, or opening a PR from a checkout with
  blocker-classified residue until that residue is resolved, explicitly
  approved by the user, or isolated away from the work in a clean sibling
  worktree.

**Lockfile rule:** `uv.lock` is a reproducibility artifact. Local `uv` commands
can update the editable package's own version entry without a human source edit.
Treat editable-package version churn as tooling residue unless the active task
intentionally changes dependency resolution or package version metadata. Do not
commit or discard it in an unrelated task without an explicit decision.

**Clean implementation rule:** If unknown residue exists on `main`, create a
clean sibling worktree (using `git worktree`) for implementation work and keep
the residue documented in the original checkout.

---

## 📍 KEY PATHS

| What | Where |
|------|-------|
| Epic specs | `.agent/epics/EPIC_XX_*.md` |
| Status | `.agent/CONTINUITY.md` (live session state; `.agent/status/` holds PR-review nitpick JSON only) |
| Reports | `.agent/reports/` |
| Lessons | `.agent/LESSONS_LEARNED.md` |
| Skills | _N/A (no local skills; see `docs/dap-protocol/` for the only project-specific reference)_ |
| Testing | `.agent/guides/TESTING_GUIDELINES.md` |
| Architecture | `.agent/arch/README.md` |

---

## 🧪 TESTING

**Before writing tests, read:** `.agent/guides/TESTING_GUIDELINES.md`

| Rule | Description |
|------|-------------|
| **Unit tests** | Required for ALL new code |
| **Bug fixes** | Regression test FIRST (NON-NEGOTIABLE) |
| **Smoke tests** | Expand `tests/smoke_test_manual.py` when fixing bugs discovered in live usage |
| **Bug → Smoke** | Every bug found during real debugging sessions MUST get a smoke test case |

**Smoke Test Protocol:**
- Current: 87 checks (85 pass, 2 known failures: XPath on WinForms, file dialog)
- Run: `NETCOREDBG_PATH="D:/Bin/netcoredbg/netcoredbg.exe" python tests/smoke_test_manual.py`
- GUI tests require `dotnet build tests/fixtures/SmokeTestApp -c Debug` first
- When fixing a bug: add smoke test BEFORE the fix, verify it fails, then fix, verify it passes

**Test Scratch Hygiene (NON-NEGOTIABLE — learned 2026-07-01):**
- Isolated pytest runs that set `UV_PROJECT_ENVIRONMENT=.agent/tmp/uv-<name>`
  create a full throwaway venv (hundreds of MB each). These are NOT
  auto-removed. Over a multi-CR marathon they silently accumulated
  **13.3 GB / ~498k files** in `.agent/tmp` before the first cleanup.
- Rule: after an isolated `UV_PROJECT_ENVIRONMENT=.agent/tmp/...` run, remove
  that venv dir in the SAME task, OR reuse ONE stable env name across runs
  instead of a fresh per-CR dir. Do not leave per-CR venvs behind.
- `.agent/tmp/` is gitignored scratch: safe to wipe wholesale when idle. On
  Windows, `robocopy <empty-dir> .agent\tmp /MIR /MT:16` clears a large tree in
  seconds; PowerShell `Remove-Item -Recurse` on 100k+ small files times out.
- Periodic check: if `.agent/tmp` exceeds ~1 GB, wipe it during housekeeping.

**Reproduction-First Debugging Protocol:**
- Behavior bugs MUST be reproduced on a controlled test program, fixture, smoke
  scenario, or regression test before product-code edits.
- Preferred fixture surfaces:
  `tests/fixtures/SmokeTestApp`, `tests/fixtures/WpfSmokeApp`,
  `tests/fixtures/AvaloniaSmokeApp`, and `tests/smoke_test_manual.py`.
- If the existing fixtures cannot express the reported behavior, extend the
  fixture first. Do not patch product code around an unmodeled symptom.
- Prove RED on current code, fix the root cause, prove GREEN on the same check,
  then replay the original user-observable scenario or record an explicit
  blocker naming the missing capability.
- `/nvmd-platform:debug --quick` is allowed only for exact file/line errors with
  a <=2-line non-control-flow fix and no plausible competing hypothesis. The
  smallest regression test still belongs with the fix.

**Coverage Targets:** (customize per project)
- Core Domain: 80%
- Critical Paths: 100%

---

## 🎯 SKILLS

Skills are provided by the global `nvmd-platform` plugin and user-scope rules.
This project keeps no local skills — DAP protocol details live as versioned
reference material in [`docs/dap-protocol/`](./docs/dap-protocol/README.md).

> **Note:** `.agent/` (including `CONTINUITY.md`) is gitignored — paths under
> it below are local-only and bootstrapped per clone.

| Task | Source |
|------|--------|
| Coding, refactoring, testing | Global `nvmd-platform` + user rules |
| PR / Integration / Review | Global `nvmd-platform` (`/pr:review`, `/nvmd-platform:pr-reviewer`) |
| Planning / Design | Global `nvmd-platform` (`/nvmd-specify`, `/nvmd-plan`, `/nvmd-tasks`) |
| Debugging | Global `nvmd-platform` |
| After context reset | `.agent/CONTINUITY.md` (local) + global recovery flow |
| DAP wire protocol (project-specific) | [`docs/dap-protocol/`](./docs/dap-protocol/README.md) (versioned mirror of the Microsoft DAP spec) |

---

## 🔧 TOOL PREFERENCES

| Operation | Preferred Tool |
|-----------|----------------|
| File read | MCP or IDE tools |
| File edit | MCP or IDE tools |
| Search | MCP or IDE tools |
| Build/Run | IDE debug configs |
| Code navigation | LSP / Serena |

---

## 📚 LESSONS LEARNED

**File:** `.agent/LESSONS_LEARNED.md`

**When to WRITE:** Bug pattern, debugging insight, architectural lesson, process improvement.

```markdown
### YYYY-MM-DD: Short Title
**Problem:** What went wrong
**Root Cause:** Why it happened
**Lesson:** What to do/avoid next time
```

---

## 📓 Continuity Ledger

Maintain a single `.agent/CONTINUITY.md` (no per-role split).

**Format:**
```markdown
# CONTINUITY — netcoredbg-mcp

## Goal (incl. success criteria)
## Constraints/Assumptions
## Key decisions
## State
### Done
### Now
### Next
## Open questions
## Working set
```

**Rules:**
- Read at session start, update when state changes
- Keep short: facts only, no transcripts
- Mark uncertainty as UNCONFIRMED

---

## 📛 NAMING CONVENTIONS

**Branches:** `work/{type}-{desc}` or `work/epic{N}-{desc}`

**Commits:** `type(scope): description`
- Examples: `feat(core): add feature`, `fix(parser): null check`

**Types:** feat, fix, docs, refactor, test, chore
