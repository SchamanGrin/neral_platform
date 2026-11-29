# Браузерные тесты платформы (Playwright): образ Microsoft с Chromium и системными библиотеками + тестовые пакеты.
# Сборка: docker compose --profile tools build e2e (скачивание образа ~1,5 ГБ — делается один раз).
# Запуск: docker compose run --rm e2e [аргументы playwright test], напр. --update-snapshots, -g <сценарий>.
FROM mcr.microsoft.com/playwright:v1.63.0-noble
ENV HOME=/tmp CI=1
WORKDIR /repo/core/e2e
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY playwright.config.ts ./
COPY lib/ lib/
COPY specs/ specs/
ENTRYPOINT ["npx", "playwright", "test"]
