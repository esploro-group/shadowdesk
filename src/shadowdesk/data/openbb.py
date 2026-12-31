"""Read-only historical equity bars through OpenBB's installed providers."""

from __future__ import annotations

from importlib import import_module
from typing import Any

from shadowdesk.models import Bar, parse_ts
from shadowdesk.venue_types import VenueCapabilities, VenueContext


class OpenBBMarketData:
    name = "openbb"
    capabilities = VenueCapabilities(
        "openbb",
        "OpenBB historical equity prices",
        asset_classes=("equity",),
        currency="per symbol",
        calendar="provider-specific",
        extra="openbb",
        docs="https://docs.openbb.co/platform/reference/equity/price/historical/",
        notes="Coverage, intervals, credentials and terms depend on the installed provider.",
    )

    def __init__(self, provider: str | None = None, *, obb: Any = None) -> None:
        self.provider = provider
        if obb is None:
            try:
                obb = import_module("openbb").obb
            except ModuleNotFoundError as exc:
                if exc.name != "openbb":
                    raise
                raise RuntimeError(
                    "OpenBB data needs the openbb extra: uv sync --extra openbb"
                ) from exc
        try:
            self._historical = obb.equity.price.historical
        except AttributeError as exc:
            raise RuntimeError(
                "OpenBB equity history needs the openbb-equity router and a provider "
                "that supports equity.price.historical"
            ) from exc

    @classmethod
    def from_config(cls, ctx: VenueContext) -> OpenBBMarketData:
        provider = ctx.data.get("provider")
        return cls(str(provider) if provider else None)

    def get_bars(self, symbol: str, timeframe: str = "1d", limit: int = 200) -> list[Bar]:
        if limit <= 0:
            return []
        params = {"symbol": symbol}
        if self.provider:
            params["provider"] = self.provider
        if timeframe != "1d":
            params["interval"] = timeframe
        result = self._historical(**params)
        bars = [
            Bar(
                ts=parse_ts(row.date.isoformat()),
                symbol=symbol,
                open=float(row.open),
                high=float(row.high),
                low=float(row.low),
                close=float(row.close),
                volume=float(row.volume or 0),
                source=self.name,
            )
            for row in result.results or ()
        ]
        bars.sort(key=lambda bar: bar.ts)
        return bars[-limit:]

    def get_last_price(self, symbol: str) -> float:
        bars = self.get_bars(symbol, limit=1)
        if not bars:
            raise KeyError(f"no bars for {symbol}")
        return bars[0].close

    def get_holdings(self) -> None:
        return None
