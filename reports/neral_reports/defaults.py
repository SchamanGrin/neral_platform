"""Умолчания модуля (R41): типы утверждений, поля строки, словарь причинности, проверки, макет `standard`.

Пакет ссылается на них по имени и переопределяет нужное. Типы утверждений и правила пакет перечисляет явно:
умолчание не меняет смысл отчёта молча.
"""

STEPS = ["prepare", "agent", "write", "render", "check"]

DIRECTION = {"values": ["up", "down", "flat"]}
SHARE = {"buckets": {"<20%": [0, 0.2], "20-50%": [0.2, 0.5], ">=50%": [0.5, 1.01]}}

KIND_PRESETS = {
    "change": {"causal": False, "predicates": [{"sign": {"fact": 0, "field": "direction"}}]},
    "driver": {"causal": True, "predicates": [{"sign": {"fact": 0, "field": "direction"}},
                                              {"share_bucket": {"fact": 1, "field": "share"}}]},
    "share": {"causal": False, "predicates": [{"share_bucket": {"fact": 0, "field": "share"}}]},
    "mix": {"causal": True, "predicates": [{"sign": {"fact": 0, "field": "direction"}}]},
    "rate": {"causal": True, "predicates": [{"sign": {"fact": 0, "field": "direction"}}]},
    "top": {"causal": False, "predicates": [{"top_n": {"fact": 0, "n": 3}}]},
}

PREDICATES = {"sign", "share_bucket", "top_n"}

CAUSAL_LEXICON = ["из-за", "благодаря", "вследствие", "вызван", "обусловлен", "привел", "привёл", "повлиял",
                  "по причине"]

CHECKS = {"allow_numbers": [], "number_words": [], "identity_tolerance": 1e-9}

LAYOUTS = {
    "standard": {
        "page": {"size": "A4", "orientation": "portrait"},
        "sections": [
            {"slot": "summary", "title": "Итог", "required": True, "blocks": [{"type": "text"}]},
            {"slot": "details", "title": "Подробности", "required": False, "blocks": [{"type": "text"}]},
            {"slot": "calc", "title": "Расчёты", "required": False,
             "blocks": [{"type": "table", "source": "prepare"}]},
            {"slot": "method", "title": "Методика", "required": False, "blocks": [{"type": "methodology"}]},
        ],
    },
}

THEME = "default"

TEXT_BLOCKS = {"text"}  # блоки, куда идут абзацы ответа write
