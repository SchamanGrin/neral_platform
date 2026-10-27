"""Справочники курорта из config.yaml: направления, объекты, позиции прайса, юрлица, каналы и кампании."""
from __future__ import annotations

import pandas as pd

# Позиции прайса: код → (объект, название, вид услуги в разбивке направления). Цены — в config.yaml.
ITEMS = {
    "green_18": ("course", "Грин-фи, 18 лунок", "Грин-фи гостей"),
    "green_9": ("course", "Грин-фи, 9 лунок", "Грин-фи гостей"),
    "buggy": ("course", "Багги", "Прокат и багги"),
    "clubs": ("course", "Сет клюшек", "Прокат и багги"),
    "tournament_fee": ("course", "Турнирный взнос", "Турнирные взносы"),
    "range": ("range", "Драйвинг-рейндж, 3 часа", "Драйвинг-рейндж"),
    "lesson": ("academy", "Занятие с тренером", "Академия — занятия и абонементы"),
    "trial": ("academy", "Пробное занятие", "Академия — занятия и абонементы"),
    "abonement": ("academy", "Абонемент, 6 занятий", "Академия — занятия и абонементы"),
    "startup": ("academy", "Программа «СТАРТАП»", "Академия — занятия и абонементы"),
    "member_new_individual": ("membership", "Членство индивидуальное", "Членства — продажи и продления"),
    "member_new_family": ("membership", "Членство семейное", "Членства — продажи и продления"),
    "renew_individual": ("membership", "Продление индивидуального членства", "Членства — продажи и продления"),
    "renew_family": ("membership", "Продление семейного членства", "Членства — продажи и продления"),
    "pool_adult": ("pool", "Вход взрослый", "Бассейн — входные билеты"),
    "pool_child": ("pool", "Вход детский", "Бассейн — входные билеты"),
    "pool_package": ("pool", "Пакет «Выходной день»", "Бассейн — пакет «Выходной день»"),
    "cabana": ("pool", "Кабана", "Бассейн — кабаны"),
    "rink_entry": ("rink", "Вход на каток", "Каток — вход"),
    "skates": ("rink", "Прокат коньков", "Прокат коньков"),
    "skis": ("trails", "Прокат лыж", "Прокат лыж"),
    "race_fee": ("trails", "Стартовый взнос лыжной гонки", "Соревнования"),
    "check_restaurant": ("restaurant", "Чек ресторана", "Ресторан клубного дома"),
    "check_grill": ("grill", "Чек Grill & Lounge", "Grill & Lounge"),
    "check_bar": ("pool_bar", "Чек бара у бассейна", "Бар у бассейна"),
    "house_night": ("houses", "Ночь в гостевом доме", "Проживание"),
    "event_private": ("venues", "Частное мероприятие", "Частные мероприятия"),
    "event_corporate": ("venues", "Корпоративное мероприятие", "Корпоративные мероприятия"),
    "event_own": ("venues", "Собственное мероприятие", "Собственные мероприятия"),
}
ITEM_ID = {code: i for i, code in enumerate(ITEMS, 1)}


def directions(cfg) -> pd.DataFrame:
    return pd.DataFrame([{"direction": k, "name": v["name"], "legal": v["legal"]} for k, v in cfg["directions"].items()])


def objects(cfg) -> pd.DataFrame:
    return pd.DataFrame([{"object": k, "name": v["name"], "direction": v["direction"], "open_from": v["open"][0],
                          "open_to": v["open"][1], "capacity": v.get("capacity"), "unit": v.get("unit")}
                         for k, v in cfg["objects"].items()]).astype({"capacity": "Int64"})


def items() -> pd.DataFrame:
    return pd.DataFrame([{"item_id": ITEM_ID[c], "object": o, "item": c, "name": n, "kind": k}
                         for c, (o, n, k) in ITEMS.items()])


def legal(cfg) -> pd.DataFrame:
    return pd.DataFrame([{"legal": k, "name": v["name"], "system": v["system"]} for k, v in cfg["legal"].items()])


def legal_of(cfg) -> dict:
    """Код позиции → юрлицо: ресторанные чеки — юрлицо ресторана (iiko), остальное — спортивное (1С Фитнес)."""
    obj_dir = {k: v["direction"] for k, v in cfg["objects"].items()}
    return {c: cfg["directions"][obj_dir[o]]["legal"] for c, (o, _, _) in ITEMS.items()}


def channels(cfg) -> pd.DataFrame:
    return pd.DataFrame([{"channel": k, "name": v["name"]} for k, v in cfg["marketing"]["channels"].items()])


def campaigns(cfg) -> pd.DataFrame:
    return pd.DataFrame([{"campaign": k, "channel": "direct", "name": v["name"], "interest": v["interest"]}
                         for k, v in cfg["marketing"]["campaigns"].items()])
