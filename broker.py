"""Thin wrapper over the Alpaca trading API. Honors config.DRY_RUN."""
import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from alpaca.trading.client import TradingClient
from alpaca.trading.enums import AssetClass, AssetStatus, OrderSide, QueryOrderStatus, TimeInForce
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockLatestQuoteRequest, StockLatestTradeRequest
from alpaca.trading.requests import GetAssetsRequest, GetCalendarRequest, GetOrdersRequest, LimitOrderRequest, MarketOrderRequest

import config

log = logging.getLogger(__name__)
_client = TradingClient(config.API_KEY, config.SECRET_KEY, paper=config.PAPER)
_data = StockHistoricalDataClient(config.API_KEY, config.SECRET_KEY)


def account():
    return _client.get_account()


def clock():
    return _client.get_clock()


STRANDED = {"SLP": "2026-10-07"}   # 2026-11-12: a held asset that stopped trading -> the first session Alpaca's daily history values
                                   # it at zero. SLP was taken private at $18.50 a share in cash (closed 2026-10-06); the paper account
                                   # never turned the 4,021 shares into cash, so the live equity counts $74,395 and the history does
                                   # not: the 10-07 session shows -8.78% against SOXX -1.12%. If Alpaca ever pays the cash, the
                                   # history steps back up on that day and the entry needs that day as its end


def stranded_held():
    """{symbol: dollars} of the STRANDED assets still held (shares x the last price)."""
    return {p.symbol: float(p.qty) * float(p.lastday_price) for p in _client.get_all_positions() if p.symbol in STRANDED}


def realized_vol(days=20):
    """Annualised std of the account's last `days` daily equity returns (portfolio history),
    or None when fewer days exist (a new account) or the request fails. Feeds config.VOL_TARGET.
    2026-11-12 (user: fix it): the history leaves a STRANDED holding out, so the returns stood on a base $74k too small and
    the vol target read about 9% too much vol; the holding's dollars are added back from its session on. When the positions
    cannot be read, the history is used as Alpaca reports it (the number before this change)."""
    from zoneinfo import ZoneInfo
    from alpaca.trading.requests import GetPortfolioHistoryRequest
    try:
        hist = _client.get_portfolio_history(GetPortfolioHistoryRequest(period="3M", timeframe="1D"))
        rows = [(t, float(v)) for t, v in zip(hist.timestamp or [], hist.equity or []) if v and float(v) > 0]
    except Exception as exc:
        log.warning("portfolio history: %s", exc)
        return None
    try:
        held = stranded_held()
    except Exception as exc:
        log.warning("stranded holdings: %s (realised vol from the history as Alpaca reports it)", exc)
        held = {}
    ny = ZoneInfo("America/New_York")
    eq = [v + sum(usd for s, usd in held.items() if datetime.fromtimestamp(t, ny).date().isoformat() >= STRANDED[s]) for t, v in rows]
    rets = [b / a - 1 for a, b in zip(eq[:-1], eq[1:])][-days:]
    if len(rets) < days:
        return None
    mean = sum(rets) / len(rets)
    return (sum((r - mean) ** 2 for r in rets) / len(rets)) ** 0.5 * 252 ** 0.5


def is_market_open():
    return _client.get_clock().is_open


def positions():
    """{symbol: Position} for everything currently held (stocks and crypto)."""
    return {p.symbol: p for p in _client.get_all_positions()}


def tradable(symbols):
    """Subset of symbols that Alpaca lists as active, tradable, fractionable US equities."""
    # The raw rows, not get_all_assets: the SDK checks every asset's exchange against a fixed enum and one unknown value
    # fails the whole list. From 2026-10-20 Alpaca's list carries "TXSE" (23 assets on 11-18), universe.refresh raised on
    # every cycle and the universe sat on its 10-19 cache for a month (found 2026-11-18)
    rows = _client.get("/assets", GetAssetsRequest(status=AssetStatus.ACTIVE, asset_class=AssetClass.US_EQUITY).to_request_fields())
    ok = {a["symbol"] for a in rows if a.get("tradable") and a.get("fractionable")}
    return [s for s in symbols if s in ok]


def _dry(dry_run):
    return config.DRY_RUN if dry_run is None else dry_run


