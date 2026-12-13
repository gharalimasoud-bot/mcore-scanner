import asyncio
from collections import Counter

from app.exchange.toobit import (
    ToobitClient,
    is_crypto_usdt_contract,
    filter_crypto_contracts,
)

FORBIDDEN = {
    "tradfi", "forex", "rwa",
    "stock", "stocks", "equity", "equities",
    "index", "indices", "etf",
    "metal", "metals", "commodity", "commodities",
}


async def run():
    api = ToobitClient()

    try:
        print("\n========== TOOBIT MARKET HEALTH CHECK ==========\n")
        print("Fetching live market data...")

        server = await api.server_time()
        exchange = await api.exchange_info()
        prices = await api.futures_prices()

        contracts = exchange.get("contracts", [])

        selected = filter_crypto_contracts(exchange)

        symbols = [
            str(c.get("symbol", ""))
            for c in contracts
        ]

        selected_symbols = [
            str(c.get("symbol", ""))
            for c in selected
        ]

        price_map = {}
        duplicate_price_symbols = []

        for item in prices:
            symbol = item.get("s")
            raw_price = item.get("p")

            if not symbol or raw_price is None:
                continue

            if symbol in price_map:
                duplicate_price_symbols.append(symbol)

            try:
                price_map[symbol] = float(raw_price)
            except (TypeError, ValueError):
                price_map[symbol] = None

        forbidden_passed = [
            c for c in selected
            if (
                c.get("isRwa", False)
                or bool(
                    {
                        str(x).strip().lower()
                        for x in c.get("categories", [])
                    } & FORBIDDEN
                )
            )
        ]

        invalid_selected = [
            c for c in selected
            if not is_crypto_usdt_contract(c)
        ]

        missing_prices = [
            s for s in selected_symbols
            if s not in price_map
        ]

        invalid_prices = [
            s for s in selected_symbols
            if s in price_map
            and (
                price_map[s] is None
                or price_map[s] <= 0
            )
        ]

        duplicate_contracts = [
            s for s, count in Counter(symbols).items()
            if count > 1
        ]

        duplicate_selected = [
            s for s, count in Counter(selected_symbols).items()
            if count > 1
        ]

        category_counts = Counter(
            str(category).strip().lower()
            for c in selected
            for category in c.get("categories", [])
        )

        checks = {
            "exchange_data_available": len(contracts) > 0,
            "selected_contracts_available": len(selected) > 0,
            "no_forbidden_contracts": len(forbidden_passed) == 0,
            "all_selected_pass_filter": len(invalid_selected) == 0,
            "no_duplicate_contracts": len(duplicate_contracts) == 0,
            "no_duplicate_selected": len(duplicate_selected) == 0,
            "no_missing_prices": len(missing_prices) == 0,
            "no_invalid_prices": len(invalid_prices) == 0,
        }

        print("\n--- MARKET SUMMARY ---")
        print("Server time:", server.get("serverTime"))
        print("Total exchange contracts:", len(contracts))
        print("Raw price records:", len(prices))
        print("Selected crypto USDT contracts:", len(selected))
        print("Excluded contracts:", len(contracts) - len(selected))
        print("Selected contracts with prices:",
              len(selected) - len(missing_prices))
        print("Missing prices:", len(missing_prices))
        print("Invalid prices:", len(invalid_prices))

        print("\n--- CATEGORY COUNTS ---")
        for category, count in category_counts.most_common():
            print(f"{category}: {count}")

        print("\n--- DATA ISSUES ---")

        issue_groups = {
            "Forbidden contracts passed": forbidden_passed,
            "Invalid selected contracts": invalid_selected,
            "Duplicate exchange symbols": duplicate_contracts,
            "Duplicate selected symbols": duplicate_selected,
            "Missing price symbols": missing_prices,
            "Invalid price symbols": invalid_prices,
            "Duplicate price symbols": duplicate_price_symbols,
        }

        for label, items in issue_groups.items():
            print(f"\n{label}: {len(items)}")
            for item in items[:10]:
                if isinstance(item, dict):
                    print(" ", item.get("symbol"))
                else:
                    print(" ", item)

        print("\n--- CHECK RESULTS ---")

        for name, passed in checks.items():
            print(f"[{'PASS' if passed else 'FAIL'}] {name}")

        all_passed = all(checks.values())

        print("\n==============================================")
        print("FINAL RESULT:",
              "ALL CHECKS PASSED" if all_passed else "ISSUES FOUND")
        print("==============================================\n")

    finally:
        await api.close()


if __name__ == "__main__":
    asyncio.run(run())
