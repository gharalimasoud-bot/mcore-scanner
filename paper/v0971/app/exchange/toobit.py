import asyncio
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import time
from math import isfinite
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx


BASE_URL = "https://api.toobit.com"


class ToobitClient:
    def __init__(self):
        self.client = httpx.AsyncClient(
            base_url=BASE_URL,
            timeout=20.0,
            headers={"User-Agent": "M-CORE/2.0"},
        )

        self.rate_limit_lock = asyncio.Lock()
        self.blocked_until = 0.0
        self.next_request_at = 0.0

    def _get_retry_delay(self, response):
        reset_timestamp = response.headers.get(
            "X-Api-Limit-Reset-Timestamp"
        )

        if reset_timestamp:
            try:
                timestamp = float(reset_timestamp)

                if timestamp > 1_000_000_000_000:
                    timestamp /= 1000

                return max(1.0, timestamp - time.time())
            except (TypeError, ValueError):
                pass

        retry_after = response.headers.get("Retry-After")

        if retry_after:
            try:
                return max(1.0, float(retry_after))
            except ValueError:
                try:
                    reset_at = parsedate_to_datetime(retry_after)

                    if reset_at.tzinfo is None:
                        reset_at = reset_at.replace(
                            tzinfo=timezone.utc
                        )

                    return max(
                        1.0,
                        reset_at.timestamp() - time.time(),
                    )
                except (TypeError, ValueError, OverflowError):
                    pass

        return 30.0

    async def _wait_rate_limit(self):
        min_interval = 1.0 / 40.0

        while True:
            async with self.rate_limit_lock:
                now = time.monotonic()

                delay = max(
                    self.blocked_until - now,
                    self.next_request_at - now,
                )

                if delay <= 0:
                    self.next_request_at = now + min_interval
                    return

            await asyncio.sleep(delay)

    async def get(self, path: str, params: dict | None = None):
        await self._wait_rate_limit()

        response = await self.client.get(
            path,
            params=params,
        )

        if response.status_code == 429:
            delay = self._get_retry_delay(response)

            async with self.rate_limit_lock:
                self.blocked_until = max(
                    self.blocked_until,
                    time.monotonic() + delay,
                )

            raise httpx.HTTPStatusError(
                f"Toobit rate limit exceeded. Retry in {delay:.1f}s",
                request=response.request,
                response=response,
            )

        response.raise_for_status()
        return response.json()

    async def server_time(self):
        return await self.get("/api/v1/time")

    async def exchange_info(self):
        return await self.get("/api/v1/exchangeInfo")

    async def futures_prices(self):
        return await self.get("/quote/v1/contract/ticker/price")

    async def klines(
        self,
        symbol: str,
        interval: str = "15m",
        limit: int = 200,
        start_time: int | None = None,
        end_time: int | None = None,
    ):
        params = {
            "symbol": symbol,
            "interval": interval,
            "limit": min(limit, 1000),
        }

        if start_time is not None:
            params["startTime"] = start_time

        if end_time is not None:
            params["endTime"] = end_time

        return await self.get("/quote/v1/klines", params)

    async def close(self):
        await self.client.aclose()


STABLE_BASES = frozenset("""
USDC USDT USDE DAI USDS USDD USD1 FDUSD TUSD BUSD PYUSD USDP GUSD FRXUSD SFRXUSD
LUSD SUSD USDB USDF USDR USDG USDT0 USDC.E USDBC USDE.E SUSDE SDAI SUSDS
USDX USD0 USDY USDM USDSO USDO USDTB USDU USDFI RLUSD CRVUSD GHO MIM
DOLA UST USTC EURC EURT EURS EURI AEUR EUROC IDRT XSGD XUSD USUALUSD
USDJ USDD2 USDDOLD USDZ USDCET USDCB USDQ USDTZ USDCN USDH USAT
""".split())


def stable_base(symbol):
    return str(symbol).upper().partition("-")[0] in STABLE_BASES


def is_crypto_usdt_contract(contract: dict[str, Any]) -> bool:
    categories = {
        str(item).strip().lower()
        for item in contract.get("categories", [])
    }

    excluded_categories = {
        "tradfi", "forex", "rwa",
        "stock", "stocks", "equity", "equities",
        "index", "indices", "etf",
        "metal", "metals", "commodity", "commodities",
    }

    return (
        contract.get("status") == "TRADING"
        and contract.get("quoteAsset") == "USDT"
        and contract.get("marginToken") == "USDT"
        and contract.get("inverse") is False
        and str(contract.get("symbol", "")).endswith("-SWAP-USDT")
        and not contract.get("isRwa", False)
        and not stable_base(contract.get("symbol"))
        and not any(x.replace(" ", "").replace("-", "").replace("_", "") in
                    {"stable", "stablecoin", "stablecoins"} for x in categories)
        and not categories.intersection(excluded_categories)
    )


def filter_crypto_contracts(exchange_data):
    contracts = exchange_data.get("contracts", [])

    return [
        contract
        for contract in contracts
        if is_crypto_usdt_contract(contract)
    ]


def round_exit_price(price, sign, tick):
    if tick is None or not isfinite(price):
        return price
    step = Decimal(tick)
    rounding = ROUND_FLOOR if sign == 1 else ROUND_CEILING
    steps = (Decimal(str(price)) / step).to_integral_value(rounding=rounding)
    return float(steps * step)


def price_tick(contract):
    for rule in contract.get("filters", []):
        if rule.get("filterType") == "PRICE_FILTER":
            try:
                tick = Decimal(str(rule.get("tickSize")))
            except InvalidOperation:
                return None
            if tick.is_finite() and tick > 0:
                return tick
    return None


async def market_snapshot(
    api: ToobitClient | None = None,
    server_time: int | None = None,
):
    owns_api = api is None

    if owns_api:
        api = ToobitClient()

    try:
        if server_time is None:
            server = await api.server_time()
            server_time = int(server["serverTime"])

        exchange = await api.exchange_info()
        prices = await api.futures_prices()

        contracts = filter_crypto_contracts(exchange)

        price_map = {
            item["s"]: float(item["p"])
            for item in prices
            if item.get("s") and item.get("p")
        }

        result = []

        for contract in contracts:
            symbol = contract["symbol"]

            result.append({
                "symbol": symbol,
                "underlying": contract.get("underlying"),
                "price_tick": str(tick) if (tick := price_tick(contract)) else None,
                "price": price_map.get(symbol),
                "status": contract.get("status"),
                "categories": contract.get("categories", []),
            })

        result.sort(key=lambda item: item["symbol"])

        return {
            "server_time": server_time,
            "total_contracts": len(exchange.get("contracts", [])),
            "crypto_usdt_contracts": len(result),
            "priced_contracts": sum(
                item["price"] is not None
                for item in result
            ),
            "contracts": result,
        }

    finally:
        if owns_api:
            await api.close()
