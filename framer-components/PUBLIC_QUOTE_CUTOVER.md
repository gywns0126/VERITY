# Domestic public quote cutover

Scope: visitor-facing home, market and stock reports. Keep the US TradingView widget, signed-in Nest calculations, ingestion, source files, raw endpoints, filings and research data unchanged. This UI change does not change downstream data rights or remove existing raw URLs.

Repo patch: Home overview, Market Board, Live Chart, Stock Report and Stock Change Center. In Framer port the exact hunks onto the current editor sources. Do not overwrite an entire editor file with the repo version if its published version diverged.

**Also update the shared Framer `PublicMarketTicker` before publishing.** It appears in the current home / market / stock bundles but has no matching source in this checkout. Its current runtime reads the macro snapshot and includes `kospi` and `kosdaq` cells. Make those two rows link-only, before rendering value, change, chart or animation, with the permanent links below; don't remove S&P 500, Nasdaq, FX or gold, or change the rest of its animations. Use the current editor source, not the public minified script. If the source is missing or the edit can't be saved, keep the launch status partial, not complete.

- Samsung Electronics: https://stock.naver.com/domestic/stock/005930/price
- KOSPI: https://stock.naver.com/domestic/index/KOSPI/price
- KOSDAQ: https://stock.naver.com/domestic/index/KOSDAQ/price

Acceptance on the published domain, signed out, desktop and narrow: verify /, /market, /stock?q=005930, a domestic ETF and /stock?q=AAPL. The two Korean index links and Samsung stock link open the matching pages; no numeric Korean index tiles or ticker values, stock price chart or quote-change row; published US widget still loads. Reported fundamentals, filings and source links remain. Confirm the stock chart component stops requesting domestic quote histories; other endpoints and holdings are not part of this change. Check the actual Framer published bundles and visited UI, not only the branch.