def quote(symbol):
    """(bid, ask, spread_bps) from the free IEX feed; (None, None, None) if unavailable."""
    try:
        q = _data.get_stock_latest_quote(StockLatestQuoteRequest(symbol_or_symbols=symbol))[symbol]
        bid, ask = float(q.bid_price or 0), float(q.ask_price or 0)
        age = (datetime.now(timezone.utc) - q.timestamp).total_seconds() if q.timestamp else 1e9
        if bid <= 0 or ask <= 0 or ask < bid or age > 120:      # stale (e.g. yesterday's last quote) -> no limit
            return None, None, None
        return bid, ask, (ask - bid) / ((ask + bid) / 2) * 1e4
    except Exception as exc:
        log.warning("quote %s: %s", symbol, exc)
        return None, None, None


def _order(symbol, notional, side, client_order_id, dry_run):
    """Marketable limit when a sane quote exists (fills at once, capped slippage); market otherwise."""
    if _dry(dry_run):
        log.info("DRY_RUN %s %s $%.2f", side.name, symbol, notional)
        return None
    bid, ask, spread = quote(symbol)
    if bid and spread is not None and spread <= config.MAX_SPREAD_BPS_FOR_LIMIT and config.LIMIT_COLLAR_BPS:
        collar = config.LIMIT_COLLAR_BPS / 1e4
        limit = round(ask * (1 + collar), 2) if side == OrderSide.BUY else round(bid * (1 - collar), 2)
        qty = round(notional / limit, 4)
        try:
            order = _client.submit_order(LimitOrderRequest(
                symbol=symbol, qty=qty, side=side, time_in_force=TimeInForce.DAY,
                limit_price=limit, client_order_id=client_order_id))
            log.info("%s %s $%.2f as LIMIT %.2f (spread %.0f bps, order %s)", side.name, symbol, notional, limit, spread, order.id)
            return order
        except Exception as exc:
            log.warning("limit order %s %s rejected (%s); falling back to market", side.name, symbol, exc)
    order = _client.submit_order(
        MarketOrderRequest(
            symbol=symbol,
            notional=round(notional, 2),
            side=side,
            time_in_force=TimeInForce.DAY,
            client_order_id=client_order_id,
        )
    )
    log.info("%s %s $%.2f MARKET (spread %s bps, order %s)", side.name, symbol, notional,
             f"{spread:.0f}" if spread is not None else "n/a", order.id)
    return order


def cleanup_open_orders(prefix, dry_run=None):
    """Cancel our still-open limit orders and re-send the unfilled remainder as market orders."""
    if _dry(dry_run):
        return 0
    n = 0
    for o in _client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500)):
        if not (o.client_order_id or "").startswith(prefix):
            continue
        try:
            _client.cancel_order_by_id(o.id)
            # exact: round(remaining, 4) could exceed the shares held (09-30: 567.1017 asked, 567.101695397 held, refused)
            remaining = float(Decimal(str(o.qty or 0)) - Decimal(str(o.filled_qty or 0)))
            if remaining > 0:
                _client.submit_order(MarketOrderRequest(symbol=o.symbol, qty=remaining, side=o.side,
                                                        time_in_force=TimeInForce.DAY,
                                                        client_order_id=(o.client_order_id + "-mkt")[:48]))
                log.info("cleanup: %s %s remaining %.4f sent as MARKET", o.side.name, o.symbol, remaining)
                n += 1
        except Exception as exc:
            log.error("cleanup %s failed: %s", o.symbol, exc)
    return n


def hedge_to(symbol, target_notional, client_order_id=None, dry_run=None):
    """Bring the SHORT position in `symbol` to -target_notional dollars (0 = flat) with one whole-share market order
    for the difference. Returns the signed share delta ordered (negative = sold short / added)."""
    pos = positions().get(symbol)
    cur_qty = float(pos.qty) if pos else 0.0
    price = float(pos.current_price) if pos else None
    if price is None:
        bid, ask, _ = quote(symbol)
        price = (bid + ask) / 2 if bid and ask else None
    if price is None:
        price = latest_trade(symbol)                                # last resort
        if price is None:
            log.warning("hedge %s: no price, skipped", symbol)
            return 0
    target_qty = -int(target_notional / price) if target_notional > 0 else 0
    delta = target_qty - cur_qty
    if abs(delta) * price < config.MIN_ORDER_USD:
        return 0
    side = OrderSide.SELL if delta < 0 else OrderSide.BUY
    if _dry(dry_run):
        log.info("DRY_RUN hedge %s %s %d shares (from %.0f to %d)", side.name, symbol, abs(int(delta)), cur_qty, target_qty)
        return int(delta)
    order = _client.submit_order(MarketOrderRequest(symbol=symbol, qty=abs(int(delta)), side=side,
                                                    time_in_force=TimeInForce.DAY, client_order_id=client_order_id))
    log.info("hedge %s %s %d shares MARKET (from %.0f to %d, order %s)", side.name, symbol, abs(int(delta)), cur_qty, target_qty, order.id)
    return int(delta)


