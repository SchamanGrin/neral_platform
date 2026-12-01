# CLAUDE.md — адаптер среды

Правил здесь нет. Общие инструкции проекта — AGENTS.md (единый файл для всех агентов),
проект платформы — docs/platform-design.md.

@AGENTS.md

Специфика Claude Code:

- `.claude/skills` — симлинк на `.agents/skills` (`create-demo-scenario`, `remove-demo-scenario`),
  вызываются через Skill tool; перечень — раздел «Скиллы проекта» в AGENTS.md.
- Визуальную проверку дашборда (`http://localhost:8080/<slug>/`) делай через claude-in-chrome:
  скриншот каждого view после сборки сценария. В другой среде — любой доступный браузерный инструмент.
