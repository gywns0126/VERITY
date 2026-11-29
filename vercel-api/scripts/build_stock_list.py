"""Build the Korean stock search list from KOSPI and KOSDAQ."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory


def build_stock_list(provider, destination):
    stocks = []
    for market, suffix in (("KOSPI", "KS"), ("KOSDAQ", "KQ")):
        tickers = provider.get_market_ticker_list(market=market)
        if not tickers:
            raise ValueError(f"{market}: no tickers returned")
        for ticker in tickers:
            name = provider.get_market_ticker_name(ticker)
            if not name or not name.strip():
                raise ValueError(f"{market}: missing name for {ticker}")
            stocks.append({"ticker": ticker, "name": name, "market": market, "yf": f"{ticker}.{suffix}"})

    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as staging:
        draft = Path(staging) / destination.name
        draft.write_text(json.dumps(stocks, ensure_ascii=False, indent=1), encoding="utf-8")
        if destination.exists():
            draft.chmod(destination.stat().st_mode & 0o777)
        draft.replace(destination)
    return len(stocks)


if __name__ == "__main__":
    from pykrx import stock

    destination = Path(__file__).resolve().parents[1] / "data" / "krx_stocks.json"
    print(f"저장 완료: {build_stock_list(stock, destination)}개 → {destination}")
