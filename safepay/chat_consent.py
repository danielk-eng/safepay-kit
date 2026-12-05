"""Buyer consent to issue an invoice, decided by code — not by the model.

classify(text) -> "yes" | "no" | "other"
  yes   — a short, unambiguous confirmation made only of confirmation words («да», «оформляйте», «выставляйте счёт»…)
  no    — any negation / stop word («нет», «не надо», «передумал», «подождите»…), even mixed with «да»
  other — everything else (questions, «да, но…», changes to the cart, anything with extra words): the model asks

issue_intent(text) — the buyer's own message asks to issue the invoice («…и выставляйте счёт»), used to allow the model's
complete_checkout for a cart created or changed in the same message (one-message orders).
"""
from __future__ import annotations

import re

_YES = {
    "да", "даа", "ага", "угу", "ок", "окей", "ok", "okay", "хорошо", "отлично", "супер", "конечно", "давайте", "давай",
    "оформляйте", "оформите", "оформляй", "оформи", "оформить", "оформляем", "оформим", "выставляйте", "выставьте", "выставляй",
    "выстави", "выставить", "подтверждаю", "подтверждаем", "согласен", "согласна", "согласны", "беру", "берём", "берем",
    "годится", "подходит", "устраивает", "присылайте", "пришлите", "присылай", "пришли", "жду", "верно", "точно",
    "именно", "идёт", "идет", "+", "yes", "го",
}
_FILLER = {
    "пожалуйста", "плиз", "ну", "тогда", "всё", "все", "это", "его", "мне", "счёт", "счет", "ссылку", "ссылка", "на",
    "оплату", "оплата", "оплаты", "можно", "так", "вот", "уже", "сразу", "и", "спасибо", "так", "заказ", "этот",
}
_NO = re.compile(r"(^|\s)(нет|не|неа|ни|нельзя|отмена|отмени\w*|отказ\w*|передумал\w*|стоп|подожд\w*|погод\w*|"
                 r"позже|потом|рано|no|stop|cancel)(\s|$)")
_INTENT = re.compile(r"\b(выстав\w*|оформ\w*|пришл\w*\s+ссылк\w*|присыла\w*\s+ссылк\w*|ссылк\w*\s+на\s+оплат\w*|"
                     r"подтвержда\w*)\b")
_HEDGE = re.compile(r"(^|\s)(но|однако|только|если|или|либо|вместо|кроме|без|ещё|еще|а)(\s|$)")


def _norm(text: str) -> str:
    t = (text or "").lower().replace("ё", "ё")
    t = re.sub(r"[!.,;:()\"«»…—–\-]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def classify(text: str) -> str:
    raw = (text or "").strip()
    t = _norm(raw)
    if not t:
        return "other"
    if _NO.search(f" {t} "):
        return "no"
    if "?" in raw or len(raw) > 80:
        return "other"
    toks = [w for w in t.replace("?", " ").split() if w]
    if len(toks) > 8 or not any(w in _YES for w in toks):
        return "other"
    if all(w in _YES or w in _FILLER for w in toks) and not _HEDGE.search(f" {t} ".replace(" и ", " ")):
        return "yes"
    return "other"


def issue_intent(text: str) -> bool:
    t = _norm(text)
    return (bool(_INTENT.search(t)) and not _NO.search(f" {t} ") and "?" not in (text or "")
            and not re.search(r"(^|\s)(если|или|либо)(\s|$)", t))


def is_short_yes(text: str) -> bool:
    """Only confirmation words, no item / cart content."""
    return classify(text) == "yes"
