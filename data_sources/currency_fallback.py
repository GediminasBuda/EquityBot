"""
currency_fallback.py — Identify trading and reporting currency without `.info`.

yfinance's `Ticker.info` is the usual source of both currencies, but it is
often blocked on Streamlit Cloud. The same facts are available from endpoints
that normally still respond:

  trading currency   → chart API metadata (`yt.history_metadata["currency"]`)
  reporting currency → `currencyCode` in the fundamentals-timeseries API

The two must be looked up separately: they differ for dual-currency companies
(e.g. INFY.NS trades in INR but reports in USD).
"""

from __future__ import annotations
import logging
import time
from typing import Optional

logger = logging.getLogger(__name__)

_TS_URL = (
    "https://query2.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/"
    "timeseries/{t}?symbol={t}&type=annualNetIncome,annualTotalAssets"
    "&period1=1483142400&period2={now}"
)

# Last resort for the trading currency, when the chart API also fails.
# Limited to the exchanges EODHD does not cover.
_SUFFIX_CCY = {
    "T": "JPY", "NS": "INR", "BO": "INR", "SI": "SGD",
    "VS": "EUR", "TL": "EUR", "RG": "EUR",
}

# Yahoo quotes some markets in 1/100 units; market cap is always in the major unit.
_MINOR_TO_MAJOR = {"GBp": "GBP", "GBX": "GBP", "ILA": "ILS", "ZAc": "ZAR", "ZAC": "ZAR"}


def major_currency(ccy: Optional[str]) -> Optional[str]:
    """Map a minor quote unit (GBp, ILA, ZAc) to its currency; others unchanged."""
    return _MINOR_TO_MAJOR.get(ccy, ccy) if ccy else None


def _trading_currency(ticker: str) -> Optional[str]:
    try:
        from .yahoo_chart_fallback import fetch_yahoo_chart_snapshot
        snap = fetch_yahoo_chart_snapshot(ticker)
        if snap and snap.get("currency"):
            return snap["currency"]
    except Exception as e:
        logger.warning(f"[currency] chart lookup failed for {ticker}: {e}")
    if "." in ticker:
        return _SUFFIX_CCY.get(ticker.rsplit(".", 1)[1].upper())
    return None


def _reporting_currency(ticker: str) -> Optional[str]:
    """Statement currency of the most recent annual figure Yahoo holds."""
    try:
        from yfinance.data import YfData
        url = _TS_URL.format(t=ticker, now=int(time.time()))
        data = YfData().get(url=url).json()
        latest = ("", None)
        for block in (data.get("timeseries") or {}).get("result") or []:
            for key, points in block.items():
                if not key.startswith("annual"):
                    continue
                for p in points or []:
                    if p and p.get("currencyCode"):
                        latest = max(latest, (p.get("asOfDate") or "", p["currencyCode"]),
                                     key=lambda x: x[0])
        return latest[1]
    except Exception as e:
        logger.warning(f"[currency] timeseries lookup failed for {ticker}: {e}")
        return None


def fill_missing_currency(company, trading_hint: Optional[str] = None) -> bool:
    """
    Fill company.currency_price (quote) and company.currency (statements) when
    missing. Returns True if anything changed. No network call if both are set.
    """
    if company.currency_price and company.currency:
        return False
    ticker = company.ticker
    if not company.currency_price:
        company.currency_price = trading_hint or _trading_currency(ticker)
    if not company.currency:
        rep = _reporting_currency(ticker)
        if not rep and company.currency_price:
            rep = major_currency(company.currency_price)
            logger.warning(f"[currency] {ticker}: reporting currency not found, "
                           f"assuming trading currency {rep}")
        company.currency = rep
    logger.info(f"[currency] {ticker}: quote={company.currency_price} "
                f"reporting={company.currency}")
    return bool(company.currency_price or company.currency)
