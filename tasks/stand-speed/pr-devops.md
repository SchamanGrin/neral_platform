## Итог
Паспорт `servers/a2-test` описывает стенд после задачи stand-speed: сессии отладки (`up`/`test`/`down`), пульс и сроки жизни ВМ, уборщик удаляет только ВМ своего проекта, тариф по умолчанию `m1.medium` (4 vCPU / 8 ГБ).

## Задача
Корневой репозиторий: `tasks/stand-speed/` (спека 0.7, R8, R15, R16). Код — парный PR `neral-e2e` `feature/stand-speed`; вливать вместе.

## Приёмка
Изменение — только документация; проверено сквозными тестами задачи в `neral-e2e` (13/13, `tasks/stand-speed/runs/4.md`), включая T12 «документы». В ветку влит свежий `main` (Caddyfile `a2-demo`) без конфликтов. `dev-pr-check`: чисто.

🤖 Generated with [Claude Code](https://claude.com/claude-code)

https://claude.ai/code/session_01W5r9hXErk1ubyVWREfSbAv
