"""Проверки прогона F7 (R14, R15): голые числа, ссылки на факты, предикаты утверждений, правила рекомендаций,
причинная лексика, тождества, форма ответа. Результат — список `{check, block, message}`; пусто — пройдено."""

import re
import unicodedata

import jsonschema

from . import writeschema

_REF = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")


def _norm(text: str) -> str:
    t = unicodedata.normalize("NFKC", text)
    return t.replace("−", "-").replace(" ", " ").replace(" ", " ")


def _sign(v) -> str:
    v = float(v)
    return "up" if v > 0 else "down" if v < 0 else "flat"


def needs(kind: dict) -> list[str]:
    """Что тип утверждения требует от строки — по его предикатам; подсказка модели на шаге write."""
    out = []
    for p in kind.get("predicates", []):
        for name, arg in p.items():
            i = int(arg.get("fact", 0))
            if name == "sign" and "equals" in arg:
                out.append(f"fact_ids[{i}] — факт со знаком {arg['equals']}")
            elif name == "sign":
                out.append(f"fact_ids[{i}] — факт, его знак — в поле {arg.get('field')}")
            elif name == "share_bucket":
                out.append(f"fact_ids[{i}] — доля, её корзина — в поле {arg.get('field')}")
            elif name == "top_n":
                out.append(f"fact_ids[{i}] — ранг не больше {arg.get('n', 3)}")
    return out


def predicate(name: str, arg: dict, claim: dict, facts: list, fields: dict) -> tuple[bool, str]:
    i = int(arg.get("fact", 0))
    if i >= len(facts) or facts[i] is None:
        return False, f"нет факта № {i} у строки"
    v = facts[i].get("value")
    if v is None or isinstance(v, str):
        return False, f"факт {facts[i]['id']} не число"
    if name == "sign":
        want = arg["equals"] if "equals" in arg else claim.get(arg.get("field"))
        if want is None:
            return False, f"поле {arg.get('field')} не заполнено: нужен знак факта fact_ids[{i}] (up, down, flat)"
        got = _sign(v)
        return got == want, f"знак факта {facts[i]['id']} = {got}, строка утверждает {want}"
    if name == "share_bucket":
        label = claim.get(arg.get("field"))
        if label is None:
            return False, f"поле {arg.get('field')} не заполнено: нужна корзина доли факта fact_ids[{i}]"
        rng = ((fields.get(arg.get("field")) or {}).get("buckets") or {}).get(label)
        if rng is None:
            return False, f"корзина {label!r} не объявлена"
        return rng[0] <= float(v) < rng[1], f"доля {float(v):.3f} вне корзины {label}"
    if name == "top_n":
        return float(v) <= int(arg.get("n", 3)), f"ранг {v} больше {arg.get('n', 3)}"
    return False, f"предикат {name} не известен"


def run(answer, facts_by_id: dict, claims_def: dict, slots: list, required_slots: list, checks_conf: dict,
        identities: list) -> list[dict]:
    out = []
    schema = writeschema.build(claims_def, slots)
    errors = sorted(jsonschema.Draft202012Validator(schema).iter_errors(answer), key=lambda e: list(e.path))
    for e in errors:
        out.append({"check": "form", "block": "/" + "/".join(map(str, e.path)), "message": e.message})
    if errors or not isinstance(answer, dict):
        return out
    claims = answer["claims"]
    if not claims:
        out.append({"check": "form", "block": "/claims", "message": "таблица утверждений пуста"})
    filled = {s["slot"] for s in answer["sections"] if s["paragraphs"]}
    for s in required_slots:
        if s not in filled:
            out.append({"check": "form", "block": f"section:{s}", "message": f"обязательный раздел {s} пуст"})
    fields, kinds, rules = claims_def.get("fields", {}), claims_def.get("kinds", {}), claims_def.get("rules", {})
    for i, c in enumerate(claims):
        where = f"claim:{i}"
        if not c["fact_ids"]:
            out.append({"check": "claim_predicate", "block": where, "message": "у утверждения нет фактов"})
            continue
        unknown = [f for f in c["fact_ids"] if f not in facts_by_id]
        if unknown:
            out.append({"check": "unknown_fact", "block": where, "message": f"нет фактов {', '.join(unknown)}"})
            continue
        fs = [facts_by_id[f] for f in c["fact_ids"]]
        for p in kinds.get(c["kind"], {}).get("predicates", []):
            (name, arg), = p.items()
            ok, why = predicate(name, arg, c, fs, fields)
            if not ok:
                out.append({"check": "claim_predicate", "block": where, "message": f"тип {c['kind']}: {why}"})
        if c.get("rule"):
            rule = rules.get(c["rule"])
            if rule is None:
                out.append({"check": "rule", "block": where, "message": f"правила {c['rule']} нет в пакете"})
            else:
                for p in rule.get("predicates", []):
                    (name, arg), = p.items()
                    ok, why = predicate(name, arg, c, fs, fields)
                    if not ok:
                        out.append({"check": "rule", "block": where,
                                    "message": f"рекомендация {c['rule']} не следует из фактов: {why}"})
    allow = [re.compile(p) for p in checks_conf.get("allow_numbers", [])]
    lexicon = [w.lower() for w in claims_def.get("causal_lexicon", [])]
    for s in answer["sections"]:
        for j, p in enumerate(s["paragraphs"]):
            where = f"{s['slot']}:{j}"
            for fid in _REF.findall(p["text"]):
                if fid not in facts_by_id:
                    out.append({"check": "unknown_fact", "block": where, "message": f"ссылка на несуществующий факт {fid}"})
            bare = _norm(_REF.sub(" ", p["text"]))
            if re.search(r"\{\{|\{%|\{#", bare):
                out.append({"check": "form", "block": where, "message": "в тексте остатки шаблонной разметки"})
            for rx in allow:
                bare = rx.sub(" ", bare)
            nums = re.findall(r"\d[\d\s.,]*", bare)
            if nums:
                out.append({"check": "bare_number", "block": where,
                            "message": f"голые числа в тексте: {', '.join(n.strip() for n in nums[:5])} — "
                                       "числа только ссылками {{fact_id}}"})
            low = bare.lower()
            if any(w in low for w in lexicon):
                idx = [k for k in p["claims"] if isinstance(k, int) and 0 <= k < len(claims)]
                if not any(kinds.get(claims[k]["kind"], {}).get("causal") for k in idx):
                    out.append({"check": "causal_lexicon", "block": where,
                                "message": "причинная формулировка без утверждения причинного типа"})
            for k in p["claims"]:
                if not (isinstance(k, int) and 0 <= k < len(claims)):
                    out.append({"check": "form", "block": where, "message": f"абзац ссылается на утверждение {k}, его нет"})
    for ident in identities:
        if abs(ident["sum"] - ident["delta"]) > ident["tol"]:
            out.append({"check": "identity", "block": ident["ref"], "message": "сумма вкладов ≠ Δ"})
    return out
