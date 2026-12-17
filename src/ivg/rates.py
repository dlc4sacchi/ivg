"""PLN exchange rates from the Polish central bank (NBP), cached per day."""

from __future__ import annotations

import datetime as dt
import json

from ivg import net
from ivg.paths import cache_dir

# Used only if NBP has never been reachable on this machine.
FALLBACK = {"CNY": (0.6189, "2026-12-11"), "USD": (4.1325, "2026-12-11")}


def _cache_file():
    return cache_dir() / "nbp.json"


def rate(currency: str) -> dict:
    """{'currency', 'pln', 'date', 'source'} for one unit of currency."""
    currency = currency.upper()
    path = _cache_file()
    cache = {}
    if path.is_file():
        try:
            cache = json.loads(path.read_text())
        except ValueError:
            cache = {}
    today = dt.date.today().isoformat()
    entry = cache.get(currency)
    if entry and entry.get("fetched") == today:
        return {"currency": currency, "pln": entry["pln"], "date": entry["date"], "source": "nbp"}
    try:
        status, data = net.get_json(
            f"https://api.nbp.pl/api/exchangerates/rates/a/{currency.lower()}/?format=json",
            timeout=15,
            tries=2,
        )
        if status == 200 and data.get("rates"):
            row = data["rates"][-1]
            entry = {"pln": float(row["mid"]), "date": row["effectiveDate"], "fetched": today}
            cache[currency] = entry
            path.write_text(json.dumps(cache))
            return {"currency": currency, "pln": entry["pln"], "date": entry["date"], "source": "nbp"}
    except (net.NetworkError, KeyError, ValueError, TypeError):
        pass
    if entry:
        return {"currency": currency, "pln": entry["pln"], "date": entry["date"], "source": "nbp-cached"}
    pln, date = FALLBACK[currency]
    return {"currency": currency, "pln": pln, "date": date, "source": "built-in"}


def to_pln(amount: float, currency: str) -> tuple[float, dict]:
    info = rate(currency)
    return amount * info["pln"], info
