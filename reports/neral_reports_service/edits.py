"""Правка документа (R26, R27): проверка по схеме, перенос правок в новую версию, журнал — разница по `block_id`.

Правка меняет только содержимое блоков: текст абзацев, заголовок, число и KPI (`value`, `text`), ячейки таблицы,
текст методологии. Состав и порядок блоков, их типы и прочие поля (данные графика, свойства, область, метка данных)
берутся из прежней версии; попытка их изменить — `invalid_document`. Ссылка на факт остаётся у фрагмента текста или
ячейки, только если их текст не тронут; правка числа из факта разрывает связь (`fact_ids` блока пустеют).
"""

import copy
import json
from importlib import resources

import jsonschema

EDITABLE = {"heading": ("text",), "methodology": ("text",), "kpi": ("value", "text"), "number": ("value", "text"),
            "text": ("paragraphs",), "table": ("rows",)}


class InvalidEdit(Exception):
    def __init__(self, message: str, block_id: str | None = None):
        super().__init__(message)
        self.block_id = block_id


_VALIDATOR = None


def validator() -> jsonschema.Draft202012Validator:
    global _VALIDATOR
    if _VALIDATOR is None:
        schema = json.loads(resources.files("neral_reports").joinpath("schemas", "document.schema.json")
                            .read_text(encoding="utf-8"))
        _VALIDATOR = jsonschema.Draft202012Validator(schema)
    return _VALIDATOR


def check_schema(doc) -> None:
    errs = sorted(validator().iter_errors(doc), key=lambda e: list(e.absolute_path))
    if errs:
        e = errs[0]
        path = "/".join(str(x) for x in e.absolute_path)
        raise InvalidEdit(f"документ не по схеме: /{path}: {e.message}")


def _plain(paragraphs: list) -> str:
    return "\n\n".join("".join(r.get("text", "") for r in p.get("runs", [])) for p in paragraphs or [])


def _shape(b: dict) -> dict:
    """Блок без редактируемого содержимого и служебных пометок — то, что правка менять не может."""
    s = {k: v for k, v in b.items() if k not in EDITABLE.get(b["type"], ()) + ("edited", "fact_ids")}
    if b["type"] == "table":
        s["rows"] = [{"key": r.get("key"), "cols": [c.get("col") for c in r.get("cells", [])]}
                     for r in b.get("rows") or []]
    return s


def _text_block(old: dict, new: dict) -> tuple[dict, dict | None]:
    oparas = old.get("paragraphs") or []
    facts = {r["fact_id"]: r["text"] for p in oparas for r in p.get("runs", []) if r.get("fact_id")}
    paras = []
    for i, np in enumerate(new.get("paragraphs") or []):
        runs = []
        for r in np.get("runs", []):
            fid = r.get("fact_id")
            if fid and facts.get(fid) == r["text"]:
                runs.append({"fact_id": fid, "text": r["text"]})
            elif r["text"]:
                runs.append({"text": r["text"]})              # фрагмент с правленым текстом — уже не факт
        same = i < len(oparas) and _plain([oparas[i]]) == _plain([{"runs": runs}])
        paras.append({"runs": runs, "claims": oparas[i].get("claims", []) if same else []})
    if [p.get("runs") for p in oparas] == [p["runs"] for p in paras]:
        return old, None
    out = copy.deepcopy(old)
    out["paragraphs"] = paras
    out["fact_ids"] = list(dict.fromkeys(r["fact_id"] for p in paras for r in p["runs"] if r.get("fact_id")))
    broken = bool(set(facts) - set(out["fact_ids"]))
    return out, {"before": _plain(oparas), "after": _plain(paras), "had_fact": bool(facts),
                 "fact_link_broken": broken}


def _number_block(old: dict, new: dict) -> tuple[dict, dict | None]:
    before = {"value": old.get("value"), "text": old.get("text")}
    after = {"value": new.get("value"), "text": new.get("text")}
    if before == after:
        return old, None
    out = copy.deepcopy(old)
    out.update(after)
    had = bool(old.get("fact_ids"))
    out["fact_ids"] = []
    return out, {"before": before, "after": after, "had_fact": had, "fact_link_broken": had}


def _table_block(old: dict, new: dict) -> tuple[dict, dict | None]:
    out = copy.deepcopy(old)
    before, after, had, broken = [], [], False, False
    for ri, (orow, nrow) in enumerate(zip(old.get("rows") or [], new.get("rows") or [])):
        for ci, (oc, nc) in enumerate(zip(orow["cells"], nrow["cells"])):
            if (oc.get("text"), oc.get("value")) == (nc.get("text"), nc.get("value")):
                continue
            cell = out["rows"][ri]["cells"][ci]
            before.append({"row": ri, "col": oc["col"], "text": oc.get("text"), "value": oc.get("value")})
            after.append({"row": ri, "col": oc["col"], "text": nc.get("text"), "value": nc.get("value")})
            if oc.get("fact_id"):
                had = broken = True
                cell.pop("fact_id", None)
            cell["text"] = nc.get("text")
            if "value" in oc or "value" in nc:
                cell["value"] = nc.get("value")
    if not before:
        return old, None
    out["fact_ids"] = [c["fact_id"] for r in out["rows"] for c in r["cells"] if c.get("fact_id")]
    return out, {"before": before, "after": after, "had_fact": had, "fact_link_broken": broken}


def _string_block(old: dict, new: dict) -> tuple[dict, dict | None]:
    if old.get("text") == new.get("text"):
        return old, None
    out = copy.deepcopy(old)
    out["text"] = new.get("text")
    return out, {"before": old.get("text"), "after": new.get("text"), "had_fact": False, "fact_link_broken": False}


MERGE = {"text": _text_block, "kpi": _number_block, "number": _number_block, "table": _table_block,
         "heading": _string_block, "methodology": _string_block}


def apply(base: dict, edited) -> tuple[dict, list[dict]]:
    """Новая версия из прежней `base` и правленого документа → (документ, изменения журнала)."""
    check_schema(edited)
    old_blocks, new_blocks = base["blocks"], edited["blocks"]
    if [(b["id"], b["type"]) for b in old_blocks] != [(b["id"], b["type"]) for b in new_blocks]:
        raise InvalidEdit("правка меняет содержимое блоков, а не их состав, порядок и типы")
    out = copy.deepcopy(base)
    changes = []
    for i, (ob, nb) in enumerate(zip(old_blocks, new_blocks)):
        if _shape(ob) != _shape(nb):
            raise InvalidEdit(f"у блока {ob['id']} ({ob['type']}) правится только содержимое", ob["id"])
        fn = MERGE.get(ob["type"])
        if fn is None:
            continue
        blk, ch = fn(ob, nb)
        if ch:
            blk["edited"] = True
            out["blocks"][i] = blk
            changes.append({"block_id": ob["id"], **ch})
    if not changes:
        raise InvalidEdit("в документе нет правок")
    return out, changes
