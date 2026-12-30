"""Simple word search in the language of the person, and the check for secrets."""

import re
import unicodedata

from .languages import Language, current


def plain(text: str) -> str:
    """Lower case, without accents, one character for each original character."""
    out = []
    for c in text:
        base = unicodedata.normalize("NFD", c)[0].lower()
        out.append(base if len(base) == 1 else c)
    return "".join(out)


def stems(texts: list[str], limit: int = 24, language: Language | None = None) -> list[str]:
    """Useful words, without their ending: "filters" and "filter" both become "filter"."""
    language = language or current.get()
    seen: dict[str, None] = {}
    for word in re.findall(r"[^\W_]{2,}", plain(" ".join(texts))):
        if word in language.empty_words:
            continue
        if len(word) >= 5 and not word[-1].isdigit():
            word = language.ending.sub("", word)
        seen.setdefault(word)
    return list(seen)[:limit]


def fulltext_query(words: list[str]) -> str:
    """Only letters and digits: no FULLTEXT operator can come from the text."""
    return " ".join(w + "*" if len(w) >= 3 else w for w in words)


def _present(stem: str, words: list[str]) -> bool:
    return any(w.startswith(stem) if len(stem) >= 3 else w == stem for w in words)


def score(words: list[str], weights: list[tuple[str, float]]) -> float:
    fields = [(re.findall(r"[^\W_]+", plain(t or "")), weight) for t, weight in weights]
    return sum(max((weight for found, weight in fields if _present(w, found)), default=0) for w in words)


def excerpt(text: str, words: list[str], length: int = 300) -> str:
    flat = plain(text)
    places = [m.start() for w in words if (m := re.search(r"(?<![^\W_])" + re.escape(w), flat))]
    start = max(0, min(places, default=0) - 60)
    piece = " ".join(text[start : start + length].split())
    return ("… " if start else "") + piece + (" …" if start + length < len(text) else "")


# The names of secrets and what can follow them, in every language we know: whoever writes, a password is a password.
_NAMES = (
    r"(?:password|passwd|passphrase|passcode|pwd|parola d.ordine|"
    r"codic[ei] (?:segret[oi]|(?:di |del |dell.|della )?"
    r"(?:allarme|antifurto|sblocco|accesso|cassaforte|bancomat|carta))|"
    r"(?:secret|alarm|access|unlock|safe|door|gate|card|entry) code|code (?:of|for|to) (?:the )?(?:alarm|safe|door|gate|card)|"
    # Only of something that locks: "combination boiler" and "combination oven" are appliances.
    r"combinazione (?:di |del |dell.|della )(?:cassaforte|lucchetto|serratura|porta|cancello|armadietto|valigia)|"
    r"combination (?:of|for|to) (?:the |my |our )?(?:safe|lock|padlock|door|gate|locker|suitcase)|"
    r"(?:safe|lock|padlock|locker|suitcase) combination|cvv|cvc|puk)"
)
_SECRETS = [
    # "wifi password: orange", "the password is orange", but not "the password is in the drawer".
    re.compile(
        r"\b" + _NAMES + r"\b[^\n.;:=]{0,40}?(?:[:=]|\s(?:e|sono|is|are)['’]?\s)\s*"
        r"(?!(?:nel|nell|nella|nello|in|sul|sulla|sotto|dentro|dietro|presso|scritt\w|custodit\w|conservat\w|"
        r"salvat\w|stat\w|da|di|del|della|cambiat\w|scadut\w|sbagliat\w|un|una|la|il|quella|quello|obbligatori\w|"
        r"on|under|inside|behind|at|with|kept|written|stored|saved|from|of|a|an|the|that|this|to|not|changed|expired|wrong|"
        r"required|needed|mandatory)\b)"
        r"[^\s,;]{3,}"
    ),
    # "alarm code 4821", "wifi password Orange2024"
    re.compile(r"\b" + _NAMES + r"\b(?: (?!ogni|entro|dopo|ultim|every|within|after|last|by)[a-z]+){0,3} [^\s,;]*\d[^\s,;]{2,}"),
    # "combination: 12-34-56"
    re.compile(r"\bcombina(?:tion|zione)\b(?: (?:is|e['’]?))?[\s:=]*\d(?:[ -]?\d){3,}"),
    re.compile(r"\bpin\b[^\n.;\d]{0,40}\b\d{4,8}\b"),
    re.compile(r"-----begin [a-z ]*private key"),
    re.compile(r"\b(?:sk-[a-z0-9_-]{16,}|gh[pousr]_[a-z0-9]{20,}|akia[0-9a-z]{16}|eyj[a-z0-9_-]{10,}\.[a-z0-9_-]{10,}\.)"),
]


def _payment_card(text: str) -> bool:
    for found in re.finditer(r"(?<!\d)[3-6]\d{3}[ -]?\d{4}[ -]?\d{4}[ -]?\d{1,4}(?!\d)", text):
        digits = [int(c) for c in found.group() if c.isdigit()][::-1]
        if sum(c if i % 2 == 0 else sum(divmod(2 * c, 10)) for i, c in enumerate(digits)) % 10 == 0:
            return True
    return False


def contains_secret(text: str) -> bool:
    flat = plain(text)
    return any(r.search(flat) for r in _SECRETS) or _payment_card(flat)
