"""Plain catalog orders without the LLM: «хочу утренний абонемент на 3 занятия и пробное» → cart in milliseconds.

Deterministic and conservative: it fires only when EVERY word of the message is either a catalog alias, a
quantity, the morning option, or an ordering filler word. Anything else (a question, a price offer, a birthday,
«или», «без», «ещё», a subscription, a refund, an unknown word) returns None and the model handles the turn.
Amounts are still computed by Commerce/pricing; this module only maps words to SKUs."""
from __future__ import annotations

import re

_WORD = re.compile(r"[a-zа-яё0-9]+(?:-[a-zа-яё0-9]+)*", re.I)
_NUM = {"один": 1, "одну": 1, "одно": 1, "одна": 1, "два": 2, "две": 2, "пару": 2, "три": 3}
# words that may surround a plain order (prefix match on the lowercase word)
_FILLER = ("хоч", "хотел", "бы", "возьм", "бер", "нуж", "купит", "куплю", "оформ", "запиш", "запис", "давайте", "мне", "нам",
           "пожалуйста", "плиз", "и", "на", "в", "с", "сегодня", "абонемент", "заняти", "курс", "здравствуйте",
           "привет", "добр", "день", "вечер", "утро", "шт", "штук", "мож", "мне", "для", "себя", "выстав", "счет",
           "счёт", "пришлит", "ссылк", "оплат", "сразу", "тогда", "один", "одн", "раз")
_REJECT = re.compile(r"\?|скидк|дешев|дорог|рожд|подпис|возвр|верн|статус|оплатил|email|@|почт|\bили\b|\bесли\b|"
                     r"\bбез\b|\bкроме\b|\bвместо\b|\bещё\b|\bеще\b|\bне\b|\bнет\b|\bно\b|\bа\b|сравн|\bчем\b|какой|какая|"
                     r"какие|\bчто\b|сколько|расскаж|посовет|подбер|\bруб|₽|\bза\s+\d", re.I)
_MORNING = re.compile(r"утрен", re.I)


def _stem(w: str) -> str:
    w = w.lower().replace("ё", "е")
    return w if len(w) <= 4 or w.isdigit() else w[: max(4, len(w) - 2)]


def _tokens(text: str) -> list[str]:
    return [m.group(0).lower().replace("ё", "е") for m in _WORD.finditer(text)]


def parse(text: str, cfg) -> list[dict] | None:
    """Items for create_checkout, or None if this is not a plain, unambiguous catalog order."""
    if not text or len(text) > 200 or _REJECT.search(text):
        return None
    toks = _tokens(text)
    if not toks:
        return None
    used = [False] * len(toks)
    morning_rule = next((r for r in (cfg.section("promotions") or {}).get("rules") or []
                         if r.get("kind") == "option" and r.get("option") == "morning"), None)
    # aliases sorted longest first so «seo pro» beats «seo», «абонемент на 3» beats «абонемент»
    al = []
    for it in cfg.catalog:
        if not it.aliases or it.title.lower().startswith("подписка"):
            continue
        for a in (*it.aliases, it.sku):
            raw = _tokens(a)
            st = [_stem(t) for t in raw]
            if st and not all(x.startswith(_FILLER) for x in raw):   # «абонемент» alone says nothing: ask
                al.append((st, it))
    al.sort(key=lambda x: -len(x[0]))
    stems = [_stem(t) for t in toks]
    found: list[tuple[int, object]] = []
    for st, it in al:
        n = len(st)
        for i in range(len(toks) - n + 1):
            if not any(used[i:i + n]) and stems[i:i + n] == st:
                found.append((i, it))
                for j in range(i, i + n):
                    used[j] = True
    # «на 3 занятия» / «3 занятия» / «абонемент на 10»: the class count picks the pass
    for i, t in enumerate(toks):
        if t.isdigit() and not used[i] and i + 1 < len(toks) and stems[i + 1].startswith("заня"):
            it = cfg.item(f"pass{t}")
            if not it:
                return None
            found.append((i, it))
            used[i] = used[i + 1] = True
    if not found:
        return None
    qty_at: dict[int, int] = {}
    for i, t in enumerate(toks):          # «2 абонемента на 3 занятия»: a free number right before an item word
        if used[i]:
            continue
        n = int(t) if t.isdigit() else _NUM.get(t)
        if n is None:
            continue
        nxt = next((k for k in range(i + 1, len(toks)) if used[k] or not stems[k].startswith(("абон", "курс", "заня"))), None)
        tgt = next((pos for pos, _ in sorted(found, key=lambda f: f[0]) if nxt is not None and pos >= i), None)
        if tgt is None or n < 1:
            return None
        qty_at[tgt] = n
        used[i] = True
    morning = False
    for i, t in enumerate(toks):
        if used[i]:
            continue
        if _MORNING.match(t):
            morning, used[i] = True, True
        elif not t.startswith(_FILLER):
            return None                   # an unknown word: free-form, let the model read it
    items, seen = [], set()
    for pos, it in sorted(found, key=lambda f: f[0]):
        if it.sku in seen:
            return None                   # the same thing twice: ambiguous wording
        seen.add(it.sku)
        q = qty_at.get(pos, 1)
        if q > it.max_qty:
            return None
        d = {"sku": it.sku, "qty": q}
        if morning and morning_rule and it.sku in morning_rule.get("skus", []):
            d["morning"] = True
        items.append(d)
    if morning and not any(i.get("morning") for i in items):
        return None                       # «утренний» on something without a morning option
    return items


def cart_reply(order: dict) -> str:
    lines = []
    for ln in order.get("cart", []):
        q = f" × {ln['qty']}" if ln.get("qty", 1) != 1 else ""
        price, lp = _rub(ln["price"]), _rub(ln.get("list_price") or ln["price"])
        why = (ln.get("discount") or {}).get("why")
        if (ln.get("options") or {}).get("morning"):
            why = None                    # the title already says «утренний: будни до 16:00»
        lines.append(f"- {ln['title']}{q}: " + (f"~~{lp}~~ **{price}**" if lp != price else f"**{price}**")
                     + (f" ({why})" if why else ""))
    return ("Ваш заказ:\n" + "\n".join(lines) + f"\n\nИтого: **{_rub(order['amount'])}**. Выставить счёт на оплату?")


def _rub(v) -> str:
    s = f"{float(v):,.2f}".replace(",", "\u00a0").replace(".00", "")
    return f"{s}\u00a0₽"           # no-break spaces: «4 300 ₽» never wraps
