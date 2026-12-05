"""Plain orders and catalog questions answered by code, without the LLM.

«хочу утренний абонемент на 3 занятия и пробное» → cart in milliseconds. Typos, number words («двадцать»), word
forms and «2 абонемента на 5 занятий» are understood; «какие есть абонементы?», «хочу абонемент» and «абонемент
на 8» get a catalog reply or a clarifying question from the catalog.

Deterministic and conservative: it answers only when EVERY word of the message is a catalog word, a number, the
morning option or a harmless filler. Anything else (a price offer, «или», «без», «ещё», a refund, a subscription,
an unknown word) returns None and the model handles the turn. Amounts are never computed here: Commerce/pricing
prices the cart; this module only maps words to SKUs."""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

_WORD = re.compile(r"[a-zа-яё0-9]+(?:-[a-zа-яё0-9]+)*", re.I)
_NUM = {"один": 1, "одну": 1, "одно": 1, "одна": 1, "два": 2, "две": 2, "пару": 2, "три": 3, "четыре": 4, "пять": 5,
        "шесть": 6, "семь": 7, "восемь": 8, "девять": 9, "десять": 10, "пятнадцать": 15, "двадцать": 20,
        "тридцать": 30}
# words that may surround a plain order: exact short words, and prefixes of longer ones («хочу», «хотелось бы»)
_SHORT = {"бы", "и", "на", "в", "с", "у", "раз", "шт", "мне", "нам", "для", "меня", "мой", "мое", "утро", "день", "счет"}
_LONG = ("хоч", "хотел", "возьм", "бер", "нуж", "купит", "куплю", "оформ", "запиш", "запис", "давайте", "дайте",
         "пожалуйста", "плиз", "сегодня", "здравствуйте", "привет", "добр", "вечер", "штук", "выстав", "пришлит",
         "ссылк", "оплат", "сразу", "тогда", "мож", "себя", "подскажите")


def _is_filler(t: str) -> bool:
    return t in _SHORT or t.startswith(_LONG)


_PRICE_Q = ("сколько", "стоит", "стоят", "цена", "почем", "стоимость")
_BDAY = ("рожд", "др")
_REJECT = re.compile(r"дешев|дорог|подпис|возвр|верн|статус|оплатил|email|@|почт|\bили\b|\bесли\b|\bбез\b|"
                     r"\bкроме\b|\bвместо\b|\bещё\b|\bеще\b|\bне\b|\bнет\b|\bно\b|\bа\b|сравн|\bчем\b|какой|какая|"
                     r"\bчто\b.*\bлучше\b|расскаж|посовет|подбер|\bруб|₽|\bза\s+\d|болит|спин", re.I)
_CATALOG_Q = re.compile(r"^\W*(?:здравствуйте\W+|привет\W+)?(?:а\s+)?(?:какие|что)\s+(?:у\s+вас\s+)?(?:есть|имеется|предлагаете)"
                        r"|прайс|каталог|что\s+у\s+вас\s+есть|какие\s+(?:у\s+вас\s+)?(?:есть\s+)?(?:абонементы|курсы|услуги)", re.I)
_MORNING = re.compile(r"утрен", re.I)


@dataclass
class Understood:
    kind: str                                   # "cart" | "clarify" | "catalog"
    items: list[dict] = field(default_factory=list)
    note: str = ""                              # printed under the cart (e.g. birthday: checked by the studio's records)
    asked: int | None = None                    # a pass size the studio does not sell («абонемент на 8»)


def _stem(w: str) -> str:
    w = w.lower().replace("ё", "е")
    return w if len(w) <= 4 or w.isdigit() else w[: max(4, len(w) - 2)]


def _tokens(text: str) -> list[str]:
    return [m.group(0).lower().replace("ё", "е") for m in _WORD.finditer(text)]


def _vocab(cfg) -> list[str]:
    v = {"абонемент", "абонемента", "абонементы", "абонементов", "занятие", "занятия", "занятий", "пробное", "пробный",
         "пробного", "утренний", "утреннего", "утренние"}
    for it in cfg.catalog:
        for a in it.aliases:
            v.update(t for t in _tokens(a) if len(t) >= 6 and not t.isdigit())
    return sorted(v)


