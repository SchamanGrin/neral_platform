# Задача scenario-larch-valley — демосценарий для встречи с Pine Creek

Ветка: `feature/scenario-larch-valley` (`neral-demo`). Ведётся по скиллу `create-demo-scenario` (решение владельца
2026-10-26: аналитическая работа, не задача платформы — без семиэтапного пайплайна).

| Что | Где |
| --- | --- |
| Бриф (подтверждён 2026-10-26) | `scenarios/larch_valley/BRIEF.md` |
| Контракт страницы и функций | `scenarios/larch_valley/docs/contract.md` |
| Макет экранов | https://claude.ai/artifact/QUYmnjV5ZuEVJQCFn2qxAS |
| Исходные материалы | `~/project/Neral/Pinecreek/` (стенограмма 21.10.2026, КП), pinecreek.ru |

Состояние (2026-10-27): данные, витрины, функции, проверки и страница готовы — `neral build larch_valley` 45/45
(≈ 2 мин с нуля, детерминизм подтверждён `neral checksum --compare`), `neral smoke` 13/13, страница проверена в
браузере через dev-сервер Vite. Ждёт владельца: пересборка образа `web` (страница попадает на сайт только с ней),
образ `e2e` и эталоны скриншотов, затем влив и выкатка на demo.neral.tech (`./deploy.sh larch_valley`).
Сценарий показа — `scenarios/larch_valley/docs/demo-script.md`.