def latest_trade(symbol):
    """The latest trade price from the data client (2026-09-24: this used to call the trading client, which has no
    get_latest_trade, so every fallback returned None); None if unavailable."""
    try:
        return float(_data.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=symbol))[symbol].price)
    except Exception as exc:
        log.warning("latest trade %s: %s", symbol, exc)
        return None


def _last_price(symbol):
    bid, ask, _ = quote(symbol)
    if bid and ask:
        return (bid + ask) / 2
    return latest_trade(symbol)


def session_close(day):
    """The regular session's close on `day` (ISO date) as a naive ET datetime from Alpaca's calendar (16:00, 13:00 on half
    days); None when the market does not open that day (2026-09-24: close mode had no holiday guard, and a DAY order sent
    on a holiday waits for the next open)."""
    d = date.fromisoformat(day)
    cal = _client.get_calendar(GetCalendarRequest(start=d, end=d))
    return cal[0].close if cal else None


def extended_limit(symbol, side, notional=None, qty=None, client_order_id=None, dry_run=None, collar=0.02):
    """An extended-hours order (after the close, until the extended session ends): whole shares, DAY, extended_hours, limit at
    the latest trade +/- `collar` (the free IEX feed has no after-hours quotes), so it is marketable unless the price runs
    away; unfilled shares expire with the session. `qty` = shares (a full exit, the fraction is left), else `notional` $."""
    if _dry(dry_run):
        log.info("DRY_RUN %s %s extended-hours limit (%s)", side.name, symbol, f"{qty} shares" if qty is not None else f"${notional:.2f}")
        return None
    last = latest_trade(symbol)
    if not last:
        log.warning("extended-hours %s %s: no price, skipped", side.name, symbol)
        return None
    limit = round(last * (1 + collar) if side == OrderSide.BUY else last * (1 - collar), 2)
    shares = int(qty) if qty is not None else int(notional / limit)
    if shares < 1:
        log.info("extended-hours %s %s: under one share, skipped", side.name, symbol)
        return None
    order = _client.submit_order(LimitOrderRequest(symbol=symbol, qty=shares, side=side, time_in_force=TimeInForce.DAY,
                                                   limit_price=limit, extended_hours=True, client_order_id=client_order_id))
    log.info("%s %s %d shares EXTENDED-HOURS LIMIT %.2f (last %.2f, order %s)", side.name, symbol, shares, limit, last, order.id)
    return order


def moc(symbol, notional, side, client_order_id=None, dry_run=None):
    """Round 48: a whole-share market-on-close order for a dollar amount (fills in the closing auction at the official close; the
    fractional remainder is dropped). Under one share, or when the MOC is refused, the trade goes through _order (marketable
    limit / market, DAY) so it still happens before the close."""
    if _dry(dry_run):
        log.info("DRY_RUN %s %s $%.2f MOC", side.name, symbol, notional)
        return None
    price = _last_price(symbol)
    qty = int(notional / price) if price else 0
    if qty < 1:
        log.info("%s %s $%.2f: under one share at %s, sent as a day order", side.name, symbol, notional, price)
        return _order(symbol, notional, side, client_order_id, dry_run)
    try:
        order = _client.submit_order(MarketOrderRequest(symbol=symbol, qty=qty, side=side, time_in_force=TimeInForce.CLS,
                                                        client_order_id=client_order_id))
        log.info("%s %s %d shares MOC (~$%.0f at %.2f, order %s)", side.name, symbol, qty, qty * price, price, order.id)
        return order
    except Exception as exc:
        log.warning("MOC %s %s refused (%s); falling back to a day order", side.name, symbol, exc)
        return _order(symbol, notional, side, client_order_id, dry_run)


