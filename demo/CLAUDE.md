# CLAUDE.md

Общие инструкции проекта — в AGENTS.md (единый файл для всех агентов), проект платформы — в
docs/platform-design.md.

@AGENTS.md

## Специфика Claude Code

- Скиллы проекта — `.claude/skills/` (`create-demo-scenario`, `remove-demo-scenario`), вызываются через Skill tool
  (перечень — раздел «Скиллы проекта» в AGENTS.md).
- Визуальную проверку дашборда (`http://localhost:8080/<slug>/`) делай в браузере через claude-in-chrome:
  скриншот каждого view после сборки сценария.
