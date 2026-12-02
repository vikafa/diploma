"""Best-effort removal of obvious contacts, not a guarantee of anonymization."""
import re


def minimize(text: str) -> str:
    text=re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}","[электронная почта скрыта]",text)
    text=re.sub(r"(?<!\w)(?:\+7|8)[\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}(?!\d)","[телефон скрыт]",text)
    return re.sub(r"(?i)(пароль|password|api[_ -]?key|токен)\s*[:=]\s*\S+",r"\1: [скрыто]",text)