def _normalize(toks: list[str], cfg) -> list[str]:
    """Number words → digits; a single typo in a long catalog word → the catalog word."""
    out, vocab = [], _vocab(cfg)
    for t in toks:
        if t in _NUM:
            out.append(str(_NUM[t])); continue
        if t.isdigit() or len(t) < 7 or t in vocab or _is_filler(t):
            out.append(t); continue
        m = difflib.get_close_matches(t, vocab, n=1, cutoff=0.86)
        out.append(m[0] if m else t)
    return out


def _count_map(cfg) -> dict[int, object]:
    """«Абонемент на 3 занятия» → 3: the pass sizes the studio actually sells."""
    out = {}
    for it in cfg.catalog:
        m = re.search(r"абонемент на (\d+) заняти", it.title.lower())
        if m:
            out[int(m.group(1))] = it
    return out


def _aliases(cfg) -> list[tuple[list[str], object]]:
    al = []
    for it in cfg.catalog:
        if not it.aliases or it.title.lower().startswith("подписка"):
            continue
        for a in (*it.aliases, it.sku):
            raw = _tokens(a)
            if raw and not all(_is_filler(x) or x.startswith("абонем") for x in raw):   # «абонемент» alone says nothing
                al.append(([_stem(t) for t in raw], it))
    al.sort(key=lambda x: -len(x[0]))          # «seo pro» beats «seo»
    return al


def understand(text: str, cfg) -> Understood | None:
    """A plain order / catalog question, or None (free-form: the model handles it)."""
    if not text or len(text) > 200 or _REJECT.search(text):
        return None
    if re.search(r"скидк", text, re.I) and not re.search(r"рожд", text, re.I):
        return None                               # bargaining belongs to negotiate_price (a model + policy turn)
    if _CATALOG_Q.search(text) and not any(c.isdigit() for c in text):
        return Understood("catalog")
    toks = _normalize(_tokens(text), cfg)
    if not toks:
        return None
    stems = [_stem(t) for t in toks]
    used = [False] * len(toks)
    found: list[tuple[int, object]] = []          # (index of the first word, catalog item)
    counts, unknown, generic, generic_course = _count_map(cfg), None, False, False
    for i, t in enumerate(toks):                  # «абонемент [на] N [занятий]»
        if used[i] or not t.startswith("абонем"):
            continue
        j = i + 1 + (1 if i + 1 < len(toks) and toks[i + 1] == "на" else 0)
        if j < len(toks) and toks[j].isdigit() and not used[j]:
            n = int(toks[j]); end = j + (1 if j + 1 < len(toks) and stems[j + 1].startswith("занят") else 0)
            used[i:end + 1] = [True] * (end + 1 - i)
            if n in counts:
                found.append((i, counts[n]))
            else:
                unknown = n
    for i, t in enumerate(toks):                  # «N занятий»
        if not used[i] and t.isdigit() and i + 1 < len(toks) and stems[i + 1].startswith("занят"):
            n = int(t); used[i] = used[i + 1] = True
            if n in counts:
                found.append((i, counts[n]))
            else:
                unknown = n
    for st, it in _aliases(cfg):                  # «пробное», «seo pro»…
        n = len(st)
        for i in range(len(toks) - n + 1):
            if not any(used[i:i + n]) and stems[i:i + n] == st:
                found.append((i, it)); used[i:i + n] = [True] * n
    for i, t in enumerate(toks):                  # a bare «абонемент» / «курс»: which one?
        if not used[i] and t.startswith("абонем"):
            used[i] = generic = True
        elif not used[i] and t.startswith("курс"):
            used[i] = generic_course = True       # harmless next to a named course, a question without one
    note, morning, price_q = "", False, False
    qty_at: dict[int, int] = {}
    for pos, _it in found:                        # «2 абонемента», «два пробных»: a free number right before the item
        if pos > 0 and toks[pos - 1].isdigit() and not used[pos - 1]:
            qty_at[pos] = int(toks[pos - 1]); used[pos - 1] = True
    for i, t in enumerate(toks):
        if used[i]:
            continue
        if _MORNING.match(t):
            morning = used[i] = True
        elif t.startswith("скидк"):
            used[i] = True                        # «…у меня день рождения, дайте скидку»: the claim is noted, not applied
        elif t.startswith(_BDAY):
            note, used[i] = "birthday", True
        elif t in _PRICE_Q:
            price_q = used[i] = True
        elif t.startswith("занят") or not _is_filler(t):
            if t.startswith("занят"):
                continue                          # a leftover «занятие» next to a recognised item is harmless
            return None                           # an unknown word: free-form, let the model read it
    if not found and not unknown and not generic and not generic_course:
        return None
    if unknown or generic or not found:
        return Understood("clarify", asked=unknown)
    if sum(1 for _p, it in found if it in counts.values()) > 1:
        return None                               # two pass sizes in one message: a choice or two passes? ask the model
    morning_rule = next((r for r in (cfg.section("promotions") or {}).get("rules") or []
                         if r.get("kind") == "option" and r.get("option") == "morning"), None)
    items, seen = [], set()
    for pos, it in sorted(found, key=lambda f: f[0]):
        if it.sku in seen:
            return None                           # the same thing twice: ambiguous wording
        seen.add(it.sku)
        q = qty_at.get(pos, 1)
        if q < 1 or q > it.max_qty:
            return None
        d = {"sku": it.sku, "qty": q}
        if morning and morning_rule and it.sku in morning_rule.get("skus", []):
            d["morning"] = True
        items.append(d)
    if morning and not any(i.get("morning") for i in items):
        return None                               # «утренний» on something without a morning option
    return Understood("cart", items, note)


