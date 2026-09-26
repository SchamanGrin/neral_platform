// Публичный API платформы для страниц сценариев (import ... from "@platform"): клиент API сценария и тема.
// Всё остальное — данные, контекст страницы, виджеты — сценарий пишет сам (scenarios/<id>/web/).
export { scenarioClient, type ScenarioClient, type ScenarioProps } from "./client";
export { flattenTokens } from "./customize";
