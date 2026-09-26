import type { Screen } from "../api";

/** Россия › Юг › Ростовская территория: предыдущие уровни кликабельны, фильтры и KPI не сбрасываются. */
export function Breadcrumb({ path, onGo }: { path: Screen["path"]; onGo: (id: string) => void }) {
  return (
    <nav className="crumbs" aria-label="География">
      {path.map((p, i) => (
        <span key={p.id} style={{ display: "contents" }}>
          {i > 0 && <span className="crumbs__sep">›</span>}
          {i < path.length - 1 ? (
            <button onClick={() => onGo(p.id)} title={p.level_name}>{p.name}</button>
          ) : (
            <span className="crumbs__current" title={p.level_name}>{p.name}</span>
          )}
        </span>
      ))}
    </nav>
  );
}
