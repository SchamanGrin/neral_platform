"""Схема ответа шага write (R12) в strict-форме и проверка пределов strict-режима провайдера (R3, В3)."""

ENUM_TOTAL = 1000          # значений enum во всей схеме
CHARS_TOTAL = 120_000      # суммарная длина имён свойств, определений, значений enum и const
BIG_ENUM = 250             # у enum больше этого числа значений —
BIG_ENUM_CHARS = 15_000    # суммарная длина значений не больше этого


def claim_field_values(spec: dict) -> list[str]:
    if "values" in spec:
        return list(spec["values"])
    return list((spec.get("buckets") or {}).keys())


def nullable_enum(values: list) -> dict:
    """Перечень или null — через anyOf: `{"type": [T, "null"], "enum": [..., null]}` Anthropic отвергает.
    Пустой перечень (у пакета нет правил) — только null: `"enum": []` провайдер strict-режима отвергает
    (DeepInfra отвечает `finish_reason: error` без текста)."""
    if not values:
        return {"type": "null"}
    return {"anyOf": [{"type": "string", "enum": list(values)}, {"type": "null"}]}


def build(claims: dict, slots: list[str]) -> dict:
    props = {}
    for name, spec in claims.get("fields", {}).items():
        props[name] = nullable_enum(claim_field_values(spec))
    props["kind"] = {"type": "string", "enum": list(claims.get("kinds", {}))}
    props["fact_ids"] = {"type": "array", "items": {"type": "string"}}
    props["rule"] = nullable_enum(list(claims.get("rules", {})))
    claim = {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}
    paragraph = {"type": "object", "additionalProperties": False, "required": ["text", "claims"],
                 "properties": {"text": {"type": "string"}, "claims": {"type": "array", "items": {"type": "integer"}}}}
    section = {"type": "object", "additionalProperties": False, "required": ["slot", "paragraphs"],
               "properties": {"slot": {"type": "string", "enum": slots},
                              "paragraphs": {"type": "array", "items": paragraph}}}
    return {"type": "object", "additionalProperties": False, "required": ["claims", "sections"],
            "properties": {"claims": {"type": "array", "items": claim}, "sections": {"type": "array", "items": section}}}


def limit_issues(claims: dict, slots: list[str]) -> list[tuple[tuple, str]]:
    """[(путь в report.yaml, сообщение)] — нарушения пределов strict, с привязкой к полю пакета."""
    out = []
    total_enum, total_chars = 0, 0
    for name, spec in claims.get("fields", {}).items():
        vals = claim_field_values(spec)
        chars = sum(len(v) for v in vals) + len(name)
        total_enum += len(vals)
        total_chars += chars
        key = "values" if "values" in spec else "buckets"
        if len(vals) > ENUM_TOTAL:
            out.append((("claims", "fields", name, key),
                        f"поле {name}: {len(vals)} значений — больше предела strict-схемы ({ENUM_TOTAL} на схему)"))
        elif len(vals) > BIG_ENUM and chars > BIG_ENUM_CHARS:
            out.append((("claims", "fields", name, key),
                        f"поле {name}: {len(vals)} значений длиной {chars} символов — у enum больше {BIG_ENUM} "
                        f"значений предел {BIG_ENUM_CHARS} символов"))
    kinds, rules = list(claims.get("kinds", {})), list(claims.get("rules", {}))
    total_enum += len(kinds) + len(rules) + len(slots)
    total_chars += sum(map(len, kinds + rules + slots))
    if total_enum > ENUM_TOTAL and not out:
        out.append((("claims", "fields"), f"всего значений enum {total_enum} — больше {ENUM_TOTAL}"))
    if total_chars > CHARS_TOTAL:
        out.append((("claims", "fields"), f"суммарная длина имён и значений {total_chars} — больше {CHARS_TOTAL}"))
    return out
