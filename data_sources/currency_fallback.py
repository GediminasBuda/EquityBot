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


# ── Exchange-rate conversion for dual-currency companies ─────────────────────

_FX_TTL = 3600
_fx_cache: dict = {}   # (base, quote) → (timestamp, spot, {year: rate})


def is_dual_currency(company) -> bool:
    """True when the share price and the statements use different currencies."""
    stmt = major_currency(getattr(company, "currency_financials", None) or company.currency)
    quote = major_currency(company.currency_price)
    return bool(stmt and quote and stmt.upper() != quote.upper())


def _fx_history(pair: str):
    """(spot, {year: last monthly close}) for a Yahoo pair such as INRUSD=X."""
    spot, by_year = None, {}
    try:
        import yfinance as yf
        hist = yf.Ticker(pair).history(period="max", interval="1mo")
        if hist is not None and not hist.empty:
            closes = hist["Close"].dropna()
            closes = closes[closes > 0]
            for ts, v in closes.items():
                by_year[ts.year] = float(v)
            if len(closes):
                spot = float(closes.iloc[-1])
    except Exception as e:
        logger.warning(f"[fx] history failed for {pair}: {e}")
    if spot is None:
        try:
            from .yahoo_chart_fallback import fetch_yahoo_chart_snapshot
            snap = fetch_yahoo_chart_snapshot(pair)
            if snap and snap.get("price"):
                spot = snap["price"]
        except Exception as e:
            logger.warning(f"[fx] chart failed for {pair}: {e}")
    return spot, by_year


def get_fx_rates(base: str, quote: str):
    """
    Units of `quote` per 1 `base`: (spot, {calendar year: year-end rate}).
    (None, {}) when unavailable — callers must then show n/a, not guess.
    """
    key = (base, quote)
    hit = _fx_cache.get(key)
    if hit and time.time() - hit[0] < _FX_TTL:
        return hit[1], hit[2]
    spot, by_year = _fx_history(f"{base}{quote}=X")
    # Yahoo rounds quotes, so a tiny rate (KRW, IDR → USD) is only good to a few
    # digits; the inverse pair is precise. Also covers pairs listed one way only.
    if spot is None or spot < 0.05:
        inv, inv_years = _fx_history(f"{quote}{base}=X")
        if inv:
            spot = 1 / inv
            by_year = {y: 1 / r for y, r in inv_years.items()} or by_year
    if spot:
        _fx_cache[key] = (time.time(), spot, by_year)
    return spot, by_year


def convert_market_data(company) -> bool:
    """
    For dual-currency companies, restate every ratio that combines market data
    with statement data in the REPORTING currency. No-op for all others.

    Stays in the trading currency: current_price, market_cap, enterprise_value
    and AnnualFinancials.price_year_end. Goes to the reporting currency:
    AnnualFinancials.market_cap / enterprise_value and
    company.enterprise_value_financials_ccy. Historical years use that year's
    own exchange rate. Everything is recomputed from unconverted inputs, so it
    is safe to call more than once. Without a rate the mixed figures are
    blanked rather than shown wrong.
    """
    if not is_dual_currency(company):
        return False
    stmt = major_currency(company.currency_financials or company.currency)
    quote = major_currency(company.currency_price)
    company.currency_financials = stmt
    spot, by_year = get_fx_rates(quote, stmt)
    company.fx_rate_price_to_financials = spot
    if spot is None:
        logger.warning(f"[fx] {company.ticker}: no {quote}/{stmt} rate — "
                       f"price-based ratios set to n/a")

    # ── Annual history ────────────────────────────────────────────────────
    for year, af in company.annual_financials.items():
        for f in ("market_cap", "enterprise_value", "pe_ratio",
                  "ev_ebit", "ev_ebitda", "ev_sales", "fcf_yield"):
            setattr(af, f, None)
        rate = by_year.get(year) or spot
        price = af.price_year_end
        if rate is None:
            # calculate_derived() would otherwise rebuild a mixed P/E from it.
            af.price_year_end = None
            continue
        if not price:
            continue
        shares = af.shares_outstanding or company.shares_outstanding
        if shares:
            af.market_cap = price * rate * shares
        if af.eps_diluted and af.eps_diluted > 0:
            af.pe_ratio = price * rate / af.eps_diluted
        af.price_year_end = None      # keep the raw price out of the P/E fallback
        af.calculate_derived()
        af.price_year_end = price
        if af.div_yield is None and af.dividends_per_share:
            af.div_yield = af.dividends_per_share / price

    # ── Current figures ───────────────────────────────────────────────────
    la = company.latest_annual()
    mc = company.market_cap * spot if company.market_cap and spot else None
    nd = company.net_debt if company.net_debt is not None else (la.net_debt if la else None)
    ev = mc + nd if mc is not None and nd is not None else None
    company.enterprise_value_financials_ccy = ev
    company.enterprise_value = ev / spot if ev is not None else None

    def _ratio(num, ttm_field, annual_field):
        den = getattr(company, ttm_field, None) or (getattr(la, annual_field, None) if la else None)
        return num / den if num and num > 0 and den and den > 0 else None

    company.ev_ebit = _ratio(ev, "ttm_ebit", "ebit")
    company.ev_ebitda = _ratio(ev, "ttm_ebitda", "ebitda")
    company.ev_sales = _ratio(ev, "ttm_revenue", "revenue")
    company.price_to_sales = _ratio(mc, "ttm_revenue", "revenue")
    if company.pe_ratio is None:
        company.pe_ratio = _ratio(mc, "ttm_net_income", "net_income")
    fcf = company.ttm_fcf if company.ttm_fcf is not None else (la.fcf if la else None)
    company.fcf_yield = fcf / mc if fcf is not None and mc else None
    return True
