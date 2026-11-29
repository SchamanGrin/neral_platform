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

## Current priority

E01: build and verify one reference retail analytics project. Then E02/E03 (Gitea API and isolation), E04 (deployment), E05 (evaluation), E06 (lifecycle). Do not build generic abstractions beyond what is necessary for the current experiment.