def close_moc(symbol, client_order_id=None, dry_run=None):
    """Round 48: liquidate a position in the closing auction — the whole shares as MOC, a fractional remainder as a day market
    order (fills at once). Falls back to close() when the MOC is refused."""
    if _dry(dry_run):
        log.info("DRY_RUN close %s MOC", symbol)
        return None
    qty = float(_client.get_open_position(symbol).qty)
    side = OrderSide.SELL if qty > 0 else OrderSide.BUY
    whole, frac = int(abs(qty)), abs(qty) - int(abs(qty))
    order = None
    if whole >= 1:
        try:
            order = _client.submit_order(MarketOrderRequest(symbol=symbol, qty=whole, side=side, time_in_force=TimeInForce.CLS,
                                                            client_order_id=client_order_id))
            log.info("CLOSE %s %d shares MOC (order %s)", symbol, whole, order.id)
        except Exception as exc:
            log.warning("MOC close %s refused (%s); closing with a day order", symbol, exc)
            return close(symbol, client_order_id=client_order_id, dry_run=dry_run)
    if frac > 1e-6:
        rest = _client.submit_order(MarketOrderRequest(symbol=symbol, qty=int(frac * 1e6) / 1e6, side=side, time_in_force=TimeInForce.DAY,
                                                       client_order_id=(client_order_id + "-frac")[:48] if client_order_id else None))
        log.info("CLOSE %s fractional %.4f shares MARKET (order %s)", symbol, frac, rest.id)
        order = order or rest
    return order


def buy(symbol, notional, client_order_id=None, dry_run=None):
    """Market buy for a dollar amount."""
    return _order(symbol, notional, OrderSide.BUY, client_order_id, dry_run)


def sell(symbol, notional, client_order_id=None, dry_run=None):
    """Market sell for a dollar amount (partial exit)."""
    return _order(symbol, notional, OrderSide.SELL, client_order_id, dry_run)


def close(symbol, client_order_id=None, dry_run=None):
    """Liquidate the entire position in symbol. With client_order_id the close goes out as a market order carrying that id, so
    the foreign-order guard recognises it (Alpaca's close_position assigns its own id)."""
    if _dry(dry_run):
        log.info("DRY_RUN close %s", symbol)
        return None
    if client_order_id:
        qty = float(_client.get_open_position(symbol).qty)
        order = _client.submit_order(MarketOrderRequest(symbol=symbol, qty=abs(qty), side=OrderSide.SELL if qty > 0 else OrderSide.BUY,
                                                        time_in_force=TimeInForce.DAY, client_order_id=client_order_id))
    else:
        order = _client.close_position(symbol)
    log.info("CLOSE %s (order %s)", symbol, order.id)
    return order


def close_all(dry_run=None):
    """Cancel every open order and liquidate every position (stocks and crypto)."""
    if _dry(dry_run):
        log.info("DRY_RUN close_all")
        return []
    return _client.close_all_positions(cancel_orders=True)


def cancel_all():
    return _client.cancel_orders()


def recent_orders(hours=24):
    """Every order (open or closed) submitted in the last `hours`."""
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    out = []
    for status in (QueryOrderStatus.OPEN, QueryOrderStatus.CLOSED):
        out += _client.get_orders(GetOrdersRequest(status=status, after=since, limit=500))
    return out


def foreign_orders(hours=24):
    """Orders in the window that were NOT placed by this program (other bots). Ours: a client id starting with ORDER_PREFIX, or
    an order the ledger recorded for the same New York date, symbol and side (closes sent through close_position before
    2026-09-15 carry Alpaca's own id; one tripped the guard for the 2026-09-15 cycle in a dry run)."""
    import ledger
    from zoneinfo import ZoneInfo
    mine, ny, out = ledger.order_keys(), ZoneInfo("America/New_York"), []
    for o in recent_orders(hours):
        if (o.client_order_id or "").startswith(config.ORDER_PREFIX):
            continue
        when = o.submitted_at or o.created_at
        side = str(getattr(o.side, "value", o.side)).upper()
        if when is not None and (when.astimezone(ny).date().isoformat(), o.symbol, side) in mine:
            continue
        out.append(o)
    return out
