import json
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from dotenv import load_dotenv
from ssi_sdk import Auth, Config, Data

from src.data.db import (
    ROOT_DIR,
    VN_TZ,
    init_db,
    insert_market_snapshot,
    insert_stock_snapshots,
    now_vn_iso,
    upsert_daily_ohlcv,
)

logger = logging.getLogger(__name__)


def load_universe(config_path: Path | None = None) -> tuple[list[str], dict[str, str]]:
    """Return (all_symbols_with_indices_and_extended, core_55_symbol_to_sector_map)."""
    path = config_path or (ROOT_DIR / "backend" / "config" / "universe.json")
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    sector_map: dict[str, str] = {}
    for sector, syms in cfg["sectors"].items():
        for s in syms:
            sector_map[s] = sector
    ext_syms: list[str] = []
    for _, syms in cfg.get("extended_assets", {}).items():
        for s in syms:
            if s not in sector_map:
                ext_syms.append(s)
    all_symbols = list(cfg.get("indices", [])) + list(sector_map.keys()) + ext_syms
    return all_symbols, sector_map


def load_extended_sector_map(config_path: Path | None = None) -> dict[str, str]:
    """Return {symbol: category} for ETFs, HNX, and UPCoM extended assets."""
    path = config_path or (ROOT_DIR / "backend" / "config" / "universe.json")
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    out: dict[str, str] = {}
    for sec, syms in cfg.get("extended_assets", {}).items():
        for s in syms:
            out[s] = sec
    return out


def fetch_ssi_historical_ohlcv(
    symbols: list[str] | None = None,
    lookback_days: int = 380,
    db_path: Path | None = None,
) -> dict[str, int]:
    """Fetch ~250 trading sessions (380 calendar days) from SSI FastConnect v3 into SQLite."""
    load_dotenv(ROOT_DIR / ".env")
    api_key = os.getenv("SSI_CONSUMER_ID", "").strip()
    api_secret = os.getenv("SSI_CONSUMER_SECRET", "").strip()
    if not api_key or not api_secret:
        raise RuntimeError("Missing SSI_CONSUMER_ID or SSI_CONSUMER_SECRET in .env")

    init_db(db_path)
    if symbols is None:
        symbols, _ = load_universe()

    cfg = Config(api_key=api_key, api_secret=api_secret)
    auth = Auth(cfg)
    auth.authenticate()
    dc = Data(auth)

    end_dt = datetime.now(VN_TZ).date()
    start_dt = end_dt - timedelta(days=lookback_days)
    from_str = start_dt.strftime("%Y/%m/%d")
    to_str = end_dt.strftime("%Y/%m/%d")

    counts: dict[str, int] = {}
    for idx, sym in enumerate(symbols, start=1):
        try:
            bars = dc.market_data.get_ohlc_1day_historical(
                symbol=sym,
                from_date=from_str,
                to_date=to_str,
                page=1,
                size=1000,
            )
            rows = [
                {
                    "symbol": b.symbol,
                    "trading_date": b.trading_date.replace("/", "-"),
                    "open_price": b.open_price,
                    "high_price": b.high_price,
                    "low_price": b.low_price,
                    "close_price": b.close_price,
                    "volume": b.volume,
                    "value": getattr(b, "value", 0.0) or 0.0,
                    "source": "SSI_FC_V3",
                }
                for b in bars
            ]
            inserted = upsert_daily_ohlcv(rows, db_path=db_path)
            counts[sym] = inserted
            if idx % 10 == 0 or idx == len(symbols):
                print(f"[{idx}/{len(symbols)}] Synced {sym}: {inserted} bars")
            time.sleep(0.15)
        except Exception as exc:
            logger.warning("Failed to fetch SSI OHLCV for %s: %s", sym, exc)
            counts[sym] = 0
    return counts


