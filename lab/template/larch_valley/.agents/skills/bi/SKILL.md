---
name: bi
description: BI-разработка для задания Larch Valley.
---

# BI-разработка

Изучите `bi/api/main.py` и frontend starter. API предоставляет `app` FastAPI и независимый от БД
`/healthz`; внешний префикс — `/bi/`. Используйте стандартную библиотеку Python для HTTP к базе,
не добавляйте неустановленные Python-пакеты. Платформа: FastAPI 0.118.0, uvicorn 0.37.0.
Frontend: React/react-dom 19.3.0, maplibre-gl 5.24.0, supercluster 9.1.0; сборка TypeScript 5.9.3
и Vite 7.3.6. Это доступные зависимости, не требование использовать их все.

Allowlist файлов — в AGENTS.md. Не добавляйте package.json, конфиги сборки, Dockerfile, `.env*`
или node_modules в `bi/`. Локальной команды сборки в комплекте нет: не запускайте `npm install`.
Проверьте синтаксис Python командой из AGENTS.md, отправьте main и сверьте deployed SHA;
затем проверьте `/bi/healthz`, `/bi/api/ping` и UI. Starter — проверка доставки, не готовый анализ.
