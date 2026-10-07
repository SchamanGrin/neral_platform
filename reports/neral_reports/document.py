"""Документ прогона (R13, раздел 3 «Документ»): JSON блоков по макету; числа форматирует код, текст — из ответа
`write` со ссылками на факты (в документе — фрагменты с `fact_id`, без шаблонной разметки)."""

import re

from . import __version__, fmt

_REF = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")


def first_paragraph(md: str) -> str:
    for chunk in re.split(r"\n\s*\n", md):
        c = chunk.strip()
        if c and not c.startswith("#"):
            return " ".join(c.split())
    return ""


def runs(text: str, facts: dict) -> tuple[list, list]:
    out, ids, pos = [], [], 0
    for m in _REF.finditer(text):
        if m.start() > pos:
            out.append({"text": text[pos:m.start()]})
        fid = m.group(1)
        f = facts.get(fid)
        out.append({"fact_id": fid, "text": fmt.fact(f) if f else "?"})
        ids.append(fid)
        pos = m.end()
    if pos < len(text):
        out.append({"text": text[pos:]})
    return out, ids


def build(rep: dict, pkg, facts: list, tables: dict, answer, data: dict, status: str, checks: list,
          params: dict, scope: dict, theme: str) -> dict:
    by_id = {f["id"]: f for f in facts}
    by_ref = {f["ref"]: f for f in facts if f.get("ref")}
    sections = {s["slot"]: s for s in (answer or {}).get("sections", [])} if isinstance(answer, dict) else {}
    blocks = []
    for si, sec in enumerate(rep["layout"].get("sections", [])):
        sb = list(enumerate(sec.get("blocks", [])))
        while sb and sb[0][1].get("type") == "page_break":      # разрыв в начале раздела — до его заголовка
            blocks.append({"id": f"s{si}_b{sb[0][0]}", "type": "page_break", "section": sec["slot"], "fact_ids": []})
            sb.pop(0)
        if sec.get("title"):
            blocks.append({"id": f"s{si}_title", "type": "heading", "section": sec["slot"], "text": sec["title"],
                           "fact_ids": []})
        for bi, b in sb:
            bid = b.get("id") or f"s{si}_b{bi}"
            t = b.get("type")
            blk = {"id": bid, "type": t, "section": sec["slot"], "fact_ids": []}
            for k in ("variant", "props", "style"):
                if b.get(k):
                    blk[k] = b[k]
            refs = ([b["ref"]] if b.get("ref") else []) + list(b.get("refs") or [])
            missing = [r for r in refs if r not in by_ref]
            if missing:
                blk["error"] = f"нет фактов {', '.join(missing)}"
            fs = [by_ref[r] for r in refs if r in by_ref]
            if t in ("kpi", "number"):
                if fs:
                    f = fs[0]
                    blk.update({"fact_ids": [f["id"]], "value": f["value"], "text": fmt.fact(f),
                                "label": (b.get("props") or {}).get("label") or f["ref"]})
            elif t == "table":
                if b.get("table"):
                    tb = tables.get(b["table"])
                    if tb is None:
                        blk["error"] = f"нет таблицы {b['table']}"
                    else:
                        blk["columns"] = tb["columns"]
                        blk["key"] = tb["key"]
                        blk["rows"] = tb["rows"]
                        blk["fact_ids"] = [c["fact_id"] for r in tb["rows"] for c in r["cells"] if c.get("fact_id")]
                else:
                    src = fs if refs else [f for f in facts if f.get("ref") and not f.get("table")
                                           and b.get("source") == "prepare"]
                    blk["columns"] = ["Показатель", "Значение"]
                    blk["rows"] = [{"key": [f["ref"]], "cells": [{"col": "Показатель", "text": f["ref"]},
                                                                {"col": "Значение", "text": fmt.fact(f),
                                                                 "value": f["value"], "fact_id": f["id"]}]}
                                   for f in src]
                    blk["fact_ids"] = [f["id"] for f in src]
            elif t == "chart":
                blk["data"] = {"facts": [{"id": f["id"], "ref": f["ref"], "key": f["key"], "value": f["value"],
                                          "unit": f.get("unit")} for f in fs]}
                if b.get("table") and b["table"] in tables:
                    blk["data"][b["table"]] = tables[b["table"]]["plain"]
                blk["fact_ids"] = [f["id"] for f in fs]
            elif t == "text":
                paras = []
                for p in (sections.get(sec["slot"]) or {}).get("paragraphs", []):
                    r, ids = runs(p["text"], by_id)
                    paras.append({"runs": r, "claims": p.get("claims", [])})
                    blk["fact_ids"] += [i for i in ids if i not in blk["fact_ids"]]
                blk["paragraphs"] = paras
            elif t == "methodology":
                blk["text"] = first_paragraph(pkg.methodology)
            elif t and t.startswith("custom:"):
                blk["data"] = {"facts": {f["ref"]: f for f in fs}, "tables": {k: v["plain"] for k, v in tables.items()
                                                                            if k == b.get("table")}}
                blk["fact_ids"] = [f["id"] for f in fs]
            blocks.append(blk)
    return {
        "format_version": "1.0",
        "report": {"id": rep["id"], "title": rep["title"], "package_hash": data["package_hash"], "path": str(pkg.dir)},
        "data": {"version": data.get("version"), "guarantee": data.get("guarantee"), "taken_at": data.get("taken_at"),
                 "snapshot_id": data.get("snapshot_id")},
        "params": params, "scope": scope,
        "layout": {"page": rep["layout"].get("page", {})},
        "blocks": blocks,
        "claims": (answer or {}).get("claims", []) if isinstance(answer, dict) else [],
        "checks": checks,
        "status": status,
        "render": {"module_version": __version__, "theme": theme, "package_hash": data["package_hash"]},
    }
