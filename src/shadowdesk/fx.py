"""Currencies: report a multi-venue book in one base currency, with recorded rates.

Every price is in its symbol's own currency (INR for NSE, USD for US stocks,
USDT for most crypto pairs). The desk converts to its base currency with an
:class:`FxSource`; the rates used are recorded on every ``mark`` and ``fill``
journal record, so a report can be checked later.

Sources are pluggable. v0.1 ships :class:`StaticFx`: fixed rates, optionally
dated (the latest rate on or before a date is used), from YAML. The bundled
fixture is illustrative, not real rates. Write your own source by
implementing ``rate(base, quote, at)``.
"""

from __future__ import annotations

import csv
import math
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol

import yaml

from shadowdesk.models import parse_ts

#: Treated as the same unit, unless a source gives an explicit rate.
PEGGED = {("USDT", "USD"): 1.0, ("USDC", "USD"): 1.0}


class FxError(LookupError):
    pass


class FxSource(Protocol):
    def rate(self, ccy: str, base: str, at: datetime) -> float:
        """How many ``base`` units one ``ccy`` unit is worth at ``at``."""
        ...


class StaticFx:
    """Rates from a mapping like ``{"USDINR": 83.2}`` (one USD = 83.2 INR).

    ``series`` gives dated rates: ``{"USDINR": {"2024-01-01": 83.2, ...}}``.
    """

    def __init__(
        self,
        rates: dict[str, float] | None = None,
        series: dict[str, dict[str, float]] | None = None,
        source: str = "static",
    ) -> None:
        self.rates = {k.upper(): float(v) for k, v in (rates or {}).items()}
        self.series = {
            k.upper(): sorted((date.fromisoformat(str(d)), float(v)) for d, v in s.items())
            for k, s in (series or {}).items()
        }
        self.source = source

    @classmethod
    def load(cls, path: str | Path) -> StaticFx:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        return cls(raw.get("rates"), raw.get("series"), str(raw.get("source", Path(path).name)))

    @classmethod
    def load_csv(cls, path: str | Path) -> StaticFx:
        """Load dated FX rates from a CSV with columns ``date,pair,rate``."""
        p = Path(path)
        series: dict[str, dict[str, float]] = {}
        idx: dict[str, int] | None = None
        header_len = 0
        with p.open(encoding="utf-8-sig", newline="") as f:
            for lineno, row in enumerate(csv.reader(f), start=1):
                if not row or all(not cell.strip() for cell in row):
                    continue
                if idx is None:
                    cols = [cell.strip().lower() for cell in row]
                    if len(set(cols)) != len(cols):
                        raise ValueError(f"{p}:{lineno}: duplicate columns in header: {cols}")
                    missing = [c for c in ("date", "pair", "rate") if c not in cols]
                    if missing:
                        raise ValueError(f"{p}:{lineno}: missing columns {missing}")
                    idx = {col: pos for pos, col in enumerate(cols)}
                    header_len = len(cols)
                    continue
                if len(row) != header_len:
                    raise ValueError(f"{p}:{lineno}: expected {header_len} columns, got {len(row)}")
                raw_date = row[idx["date"]].strip()
                raw_pair = row[idx["pair"]].strip()
                raw_rate = row[idx["rate"]].strip()
                try:
                    day = date.fromisoformat(raw_date)
                except ValueError as exc:
                    raise ValueError(f"{p}:{lineno}: invalid date {raw_date!r}") from exc
                pair = raw_pair.upper()
                if not pair or not pair.isalnum():
                    raise ValueError(f"{p}:{lineno}: invalid currency pair {raw_pair!r}")
                try:
                    rate_val = float(raw_rate)
                except ValueError as exc:
                    raise ValueError(f"{p}:{lineno}: invalid rate {raw_rate!r}") from exc
                if not math.isfinite(rate_val) or rate_val <= 0:
                    raise ValueError(f"{p}:{lineno}: rate must be finite and > 0, got {raw_rate!r}")
                day_key = day.isoformat()
                pair_series = series.setdefault(pair, {})
                if day_key in pair_series:
                    raise ValueError(f"{p}:{lineno}: duplicate currency pair {pair} on {day_key}")
                pair_series[day_key] = rate_val
        if idx is None:
            raise ValueError(f"{p}:1: empty FX CSV file")
        return cls(series=series, source=p.name)

    def _pair(self, pair: str, at: datetime) -> float | None:
        if pair in self.series:
            day = at.date()
            best = None
            for d, v in self.series[pair]:
                if d <= day:
                    best = v
            if best is not None:
                return best
        return self.rates.get(pair)

    def rate(self, ccy: str, base: str, at: datetime) -> float:
        ccy, base = ccy.upper(), base.upper()
        if ccy == base:
            return 1.0
        direct = self._pair(ccy + base, at)
        if direct:
            return direct
        inverse = self._pair(base + ccy, at)
        if inverse:
            return 1.0 / inverse
        for (a, b), v in PEGGED.items():
            if ccy == a and base == b:
                return v
            if ccy == b and base == a:
                return 1.0 / v
            if ccy == a:
                try:
                    return v * self.rate(b, base, at)
                except FxError:
                    pass
            if base == a:
                try:
                    return self.rate(ccy, b, at) / v
                except FxError:
                    pass
        # Cross through USD.
        if "USD" not in (ccy, base):
            inv1 = self._pair("USD" + ccy, at)
            to_usd = self._pair(ccy + "USD", at) or (1.0 / inv1 if inv1 else None)
            inv2 = self._pair(base + "USD", at)
            usd_to = self._pair("USD" + base, at) or (1.0 / inv2 if inv2 else None)
            if to_usd and usd_to:
                return to_usd * usd_to
        raise FxError(f"no FX rate for {ccy}->{base} on {at.date()}")


class Converter:
    """Converts symbol prices to the desk's base currency, remembering the rates used."""

    def __init__(self, base: str, source: FxSource, currency_of: dict[str, str]) -> None:
        self.base = base.upper()
        self.source = source
        self.currency_of = {s: c.upper() for s, c in currency_of.items()}

    def rate_for(self, symbol: str, at: datetime) -> float:
        return self.source.rate(self.currency_of.get(symbol, self.base), self.base, at)

    def rates(self, symbols: list[str], at: datetime) -> dict[str, float]:
        return {s: self.rate_for(s, at) for s in symbols}

    def to_base(
        self, prices: dict[str, float], at: datetime
    ) -> tuple[dict[str, float], dict[str, float]]:
        rates = self.rates(sorted(prices), at)
        return {s: p * rates[s] for s, p in prices.items()}, rates


def build_fx(raw: dict[str, Any] | None, resolve: Any) -> FxSource:
    raw = raw or {}
    if raw.get("path"):
        path = Path(resolve(raw["path"]))
        fmt = str(raw.get("format") or "").strip().lower()
        if fmt == "csv" or (not fmt and path.suffix.lower() == ".csv"):
            return StaticFx.load_csv(path)
        if fmt in ("", "yaml", "yml"):
            return StaticFx.load(path)
        raise ValueError(f"unsupported fx format {raw['format']!r}")
    return StaticFx(raw.get("rates"), raw.get("series"))


def at_ts(ts: str | datetime) -> datetime:
    return parse_ts(ts)