def fetch_ssi_intraday_1h_overlay(
    symbols: list[str] | None = None,
    db_path: Path | None = None,
) -> int:
    """
    Fetch live intraday 1-hour bars from SSI FastConnect v3 (no IP whitelist required)
    for today's active trading session as an automatic fallback when NEO REST is 401/unavailable.
    Returns count of symbols updated for today's date.
    """
    load_dotenv(ROOT_DIR / ".env")
    api_key = os.getenv("SSI_CONSUMER_ID", "").strip()
    api_secret = os.getenv("SSI_CONSUMER_SECRET", "").strip()
    if not api_key or not api_secret:
        raise RuntimeError("Missing SSI_CONSUMER_ID or SSI_CONSUMER_SECRET in .env")

    init_db(db_path)
    if symbols is None:
        symbols, _ = load_universe()

    cfg = Config(api_key=api_key, api_secret=api_secret)
    auth = Auth(cfg)
    auth.authenticate()
    dc = Data(auth)

    today_dt = datetime.now(VN_TZ).date()
    today_slash = today_dt.strftime("%Y/%m/%d")
    today_dash = today_dt.strftime("%Y-%m-%d")
    ts = now_vn_iso()

    # Probe VNINDEX 1H first to verify today's live session has active bars
    vni_bars = dc.market_data.get_ohlc_1hour("VNINDEX")
    vni_today = [b for b in (vni_bars or []) if str(getattr(b, "trading_date", "")).startswith(today_slash)]
    if not vni_today:
        logger.info("No SSI 1H intraday bars yet for %s (market closed/holiday).", today_dash)
        return 0

    vni_today_sorted = sorted(vni_today, key=lambda b: str(b.trading_date))
    vni_last = vni_today_sorted[-1]
    vni_vol = sum(float(b.volume or 0.0) for b in vni_today_sorted)
    vni_val = sum(float(getattr(b, "value", 0.0) or 0.0) for b in vni_today_sorted)

    insert_market_snapshot(
        {
            "captured_at": ts,
            "index_code": "VNINDEX",
            "index_value": float(vni_last.close_price),
            "prev_index_value": None,
            "pct_change": None,
            "total_volume": vni_vol,
            "total_value": vni_val,
            "advances": None,
            "declines": None,
            "no_change": None,
            "market_status": f"SSI_INTRADAY_1H|{today_dash}",
            "source": "SSI_INTRADAY_1H",
        },
        db_path=db_path,
    )

    stock_rows: list[dict] = []
    for sym in symbols:
        if sym in ("VNINDEX", "VN30"):
            continue
        try:
            bars = dc.market_data.get_ohlc_1hour(sym)
            day_bars = [b for b in (bars or []) if str(getattr(b, "trading_date", "")).startswith(today_slash)]
            if not day_bars:
                continue
            day_sorted = sorted(day_bars, key=lambda b: str(b.trading_date))
            last_b = day_sorted[-1]
            tot_vol = sum(float(b.volume or 0.0) for b in day_sorted)
            tot_val = sum(float(getattr(b, "value", 0.0) or 0.0) for b in day_sorted)
            stock_rows.append(
                {
                    "captured_at": ts,
                    "symbol": sym,
                    "last_price": float(last_b.close_price),
                    "total_volume": tot_vol,
                    "total_value": tot_val,
                    "trading_session": f"{today_dash}|SSI_1H",
                    "source": "SSI_INTRADAY_1H",
                }
            )
            time.sleep(0.06)
        except Exception as exc:
            logger.debug("SSI 1H skipped for %s: %s", sym, exc)

    if stock_rows:
        insert_stock_snapshots(stock_rows, db_path=db_path)
    logger.info("SSI 1H live intraday synced %d stocks for %s (VNINDEX=%.2f).", len(stock_rows), today_dash, float(vni_last.close_price))
    return len(stock_rows)


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(ROOT_DIR / "backend"))
    res = fetch_ssi_historical_ohlcv()
    total = sum(res.values())
    print(f"Done! Total bars synced across {len(res)} symbols: {total}")
