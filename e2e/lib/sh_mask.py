"""Маскирование секретов в сообщениях тестов."""


def mask_text(text: str, *secrets: str) -> str:
    for s in secrets:
        if s and len(s) >= 6:
            text = text.replace(s, "***")
    return text