def mentioned_skus(text: str, cfg) -> set[str]:
    """Catalog items a message names (aliases and word forms), e.g. «верните деньги за курс SEO» → {course-seo}."""
    toks = _normalize(_tokens(text), cfg)
    stems, out = [_stem(t) for t in toks], set()
    for st, it in _aliases(cfg):
        n = len(st)
        if any(stems[i:i + n] == st for i in range(len(toks) - n + 1)):
            out.add(it.sku)
    return out


def parse(text: str, cfg) -> list[dict] | None:
    """Items for create_checkout, or None if this is not a plain, unambiguous catalog order."""
    u = understand(text, cfg)
    return u.items if u and u.kind == "cart" else None


def catalog_reply(cfg, hidden: set[str] | frozenset = frozenset(), asked: int | None = None) -> str:
    """The catalog as the business sells it (prices from its config), plus a question that moves the order on."""
    rows = [f"- {it.title}: **{_rub(it.price)}**" for it in cfg.catalog
            if it.sku not in hidden and not it.title.lower().startswith("подписка")]
    head = f"Абонемента на {asked} занятий у нас нет. Вот что есть:" if asked else "Вот что есть:"
    return head + "\n" + "\n".join(rows) + "\n\nЧто выбрать? Напишите название и количество — соберу заказ."


NOTES = {"birthday": "Скидку ко дню рождения студия применяет по анкете клиента, а не по словам в чате: "
                     "что положено по записям студии, уже в итоге."}


def cart_reply(order: dict, note: str = "") -> str:
    lines = []
    for ln in order.get("cart", []):
        q = f" × {ln['qty']}" if ln.get("qty", 1) != 1 else ""
        price, lp = _rub(ln["price"]), _rub(ln.get("list_price") or ln["price"])
        why = (ln.get("discount") or {}).get("why")
        if (ln.get("options") or {}).get("morning"):
            why = None                    # the title already says «утренний: будни до 16:00»
        lines.append(f"- {ln['title']}{q}: " + (f"~~{lp}~~ **{price}**" if lp != price else f"**{price}**")
                     + (f" ({why})" if why else ""))
    return (("Ваш заказ:\n") + "\n".join(lines) + f"\n\nИтого: **{_rub(order['amount'])}**. Выставить счёт на оплату?"
            + (f"\n\n{NOTES[note]}" if note in NOTES else ""))


def _rub(v) -> str:
    s = f"{float(v):,.2f}".replace(",", "\u00a0").replace(".00", "")
    return f"{s}\u00a0₽"           # no-break spaces: «4 300 ₽» never wraps
