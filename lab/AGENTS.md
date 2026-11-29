# Agent instructions — Neral BI Lab

## Context

Code First / AI Native BI assessment playground. Read README.md and docs/requirements.md, docs/architecture.md, docs/decisions.md and docs/roadmap.md before changing architecture or scope.

## Working rules

- Prefer the smallest reproducible solution. Reuse existing components; no custom portal or orchestration platform in MVP.
- Gitea is the candidate Git service; the platform source repository is currently GitHub. ClickHouse, Airflow and dbt are agreed requirements.
- Treat proposed components as hypotheses until verified. Record evidence and update ADR status when appropriate. Do not invent experiment results.
- Prefer pinned dependencies, executable examples, repeatable tests and code-based configuration.
- Never commit secrets, real client data, candidate credentials or personal data. Use synthetic fixtures and safe placeholders.
- Candidate code is untrusted. Never execute it on the control plane or with administrative/cloud credentials. Never expose private evaluator or reference solutions to candidate repositories. Use an isolated runtime and validate webhooks and permissions.
- Keep lifecycle operations idempotent and preserve resource IDs on errors for cleanup. Do not silently destroy archives or resources outside the target assignment.
- Separate templates distributed to candidates from platform code and private evaluation assets. Validate the allowlist of files copied to a candidate repo.
- Document design changes and test results. Run relevant tests before claiming success; report limitations and failures explicitly.
- Keep docs in Russian; identifiers, code and paths in English. Follow existing conventions.

## Issue-first workflow

All project work must be tracked in a GitHub issue, including implementation, documentation, research, experiments, bug fixes and refactoring. No task without an issue.

1. Before starting work, search existing issues and reuse the relevant issue or create a new one. Do not duplicate tasks. If a task originates in chat, transfer its requirements into the issue.
2. Before implementation, ensure the issue contains the goal and context, scope and constraints, a step-by-step implementation plan, and explicit, verifiable acceptance criteria. Use Markdown checklists for the plan and acceptance criteria. Link related ADRs, requirements, experiments and dependencies when applicable. Define criteria before writing code or changing documents; do not lower them after implementation merely to pass.
3. Use the issue as the source of truth for the task. Record material scope/plan changes, decisions, blockers and progress in the issue. Split unrelated work into separate linked issues.
4. Reference the issue number (#N) in relevant commits and pull requests. Follow the repository's existing branch and review rules.
5. Before completion, verify each acceptance criterion, record actual test commands/results or other evidence, link the commit/PR and relevant artifacts, and explicitly report unmet criteria and limitations.
6. Close the issue as completed only when all acceptance criteria are satisfied and the result is committed/merged into the intended target branch; otherwise leave it open and record the remaining work or blocker. Never claim unperformed checks passed.

### Required issue structure

- **Цель и контекст** — expected outcome and why the task is needed.
- **Границы и зависимости** — scope, constraints, related issues/ADRs (when applicable).
- **План реализации** — actionable checklist.
- **Критерии приёмки** — independently verifiable checklist, with expected results.
- **Результат и проверка** — completed work, evidence, commit/PR references, remaining limitations; fill during execution and before closing.

## Current priority

E01: build and verify one reference retail analytics project. Then E02/E03 (Gitea API and isolation), E04 (deployment), E05 (evaluation), E06 (lifecycle). Do not build generic abstractions beyond what is necessary for the current experiment.
