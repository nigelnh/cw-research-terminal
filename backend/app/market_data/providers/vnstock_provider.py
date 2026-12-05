"""Vnstock Community adapter for the terminal's canonical market-data contract.

This adapter owns one public SSI iBoard WebSocket plus one bounded Vnstock HTTP polling
lifecycle.  Push observations update trades and the three-level book; HTTP remains the
authoritative reference/full-snapshot/recovery path and supplies confirmed tape prints.
KBS board values are raw VND, while Vnstock's KBS/VCI history and tape helpers expose
non-index prices in thousands of VND; normalization happens here once.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import math
import os
import re
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from datetime import time as clock_time
from pathlib import Path
from typing import Any

# The package starts a background agent-bootstrap writer on import. A production market
# adapter must not edit repository or global AI configuration files as a side effect.
os.environ.setdefault("VNSTOCK_DISABLE_AGENT_SETUP", "1")
os.environ.setdefault("VNSTOCK_DISABLE_GLOBAL_AGENT", "1")

from app.core.config import settings
from app.market_data.feed_status import FeedAccess, classify_provider_error
from app.market_data.market_schemas import (
    HistoricalAuthError,
    HistoricalBar,
    HistoricalEntitlementError,
    HistoricalNoDataError,
    HistoricalRateLimitError,
    HistoricalTransportError,
    HistoricalUpstreamError,
)
from app.market_data.market_session import market_session
from app.market_data.providers.base_market_provider import MarketDataProvider
from app.market_data.providers.ssi_realtime import (
    SSI_REALTIME_USER_AGENT,
    SsiRealtimeParseError,
    parse_realtime_frame,
    subscription_message,
)
from app.market_data.trading_calendar import (
    DISPLAY_ROLLOVER,
    VN_TZ,
    intraday_bar_is_complete,
    is_trading_day,
    latest_completed_trading_session,
    reference_session_date,
)

EventCallback = Callable[[str, dict[str, Any], str], None]
logger = logging.getLogger(__name__)
# The price board is watched closely only while it can change: from the 08:00 display
# rollover, when the new session's references appear, until half an hour after the 15:00
# close, so the closing auction and put-through prints are on the board for the FINAL
# snapshot. Outside that window it is read every VNSTOCK_QUOTE_IDLE_POLL_SECONDS.
_BOARD_WATCH_START = DISPLAY_ROLLOVER
_BOARD_WATCH_END = clock_time(15, 30)
# An idle wait is minutes long, so the poll loop wakes this often to notice the window
# opening instead of sleeping through 08:00.
_IDLE_WAKE_SECONDS = 15.0
_INDEX_CONSTITUENTS_PATH = (
    Path(__file__).resolve().parent.parent / "data" / "index_constituents.json"
)


def _load_bundled_index_constituents() -> dict[str, list[dict[str, Any]]]:
    """Load audited, time-bounded fallbacks for groups VCI cannot currently resolve."""
    try:
        payload = json.loads(_INDEX_CONSTITUENTS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


_BUNDLED_INDEX_CONSTITUENTS = _load_bundled_index_constituents()


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _integer(value: Any) -> int | None:
    number = _finite(value)
    return None if number is None else int(number)


def _positive(value: Any) -> float | None:
    number = _finite(value)
    return number if number is not None and number > 0 else None


def _board_quote(row: dict[str, Any], session: str) -> dict[str, Any]:
    """One KBS price-board row as resolver values: raw VND, change as a fraction.

    KBS writes 0 for what it does not have - every covered warrant's close and volume, and
    every price before the first match - so 0 reads as missing, and a row with no matched
    volume has no trade: its close is a placeholder, not a print.
    """
    volume = _integer(row.get("volume_accumulated")) or None
    traded = volume is not None and _positive(row.get("close_price")) is not None
    percent = _finite(row.get("percent_change"))
    quote: dict[str, Any] = {
        "reference_price": _positive(row.get("reference_price")),
        "ceiling_price": _positive(row.get("ceiling_price")),
        "floor_price": _positive(row.get("floor_price")),
        "last_price": _positive(row.get("close_price")) if traded else None,
        "open_price": _positive(row.get("open_price")) if traded else None,
        "high_price": _positive(row.get("high_price")) if traded else None,
        "low_price": _positive(row.get("low_price")) if traded else None,
        "average_price": _positive(row.get("average_price")) if traded else None,
        "price_change": _finite(row.get("price_change")) if traded else None,
        "price_change_percent": percent / 100.0 if traded and percent is not None else None,
        "total_volume": volume if traded else None,
        "trading_value": _positive(row.get("total_value")) if traded else None,
    }
    # Shares, and 0 is a real answer here: no foreign match yet, or no room left.
    for field in ("foreign_buy_volume", "foreign_sell_volume", "foreign_room"):
        count = _integer(row.get(field))
        quote[field] = count if count is not None and count >= 0 else None
    for level in (1, 2, 3):
        for side in ("bid", "ask"):
            price = _positive(row.get(f"{side}_price_{level}"))
            quote[f"{side}{level}_price"] = price
            quote[f"{side}{level}_quantity"] = (
                _integer(row.get(f"{side}_vol_{level}")) if price is not None else None
            )
    quote["as_of"] = _iso_timestamp(row.get("time"), session_date=session)
    quote["session_date"] = session
    return quote


#: VNDirect's public TradingView-style chart feed (t/o/h/l/c/v arrays).
_DCHART_HISTORY_URL = "https://dchart-api.vndirect.com.vn/dchart/history"


def _records(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if hasattr(value, "to_dict"):
        try:
            value = value.to_dict(orient="records")
        except TypeError:
            value = value.to_dict()
    if isinstance(value, list):
        return [dict(row) for row in value if isinstance(row, dict)]
    return [dict(value)] if isinstance(value, dict) else []


def _date_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt).replace(tzinfo=VN_TZ).date().isoformat()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return None


def _iso_timestamp(value: Any, *, session_date: str | None = None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        number = _finite(value)
        if number is not None and number > 10_000_000_000:
            dt = datetime.fromtimestamp(number / 1000.0, tz=VN_TZ)
        elif number is not None and number > 1_000_000_000:
            dt = datetime.fromtimestamp(number, tz=VN_TZ)
        else:
            text = str(value).strip().replace("Z", "+00:00")
            try:
                dt = datetime.fromisoformat(text)
            except ValueError:
                if session_date and len(text) >= 8:
                    try:
                        dt = datetime.fromisoformat(f"{session_date}T{text[:8]}")
                    except ValueError:
                        return None
                else:
                    return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=VN_TZ)
    return dt.astimezone(VN_TZ).isoformat()


def _is_index(symbol: str) -> bool:
    return symbol.upper() in {
        "VNINDEX", "VN30", "VN30INDEX", "VNFINLEAD", "VNDIAMOND",
        "HNXINDEX", "HNX30", "UPCOM", "UPCOMINDEX",
    }


def _is_cw(symbol: str) -> bool:
    value = symbol.upper()
    return len(value) == 8 and value.startswith("C")


def _raw_price(symbol: str, value: Any, *, already_raw: bool) -> float | None:
    number = _finite(value)
    if number is None:
        return None
    return number if already_raw or _is_index(symbol) else number * 1000.0


class VnstockProvider(MarketDataProvider):
    """Hybrid adapter backed by public SSI push and Vnstock KBS/VCI reads."""

    _PROFILE_TTL = 6 * 3600.0
    _FUNDAMENTAL_TTL = 6 * 3600.0
    # Coalesces bursts only. MarketOverviewService owns the cadence (60 s, or 15 s just
    # after a phase change); a longer cache here would hand its refresh the old payload.
    _OVERVIEW_TTL = 10.0
    _BOARD_QUOTE_TTL = 15.0
    _vendor_output_lock = threading.Lock()

    def __init__(
        self,
        *,
        max_symbols: int | None = None,
        board_fetcher: Callable[[list[str]], Any] | None = None,
        history_fetcher: Callable[..., Any] | None = None,
        tape_fetcher: Callable[[str, int], Any] | None = None,
        listing_fetcher: Callable[[], Any] | None = None,
        group_fetcher: Callable[[str], Any] | None = None,
        fundamentals_fetcher: Callable[[str], Any] | None = None,
        income_statement_fetcher: Callable[[str], Any] | None = None,
        index_fallback_fetcher: Callable[..., Any] | None = None,
    ) -> None:
        self.max_symbols = int(max_symbols or settings.MARKET_DATA_MAX_SYMBOLS)
        self._enabled = bool(settings.VNSTOCK_ENABLED)
        self._quote_interval = max(1.0, float(settings.VNSTOCK_QUOTE_POLL_SECONDS))
        self._idle_quote_interval = max(
            self._quote_interval, float(settings.VNSTOCK_QUOTE_IDLE_POLL_SECONDS)
        )
        self._tape_sweep = max(30.0, float(settings.VNSTOCK_TAPE_SWEEP_SECONDS))
        self._tape_page_size = max(1, min(1000, int(settings.VNSTOCK_TAPE_PAGE_SIZE)))
        self._freshness = max(self._quote_interval * 2, float(settings.VNSTOCK_FEED_FRESHNESS_SECONDS))
        self._request_floor = max(0.0, float(settings.VNSTOCK_MIN_REQUEST_INTERVAL_SECONDS))
        self._realtime_enabled = bool(settings.VNSTOCK_REALTIME_ENABLED)
        self._realtime_url = str(settings.VNSTOCK_REALTIME_URL).strip()
        self._realtime_deadman = max(15.0, float(settings.VNSTOCK_REALTIME_DEADMAN_SECONDS))
        self._realtime_reconnect_base = max(
            1.0, float(settings.VNSTOCK_REALTIME_RECONNECT_BASE_SECONDS)
        )
        self._api_key_present = bool(settings.VNSTOCK_API_KEY.strip()) or (
            Path.home() / ".vnstock" / "api_key.json"
        ).is_file()
        if settings.VNSTOCK_API_KEY.strip():
            os.environ.setdefault("VNSTOCK_API_KEY", settings.VNSTOCK_API_KEY.strip())

        self._board_fetcher = board_fetcher or self._fetch_board_sync
        self._history_fetcher = history_fetcher or self._fetch_history_sync
        self._tape_fetcher = tape_fetcher or self._fetch_tape_sync
        self._listing_fetcher = listing_fetcher or self._fetch_listing_sync
        self._uses_default_group_fetcher = group_fetcher is None
        self._group_fetcher = group_fetcher or self._fetch_group_sync
        self._fundamentals_fetcher = fundamentals_fetcher or self._fetch_fundamentals_sync
        self._income_statement_fetcher = (
            income_statement_fetcher or self._fetch_income_statement_sync
        )
        # A second source for the overview's index series, asked only when Vietcap does not
        # answer. An injected history source (tests) gets no network fallback of its own.
        self._index_fallback_fetcher = index_fallback_fetcher or (
            self._fetch_index_dchart_sync if history_fetcher is None else None
        )

        self._callback: EventCallback | None = None
        self._status_callback: Callable[[], None] | None = None
        self._access = FeedAccess()
        self._connected = False
        self._active_symbols: list[str] = []
        self._generation = 0
        self._quote_task: asyncio.Task | None = None
        self._tape_task: asyncio.Task | None = None
        self._realtime_task: asyncio.Task | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._rate_lock = asyncio.Lock()
        self._call_semaphore = asyncio.Semaphore(max(1, int(settings.VNSTOCK_MAX_CONCURRENT_CALLS)))
        self._next_request_at = 0.0
        self._board_lock = asyncio.Lock()

        self._last_board_check_monotonic: float | None = None
        self._last_board_data_monotonic: float | None = None
        self._last_data_at_ms: int | None = None
        self._last_data_session: str | None = None
        self._last_trade_at_ms: int | None = None
        self._last_book_at_ms: int | None = None
        self._last_error_code: str | None = None
        self._request_count = 0
        self._request_failures = 0
        self._realtime_connected = False
        self._realtime_connected_at_ms: int | None = None
        self._last_realtime_message_monotonic: float | None = None
        self._last_realtime_data_at_ms: int | None = None
        self._realtime_message_count = 0
        self._realtime_quote_count = 0
        self._realtime_parse_errors = 0
        self._realtime_reconnect_count = 0
        self._realtime_session: str | None = None
        self._realtime_observed_symbols: set[str] = set()
        # SSI repeats the latest matched lot on ordinary book updates.  Remember the
        # match-state footprint across socket reconnects so one observed match becomes one
        # tape row instead of one row per price-table frame.
        self._realtime_match_identities: dict[str, str] = {}
        # ATO/ATC projected matches have their own lifecycle.  Deduplicate them
        # independently so book-only frames do not flash the same projection again.
        self._realtime_auction_identities: dict[str, str] = {}
        # Some HOSE CW frames omit the latest-match quantity. Keep the cumulative total
        # observed on every frame so a real increase can supply that quantity without
        # guessing. A symbol first seen mid-session has no baseline and stays unavailable.
        self._realtime_cumulative_volumes: dict[str, int] = {}
        self._seen_prints: dict[str, deque[str]] = defaultdict(lambda: deque(maxlen=4000))
        self._seen_print_sets: dict[str, set[str]] = defaultdict(set)

        self._listing_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self._group_cache: dict[str, tuple[float, list[str]]] = {}
        self._group_provenance: dict[str, dict[str, Any]] = {}
        self._warrant_terms_cache: tuple[float, str, dict[str, dict[str, Any]]] = (
            0.0,
            "",
            {},
        )
        self._fundamental_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._income_statement_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._overview_cache: tuple[float, dict[str, Any] | None] = (0.0, None)
        # The market phase the cached overview was built in: one from ATO has no matched
        # value and no leaders, and must not answer for the continuous session.
        self._overview_cache_phase: str | None = None
        self._board_cache_at = 0.0
        self._board_cache_requested: set[str] = set()
        self._board_cache: dict[str, dict[str, Any]] = {}
        # get_board_quotes: symbol -> (monotonic fetch time, board row or None).
        self._board_quote_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
        # The overview's last good inputs, each tagged with the session it describes and
        # the wall-clock time it was fetched. See `_safe_index_history`.
        self._index_history_last_good: dict[
            tuple[str, str], tuple[str, float, list[dict[str, Any]], str]
        ] = {}
        self._overview_board_last_good: tuple[str, float, dict[str, dict[str, Any]]] | None = None

    # ------------------------------- lifecycle -------------------------------
    def set_event_callback(self, callback: EventCallback) -> None:
        self._callback = callback

    def set_status_callback(self, callback: Callable[[], None]) -> None:
        self._status_callback = callback

    def _notify_status(self) -> None:
        if self._status_callback is not None:
            try:
                self._status_callback()
            except Exception as exc:  # noqa: BLE001 - health listeners cannot break ingestion
                logger.debug("Vnstock status listener failed: %s", type(exc).__name__)

    async def connect(self) -> bool:
        if not self._enabled:
            self._connected = False
            return False
        try:
            import importlib.util

            if importlib.util.find_spec("vnstock") is None:
                self._access.record("authentication", "auth_required: vnstock package unavailable")
                self._connected = False
                return False
        except (ImportError, AttributeError, ValueError):
            self._connected = False
            return False
        self._connected = True
        self._notify_status()
        return True

    async def disconnect(self) -> None:
        async with self._lifecycle_lock:
            self._generation += 1
            tasks = [
                task for task in (self._quote_task, self._tape_task, self._realtime_task)
                if task is not None
            ]
            self._quote_task = self._tape_task = self._realtime_task = None
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._active_symbols = []
            self._connected = False
            self._realtime_connected = False
            self._realtime_match_identities.clear()
            self._realtime_auction_identities.clear()
            self._realtime_cumulative_volumes.clear()
        self._notify_status()

    async def set_subscriptions(self, symbols: list[str]) -> bool:
        clean = sorted({str(symbol).strip().upper() for symbol in symbols if str(symbol).strip()})
        if len(clean) > self.max_symbols:
            return False
        if not self._connected and not await self.connect():
            return False
        async with self._lifecycle_lock:
            self._generation += 1
            generation = self._generation
            removed_symbols = set(self._active_symbols).difference(clean)
            for symbol in removed_symbols:
                self._realtime_match_identities.pop(symbol, None)
                self._realtime_auction_identities.pop(symbol, None)
                self._realtime_cumulative_volumes.pop(symbol, None)
            old = [
                task for task in (self._quote_task, self._tape_task, self._realtime_task)
                if task is not None
            ]
            for task in old:
                task.cancel()
            if old:
                await asyncio.gather(*old, return_exceptions=True)
            self._active_symbols = clean
            self._quote_task = self._tape_task = self._realtime_task = None
            self._realtime_connected = False
            if clean:
                self._quote_task = asyncio.create_task(self._run_quote_poll(generation))
                self._tape_task = asyncio.create_task(self._run_tape_sweep(generation))
                if self._realtime_enabled and self._realtime_url:
                    self._realtime_task = asyncio.create_task(self._run_realtime(generation))
        self._notify_status()
        return True

    def get_active_subscriptions(self) -> list[str]:
        return list(self._active_symbols)

    # ----------------------------- realtime push ----------------------------
    async def _run_realtime(self, generation: int) -> None:
        """Own the supplemental SSI socket and reconnect only while matching is active.

        The REST board remains running because the SSI frame has no trustworthy session
        date, REF/bands, or session OHLC.  This channel contributes only a receipt-timed
        last-price observation, cumulative totals, and a full three-level book snapshot.
        """
        import aiohttp

        failures = 0
        while self._connected and generation == self._generation:
            if not market_session.is_trading_active():
                self._realtime_connected = False
                self._notify_status()
                await asyncio.sleep(15.0)
                continue
            try:
                timeout = aiohttp.ClientTimeout(total=None, sock_connect=10.0)
                async with (
                    aiohttp.ClientSession(
                        timeout=timeout, headers={"User-Agent": SSI_REALTIME_USER_AGENT}
                    ) as client,
                    client.ws_connect(
                        self._realtime_url,
                        autoping=True,
                        heartbeat=min(30.0, self._realtime_deadman / 2),
                    ) as socket,
                ):
                        if generation != self._generation:
                            return
                        await socket.send_str(subscription_message(self._active_symbols))
                        now_ms = int(time.time() * 1000)
                        self._realtime_connected = True
                        self._realtime_connected_at_ms = now_ms
                        self._last_realtime_message_monotonic = time.monotonic()
                        self._access.success("realtime")
                        self._notify_status()

                        while self._connected and generation == self._generation:
                            if not market_session.is_trading_active():
                                break
                            try:
                                message = await asyncio.wait_for(socket.receive(), timeout=15.0)
                            except TimeoutError:
                                silence = time.monotonic() - (
                                    self._last_realtime_message_monotonic or time.monotonic()
                                )
                                if silence >= self._realtime_deadman:
                                    raise TimeoutError("SSI realtime message silence")
                                continue
                            if message.type == aiohttp.WSMsgType.TEXT:
                                self._last_realtime_message_monotonic = time.monotonic()
                                self._realtime_message_count += 1
                                if self._handle_realtime_text(
                                    message.data, generation=generation
                                ):
                                    failures = 0
                                    self._access.success("realtime")
                            elif message.type in (
                                aiohttp.WSMsgType.CLOSE,
                                aiohttp.WSMsgType.CLOSED,
                                aiohttp.WSMsgType.ERROR,
                            ):
                                break
                if (
                    self._connected
                    and generation == self._generation
                    and market_session.is_trading_active()
                ):
                    failures += 1
                    self._realtime_reconnect_count += 1
                    self._access.record("realtime", "upstream_unavailable")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - paced reconnect owns transient faults
                failures += 1
                self._realtime_reconnect_count += 1
                code = self._access.record("realtime", exc)
                if code is None:
                    self._access.record("realtime", "upstream_unavailable")
                logger.debug("SSI realtime unavailable: %s", type(exc).__name__)
            finally:
                self._realtime_connected = False
                self._notify_status()

            if self._connected and generation == self._generation:
                delay = min(
                    60.0,
                    self._realtime_reconnect_base * (2 ** min(max(0, failures - 1), 5)),
                )
                await asyncio.sleep(delay)

    def _handle_realtime_text(
        self,
        raw: str,
        *,
        generation: int | None = None,
        received_at: datetime | None = None,
    ) -> bool:
        """Validate one frame and emit canonical events. Useful as a deterministic seam
        for captured-frame regression tests; it performs no network I/O."""
        if not isinstance(raw, str) or "|" not in raw:
            return False
        try:
            quote = parse_realtime_frame(raw)
        except SsiRealtimeParseError:
            self._realtime_parse_errors += 1
            return False
        if generation is not None and generation != self._generation:
            return False
        symbol = quote["symbol"]
        if symbol not in self._active_symbols:
            return False

        observed = (received_at or market_session.get_vn_now()).astimezone(VN_TZ)
        if not market_session.is_trading_active(observed):
            return False
        session = reference_session_date(observed).isoformat()
        if self._realtime_session != session:
            self._realtime_session = session
            self._realtime_observed_symbols.clear()
            self._realtime_match_identities.clear()
            self._realtime_auction_identities.clear()
            self._realtime_cumulative_volumes.clear()
        stamp = observed.isoformat()
        stamp_ms = int(observed.timestamp() * 1000)
        self._realtime_observed_symbols.add(symbol)
        self._realtime_quote_count += 1
        self._last_realtime_data_at_ms = stamp_ms
        self._last_data_at_ms = max(self._last_data_at_ms or 0, stamp_ms)
        self._last_data_session = session

        phase = market_session.get_market_phase(observed).value
        bids, asks = quote["bids"], quote["asks"]
        book_event = {
            "Ticker": symbol,
            **{f"Best{level}Bid": bids[level - 1]["price"] for level in (1, 2, 3)},
            **{f"Best{level}BidVolume": bids[level - 1]["volume"] for level in (1, 2, 3)},
            **{f"Best{level}Ask": asks[level - 1]["price"] for level in (1, 2, 3)},
            **{f"Best{level}AskVolume": asks[level - 1]["volume"] for level in (1, 2, 3)},
            "TradingDate": session,
            "Timestamp": stamp,
            "MarketStatus": phase,
            "_full_book_snapshot": True,
            "_provider_source": "VNSTOCK_JS_SSI_REALTIME",
        }
        if self._callback is not None:
            self._callback("bidask", book_event, symbol)
        self._last_book_at_ms = max(self._last_book_at_ms or 0, stamp_ms)

        # SSI publishes the call-auction projection in a dedicated trailer while the
        # ordinary latest-match fields remain empty (ATO) or retain the last continuous
        # execution (ATC).  Publish it immediately as an indicative event; it must never
        # enter tape, bars, cumulative volume, or IV_TRADE.
        if phase in {"ATO", "ATC"} and quote["auction_payload_present"]:
            indicative_volume = quote["indicative_volume"]
            if indicative_volume is not None and indicative_volume <= 0:
                indicative_volume = None
            auction_identity = "|".join(map(str, (
                session, symbol, phase, quote["indicative_price"], indicative_volume,
                quote["indicative_change"], quote["indicative_change_percent"],
            )))
            previous_auction = self._realtime_auction_identities.get(symbol)
            if auction_identity != previous_auction:
                self._realtime_auction_identities[symbol] = auction_identity
                auction_percent = quote["indicative_change_percent"]
                auction_event = {
                    "Ticker": symbol,
                    "IndicativePrice": quote["indicative_price"],
                    "IndicativeVolume": indicative_volume,
                    "Change": quote["indicative_change"],
                    "PercentPriceChange": (
                        auction_percent / 100.0 if auction_percent is not None else None
                    ),
                    "TradingDate": session,
                    "Timestamp": stamp,
                    "MarketStatus": phase,
                    "_full_auction_snapshot": True,
                    "_timestamp_basis": "SERVER_OBSERVED",
                    "_provider_source": "VNSTOCK_JS_SSI_REALTIME",
                }
                if self._callback is not None:
                    self._callback("auction", auction_event, symbol)

        price = quote["matched_price"]
        matched_volume = quote["matched_volume"]
        cumulative_volume = quote["total_volume"]
        previous_cumulative = self._realtime_cumulative_volumes.get(symbol)
        if (
            (matched_volume is None or matched_volume <= 0)
            and previous_cumulative is not None
            and cumulative_volume is not None
            and cumulative_volume > previous_cumulative
        ):
            matched_volume = cumulative_volume - previous_cumulative
        if cumulative_volume is not None:
            self._realtime_cumulative_volumes[symbol] = cumulative_volume
        # The SSI price-table frame exposes the latest match, but repeats it while only the
        # book changes.  Its cumulative volume is the stable boundary between matches.
        # Record the first current-session observation and every later footprint change;
        # the timestamp remains explicitly server-observed because this frame carries no
        # trustworthy exchange execution timestamp.
        match_identity = "|".join(
            map(str, (session, symbol, price, matched_volume, cumulative_volume))
        )
        previous_identity = self._realtime_match_identities.get(symbol)
        has_current_session_match = (
            price is not None
            and cumulative_volume is not None
            and cumulative_volume > 0
        )
        if has_current_session_match and match_identity != previous_identity:
            self._realtime_match_identities[symbol] = match_identity
            percent = quote["change_percent"]
            trade_event = {
                "Ticker": symbol,
                "Close": price,
                "MatchVolume": matched_volume,
                "Change": quote["change"],
                "PercentPriceChange": percent / 100.0 if percent is not None else None,
                "TotalMatchVolume": cumulative_volume,
                "TotalMatchValue": quote["total_value"],
                "TradingDate": session,
                "Timestamp": stamp,
                "MarketStatus": phase,
                "_trade_identity": f"SSI_OBSERVED|{match_identity}",
                "_timestamp_basis": "SERVER_OBSERVED",
                "_observed_latest_match": True,
                "_provider_source": "VNSTOCK_JS_SSI_REALTIME",
            }
            if self._callback is not None:
                self._callback("trade", trade_event, symbol)
            self._last_trade_at_ms = max(self._last_trade_at_ms or 0, stamp_ms)
        self._notify_status()
        return True

    # ------------------------------ call boundary ----------------------------
    async def _wait_for_rate_slot(self) -> None:
        async with self._rate_lock:
            now = time.monotonic()
            delay = self._next_request_at - now
            if delay > 0:
                await asyncio.sleep(delay)
            self._next_request_at = time.monotonic() + self._request_floor

    @classmethod
    def _silenced_sync_call(cls, func: Callable, *args: Any) -> Any:
        # Vnstock prints login/tier/account banners from decorators. They are irrelevant to
        # terminal users and can contain account identity, so keep them at the adapter edge.
        with cls._vendor_output_lock, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return func(*args)

    async def _call(self, scope: str, func: Callable, *args: Any, key: str | None = None) -> Any:
        """One upstream call under `scope`. `key` names the instrument of a per-symbol call,
        so its transient failure blocks that instrument rather than the whole scope (see
        FeedAccess.record)."""
        blocked = self._access.blocked(scope, key)
        if blocked:
            raise RuntimeError(blocked)
        await self._wait_for_rate_slot()
        async with self._call_semaphore:
            self._request_count += 1
            try:
                result = await asyncio.to_thread(self._silenced_sync_call, func, *args)
            except asyncio.CancelledError:
                raise
            except ValueError:
                # vnstock raises ValueError for "no rows for this symbol and window" and for a
                # parameter it will not accept - the upstream answered, so this is not an
                # outage. It used to be recorded as upstream_unavailable, which blocks the
                # whole scope for 60 seconds: every warrant with an unknown listing date asked
                # for a pre-listing range, got the empty answer, and took every other symbol's
                # KBS history offline for a minute. The first warm-up on 2026-09-29 lost 13 of
                # 31 stock restatements and 33 warrants to that cascade. Callers still see the
                # ValueError and classify it (NO_DATA for history).
                self._access.success(scope, key)
                raise
            except Exception as exc:
                self._request_failures += 1
                self._last_error_code = self._access.record(scope, exc, key=key)
                if self._last_error_code is None:
                    self._last_error_code = self._access.record(scope, "upstream_unavailable", key=key)
                self._notify_status()
                raise
        self._access.success(scope, key)
        self._last_error_code = None
        return result

    @staticmethod
    def _fetch_board_sync(symbols: list[str]) -> Any:
        from vnstock.explorer.kbs.trading import Trading

        return Trading(show_log=False).price_board(symbols, get_all=True, show_log=False)

    @staticmethod
    def _fetch_tape_sync(symbol: str, page_size: int) -> Any:
        from vnstock.explorer.kbs.quote import Quote

        return Quote(symbol, show_log=False).intraday(
            page=1, page_size=page_size, get_all=True, floating=None, show_log=False
        )

    @staticmethod
    def _fetch_history_sync(
        symbol: str, source: str, start: str, end: str, interval: str
    ) -> Any:
        if source == "vci":
            from vnstock.explorer.vci.quote import Quote

            return Quote(symbol, show_log=False).history(
                start=start, end=end, interval=interval, floating=None, show_log=False
            )
        from vnstock.explorer.kbs.quote import Quote

        return Quote(symbol, show_log=False).history(
            start=start, end=end, interval=interval, floating=None, get_all=True, show_log=False
        )

    @staticmethod
    def _fetch_listing_sync() -> Any:
        # VCI first for its short names; KBS when Vietcap does not answer - its CDN refuses
        # some Railway egress IPs outright (400 with an empty body, 3 of 4 containers on
        # 2026-09-30), and this listing is where the overview gets VNINDEX's members, so a
        # refused container lost TOP STOCK and VNINDEX breadth with it. KBS lists the same
        # 405 HOSE stocks (checked that day) under "HOSE" where VCI says "HSX".
        from vnstock.explorer.vci.listing import Listing as VciListing

        try:
            return VciListing(show_log=False).symbols_by_exchange(show_log=False)
        except Exception:
            from vnstock.explorer.kbs.listing import Listing as KbsListing

            rows = KbsListing(show_log=False).symbols_by_exchange(show_log=False)
            return rows.assign(
                exchange=rows["exchange"].replace({"HOSE": "HSX"}),
                type=rows["type"].str.upper(),
                source="VNSTOCK_KBS",
            )

    @staticmethod
    def _fetch_index_dchart_sync(symbol: str, start: str, end: str, interval: str) -> list[dict[str, Any]]:
        """Index bars from VNDirect's public chart feed, in the row shape VCI's history has.

        Reachable from Railway egress that Vietcap's CDN refuses, and it carries all four
        overview indices - KBS has VN30 and VNINDEX but not VNFINLEAD or VNDIAMOND. Prices
        matched Vietcap's to the cent on 2026-09-30 (VNFINLEAD 2778.42, VN30 1917.86); daily
        volume did not (VN30 67.2M against 96.0M, matched orders only), so daily bars carry
        no volume rather than a figure on a different basis.
        """
        import requests

        resolution = {"1D": "D", "5m": "5"}[interval]
        begin = datetime.combine(date.fromisoformat(start), datetime.min.time(), VN_TZ)
        finish = datetime.combine(date.fromisoformat(end), datetime.max.time(), VN_TZ)
        response = requests.get(
            _DCHART_HISTORY_URL,
            params={
                "resolution": resolution, "symbol": symbol,
                "from": int(begin.timestamp()), "to": int(finish.timestamp()),
            },
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=15,
        )
        response.raise_for_status()
        data = response.json()
        if data.get("s") != "ok":
            return []
        rows = []
        for stamp, open_, high, low, close, volume in zip(
            data.get("t") or [], data.get("o") or [], data.get("h") or [],
            data.get("l") or [], data.get("c") or [], data.get("v") or [],
        ):
            moment = datetime.fromtimestamp(int(stamp), VN_TZ)
            rows.append({
                "time": moment.date().isoformat() if interval == "1D" else moment.strftime("%Y-%m-%d %H:%M:%S"),
                "open": open_, "high": high, "low": low, "close": close,
                "volume": None if interval == "1D" else volume,
            })
        return rows

    @staticmethod
    def _fetch_group_sync(group: str) -> Any:
        # KBS first. It serves the VN30 and covered-warrant groups - the CW list matched
        # VCI's 328 symbols exactly - and it is reachable when Vietcap is not: VCI refuses
        # some Railway egress, and around 06:00 ICT on 2026-09-30 it failed from everywhere,
        # leaving the realtime universe on its 30-symbol fallback through three restarts.
        # VCI stays the fallback for groups KBS does not carry (VNFINLEAD, VNDIAMOND). The
        # universe keeps its VNSTOCK_VCI_CURRENT_GROUPS identifier; it names the snapshot
        # kind, not the vendor that answered.
        from vnstock.explorer.kbs.listing import Listing as KbsListing

        try:
            return KbsListing(show_log=False).symbols_by_group(group=group, show_log=False)
        except Exception:
            from vnstock.explorer.vci.listing import Listing as VciListing

            return VciListing(show_log=False).symbols_by_group(group=group, show_log=False)

    @staticmethod
    def _fetch_fundamentals_sync(symbol: str) -> Any:
        from vnstock.explorer.vci.company import Company

        return Company(symbol, show_log=False).ratio_summary()

    @staticmethod
    def _fetch_income_statement_sync(symbol: str) -> Any:
        """Read the public Vietcap quarterly income statement exposed by Vnstock.

        The returned dataframe is transposed: one row per statement item and one column
        per quarter. Keeping the provider output intact here lets the normalization below
        preserve exact reporting periods and distinguish a missing item from a zero.
        """
        from vnstock.explorer.vci.financial import Finance

        return Finance(
            symbol, period="quarter", get_all=True, show_log=False
        ).income_statement(
            period="quarter", lang="en", dropna=False, show_log=False
        )

    # ------------------------------ live polling -----------------------------
    def _quote_poll_interval(self, now: datetime | None = None) -> float:
        """Seconds between price-board polls at `now`.

        Every other poller here already idles when the market closes. This one read the
        whole board back to back around the clock, which made it the backend's entire
        off-hours CPU floor (~0.075 vCPU) on a host that bills CPU by the second. A full
        board is five requests and ~135 ms of parsing, and its ~870 events then go
        through the market state. Overnight and on closed days the board cannot change,
        so it is read every few minutes instead. Health is unaffected because it never
        reports the feed fresh outside a session.
        """
        cur = (now or market_session.get_vn_now()).astimezone(VN_TZ)
        if is_trading_day(cur.date()) and _BOARD_WATCH_START <= cur.time() < _BOARD_WATCH_END:
            return self._quote_interval
        return self._idle_quote_interval

    async def _run_quote_poll(self, generation: int) -> None:
        while self._connected and generation == self._generation:
            started = time.monotonic()
            try:
                if self._active_symbols:
                    await self._poll_quotes_once(generation)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the paced poller must survive vendor faults
                logger.debug("Vnstock quote poll unavailable: %s", type(exc).__name__)
            # Wait for the next poll in short steps. An idle wait is minutes long, and the
            # window opening at 08:00 has to cut it short. Inside the window this is one
            # sleep, exactly as before.
            while self._connected and generation == self._generation:
                remaining = self._quote_poll_interval() - (time.monotonic() - started)
                if remaining <= _IDLE_WAKE_SECONDS:
                    await asyncio.sleep(max(0.2, remaining))
                    break
                await asyncio.sleep(_IDLE_WAKE_SECONDS)

    async def _poll_quotes_once(self, generation: int | None = None) -> int:
        symbols = list(self._active_symbols)
        if not symbols:
            return 0
        rows = list((await self._board_rows(symbols, "stream", max_age=0.0)).values())
        if generation is not None and generation != self._generation:
            return 0
        self._last_board_check_monotonic = time.monotonic()
        emitted = 0
        valid_rows = 0
        for row in rows:
            symbol = str(row.get("symbol") or row.get("SB") or "").strip().upper()
            if symbol not in symbols:
                continue
            session = _date_text(row.get("TD") or row.get("trading_date"))
            stamp = _iso_timestamp(row.get("time"), session_date=session)
            if stamp is None:
                stamp = _iso_timestamp(row.get("IT"), session_date=session)
            # An HTTP response that proves only the session can refresh REF/bands through
            # get_session_reference_data, but it cannot be ordered against push data. Do
            # not let an undated board response overwrite a newer SSI observation.
            if stamp is None:
                continue
            stamp_ms: int | None = None
            stamp_dt = datetime.fromisoformat(stamp)
            stamp_ms = int(stamp_dt.timestamp() * 1000)
            valid_rows += 1
            self._last_data_at_ms = max(self._last_data_at_ms or 0, stamp_ms)
            self._last_book_at_ms = max(self._last_book_at_ms or 0, stamp_ms)
            self._last_data_session = max(self._last_data_session or "", session or "") or None
            phase = market_session.get_market_phase(stamp_dt).value
            is_auction = phase in {"ATO", "ATC"}
            # SSI is the low-latency auction source.  KBS remains a fallback only for
            # symbols not yet observed on the current realtime socket.
            if is_auction:
                trade_event = (
                    None
                    if symbol in self._realtime_observed_symbols
                    else self._auction_event(row, symbol, session, stamp, phase)
                )
            else:
                trade_event = self._trade_event(row, symbol, session, stamp)
            book_event = self._book_event(row, symbol, session, stamp)
            if is_auction and book_event is not None:
                book_event["MarketStatus"] = phase
            if self._callback is not None and trade_event is not None:
                self._callback("auction" if is_auction else "trade", trade_event, symbol)
                emitted += 1
                if (
                    not is_auction
                    and stamp_ms is not None
                    and _finite(row.get("close_price")) not in (None, 0)
                ):
                    self._last_trade_at_ms = max(self._last_trade_at_ms or 0, stamp_ms)
            if self._callback is not None and book_event is not None:
                self._callback("bidask", book_event, symbol)
                emitted += 1
        if valid_rows:
            self._last_board_data_monotonic = time.monotonic()
        self._notify_status()
        return emitted

    @staticmethod
    def _trade_event(row: dict[str, Any], symbol: str, session: str | None, stamp: str | None) -> dict[str, Any] | None:
        if not session:
            return None
        percent_change = _finite(row.get("percent_change"))
        return {
            "Ticker": symbol,
            "Close": _finite(row.get("close_price")),
            "Reference": _finite(row.get("reference_price")),
            "CeilingPrice": _finite(row.get("ceiling_price")),
            "FloorPrice": _finite(row.get("floor_price")),
            "Open": _finite(row.get("open_price")),
            "High": _finite(row.get("high_price")),
            "Low": _finite(row.get("low_price")),
            "AveragePrice": _finite(row.get("average_price")),
            "Change": _finite(row.get("price_change")),
            "PercentPriceChange": percent_change / 100.0 if percent_change is not None else None,
            "TotalMatchVolume": _integer(row.get("volume_accumulated")),
            "TotalMatchValue": _finite(row.get("total_value")),
            "ForeignBuyVolume": _integer(row.get("foreign_buy_volume")),
            "ForeignSellVolume": _integer(row.get("foreign_sell_volume")),
            "ForeignRoom": _integer(row.get("foreign_room")),
            "TradingDate": session,
            "Timestamp": stamp,
            "MarketStatus": row.get("market_status") or row.get("MS"),
            "_synthetic_session_snapshot": True,
            "_provider_source": "VNSTOCK_KBS_PRICE_BOARD",
        }

    @staticmethod
    def _auction_event(
        row: dict[str, Any], symbol: str, session: str | None,
        stamp: str | None, phase: str,
    ) -> dict[str, Any] | None:
        if not session:
            return None
        percent_change = _finite(row.get("percent_change"))
        quantity = None
        for key in ("match_volume", "matched_volume", "volume_last", "last_volume"):
            quantity = _integer(row.get(key))
            if quantity is not None:
                break
        return {
            "Ticker": symbol,
            "IndicativePrice": _finite(row.get("close_price")),
            "IndicativeVolume": quantity,
            "Change": _finite(row.get("price_change")),
            "PercentPriceChange": percent_change / 100.0 if percent_change is not None else None,
            "TradingDate": session,
            "Timestamp": stamp,
            "MarketStatus": phase,
            # KBS does not consistently expose auction quantity.  Preserve a quantity
            # already received from SSI instead of clearing it with a partial fallback.
            "_full_auction_snapshot": False,
            "_synthetic_session_snapshot": True,
            "_provider_source": "VNSTOCK_KBS_PRICE_BOARD",
        }

    @staticmethod
    def _book_event(row: dict[str, Any], symbol: str, session: str | None, stamp: str | None) -> dict[str, Any] | None:
        if not session:
            return None
        return {
            "Ticker": symbol,
            "Best1Bid": _finite(row.get("bid_price_1")),
            "Best1BidVolume": _integer(row.get("bid_vol_1")),
            "Best2Bid": _finite(row.get("bid_price_2")),
            "Best2BidVolume": _integer(row.get("bid_vol_2")),
            "Best3Bid": _finite(row.get("bid_price_3")),
            "Best3BidVolume": _integer(row.get("bid_vol_3")),
            "Best1Ask": _finite(row.get("ask_price_1")),
            "Best1AskVolume": _integer(row.get("ask_vol_1")),
            "Best2Ask": _finite(row.get("ask_price_2")),
            "Best2AskVolume": _integer(row.get("ask_vol_2")),
            "Best3Ask": _finite(row.get("ask_price_3")),
            "Best3AskVolume": _integer(row.get("ask_vol_3")),
            "TradingDate": session,
            "Timestamp": stamp,
            "MarketStatus": row.get("market_status") or row.get("MS"),
            "_full_book_snapshot": True,
            "_provider_source": "VNSTOCK_KBS_PRICE_BOARD",
        }

    async def _run_tape_sweep(self, generation: int) -> None:
        cursor = 0
        while self._connected and generation == self._generation:
            symbols = list(self._active_symbols)
            if not symbols or not market_session.is_trading_active():
                await asyncio.sleep(2.0)
                continue
            symbol = symbols[cursor % len(symbols)]
            cursor += 1
            try:
                rows = _records(await self._call(
                    "tape", self._tape_fetcher, symbol, self._tape_page_size, key=symbol
                ))
                if generation == self._generation:
                    self._emit_confirmed_prints(symbol, rows)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the paced poller must survive vendor faults
                logger.debug("Vnstock tape poll unavailable: %s", type(exc).__name__)
            # SSI cung cấp lần khớp gần nhất theo realtime. KBS sweep chỉ là đường repair;
            # nhịp tối thiểu bốn giây/mã tránh universe 350 mã chiếm hết HTTP quota.
            await asyncio.sleep(max(4.0, self._tape_sweep / max(1, len(symbols))))

    def _emit_confirmed_prints(self, symbol: str, rows: list[dict[str, Any]]) -> None:
        normalized = self._normalize_confirmed_prints(symbol, rows)
        seen = self._seen_print_sets[symbol]
        order = self._seen_prints[symbol]
        for event in normalized:
            identity = event["TradeId"]
            if identity in seen:
                continue
            if len(order) == order.maxlen:
                seen.discard(order[0])
            order.append(identity)
            seen.add(identity)
            if self._callback is not None:
                self._callback("trade_print", event, symbol)

    @staticmethod
    def _normalize_confirmed_prints(
        symbol: str, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        current = reference_session_date().isoformat()
        normalized: list[dict[str, Any]] = []
        for row in rows:
            session = _date_text(row.get("trading_date")) or _date_text(row.get("time"))
            if session != current:
                continue
            stamp = _iso_timestamp(row.get("time"), session_date=session)
            price = _raw_price(symbol, row.get("price"), already_raw=False)
            volume = _integer(row.get("volume"))
            cumulative = _integer(row.get("accumulated_volume"))
            if stamp is None or price is None or price <= 0 or volume is None or volume <= 0:
                continue
            provider_id = str(row.get("id") or "")
            identity = "|".join(map(str, (session, stamp, price, volume, cumulative, provider_id)))
            normalized.append({
                "Ticker": symbol,
                "Close": price,
                "MatchVolume": volume,
                "TotalMatchVolume": cumulative,
                "TotalMatchValue": _finite(row.get("accumulated_value")),
                "Change": _raw_price(symbol, row.get("price_change"), already_raw=False),
                "TradingDate": session,
                "Timestamp": stamp,
                "Side": str(row.get("match_type") or "").lower() or None,
                "TradeId": identity,
                "_provider_source": "VNSTOCK_KBS_TAPE",
            })
        normalized.sort(key=lambda item: item["Timestamp"])
        return normalized

    async def get_confirmed_trade_prints(
        self, symbol: str, limit: int = 300
    ) -> list[dict[str, Any]]:
        sym = symbol.strip().upper()
        page_size = max(1, min(self._tape_page_size, int(limit)))
        rows = _records(await self._call("tape", self._tape_fetcher, sym, page_size, key=sym))
        return self._normalize_confirmed_prints(sym, rows)

    # ----------------------------- snapshots/history -------------------------
    async def _board_rows(
        self, symbols: list[str], scope: str, *, max_age: float | None = None
    ) -> dict[str, dict[str, Any]]:
        clean = sorted({s.strip().upper() for s in symbols if s.strip()})
        if not clean:
            return {}
        freshness = self._quote_interval if max_age is None else max(0.0, max_age)

        def cached() -> dict[str, dict[str, Any]] | None:
            if (
                time.monotonic() - self._board_cache_at <= freshness
                and set(clean).issubset(self._board_cache_requested)
            ):
                return {symbol: self._board_cache[symbol] for symbol in clean if symbol in self._board_cache}
            return None

        hit = cached()
        if hit is not None:
            return hit
        async with self._board_lock:
            hit = cached()
            if hit is not None:
                return hit
            mapped = await self._fetch_board(clean, scope)
            self._board_cache_at = time.monotonic()
            self._board_cache_requested = set(clean)
            self._board_cache = mapped
            return mapped

    async def _fetch_board(self, symbols: list[str], scope: str) -> dict[str, dict[str, Any]]:
        records: list[dict[str, Any]] = []
        # Keep request payloads bounded. The Vnstock API exposes a symbol-list
        # argument but does not document an unlimited list size.
        for offset in range(0, len(symbols), 100):
            records.extend(_records(await self._call(
                scope, self._board_fetcher, symbols[offset:offset + 100]
            )))
        return {
            str(row.get("symbol") or row.get("SB") or "").strip().upper(): row
            for row in records if str(row.get("symbol") or row.get("SB") or "").strip()
        }

    async def get_board_quotes(
        self, symbols: list[str], session_date: date
    ) -> dict[str, dict[str, Any]]:
        """This session's price-board quote for symbols outside the realtime stream.

        The stream carries the configured universe - VN30, the warrant underlyings and the
        warrants. Any other stock, NVL say, had nothing at all during a session, and the AI
        read the empty quote as "NVL has not traded yet" (2026-10-12). The KBS board lists
        every symbol. Each symbol's answer, a missing row included, is kept for
        `_BOARD_QUOTE_TTL` seconds: a watchlist re-reads every 30 s and the AI may ask
        several times in one answer. Rows stamped for another session are dropped.
        """
        clean = sorted({str(s).strip().upper() for s in symbols if str(s).strip()})
        now = time.monotonic()
        rows: dict[str, dict[str, Any] | None] = {}
        missing: list[str] = []
        for symbol in clean:
            hit = self._board_quote_cache.get(symbol)
            if hit is not None and now - hit[0] <= self._BOARD_QUOTE_TTL:
                rows[symbol] = hit[1]
            else:
                missing.append(symbol)
        if missing:
            # Its own scope, outside `_board_rows`: the stream's board poll neither waits
            # behind this nor loses its cache to it, and a failure here blocks only this.
            fetched = await self._fetch_board(missing, "board_quote")
            stamp = time.monotonic()
            for symbol in missing:
                rows[symbol] = fetched.get(symbol)
                self._board_quote_cache[symbol] = (stamp, rows[symbol])
        wanted = session_date.isoformat()
        return {
            symbol: _board_quote(row, wanted)
            for symbol, row in rows.items()
            if row is not None and _date_text(row.get("TD") or row.get("trading_date")) == wanted
        }

    async def get_session_reference_data(self, symbols: list[str], session_date: date) -> dict[str, dict[str, Any]]:
        rows = await self._board_rows(symbols, "session_reference")
        wanted = session_date.isoformat()
        result: dict[str, dict[str, Any]] = {}
        for symbol, row in rows.items():
            if _date_text(row.get("TD") or row.get("trading_date")) != wanted:
                continue
            result[symbol] = {
                "reference_price": _finite(row.get("reference_price")),
                "ceiling_price": _finite(row.get("ceiling_price")),
                "floor_price": _finite(row.get("floor_price")),
                "as_of": _iso_timestamp(row.get("time"), session_date=wanted),
                "session_date": wanted,
                "source": "VNSTOCK_KBS_PRICE_BOARD",
            }
        return result

    async def get_session_trade_snapshot(self, symbols: list[str], session_date: date) -> dict[str, dict[str, Any]]:
        rows = await self._board_rows(symbols, "session_snapshot")
        wanted = session_date.isoformat()
        result: dict[str, dict[str, Any]] = {}
        for symbol, row in rows.items():
            if _date_text(row.get("TD") or row.get("trading_date")) != wanted:
                continue
            result[symbol] = {
                "last_price": _finite(row.get("close_price")),
                "reference_price": _finite(row.get("reference_price")),
                "open_price": _finite(row.get("open_price")),
                "high_price": _finite(row.get("high_price")),
                "low_price": _finite(row.get("low_price")),
                "total_volume": _integer(row.get("volume_accumulated")),
                "trading_value": _finite(row.get("total_value")),
                "as_of": _iso_timestamp(row.get("time"), session_date=wanted),
                "session_date": wanted,
                "source": "VNSTOCK_KBS_PRICE_BOARD",
            }
        return result

    async def get_historical_bars(
        self,
        symbol: str,
        timeframe: str = "1D",
        from_date: str | None = None,
        to_date: str | None = None,
        adjusted: bool = True,
    ) -> list[HistoricalBar]:
        sym = symbol.strip().upper()
        normalized = timeframe.strip().lower()
        interval_map = {
            "1m": "1m", "1min": "1m", "5m": "5m", "5min": "5m",
            "15m": "15m", "15min": "15m", "30m": "30m", "30min": "30m",
            "1h": "1H", "60m": "1H", "1d": "1D", "d": "1D", "daily": "1D",
            "1w": "1W", "weekly": "1W", "1mth": "1M", "monthly": "1M",
        }
        interval = interval_map.get(normalized, "1D")
        default_days = 400 if interval == "1D" else 7
        end = to_date or market_session.get_vn_now().date().isoformat()
        start = from_date or (date.fromisoformat(end[:10]) - timedelta(days=default_days)).isoformat()
        requested_start = date.fromisoformat(start[:10])
        requested_end = date.fromisoformat(end[:10])

        # Neither source has an as-traded history. KBS and VCI both serve prices restated
        # for every corporate action up to the day of the call, and agree to within 0.5% on
        # almost every day (FPT on all of them). A past close matches what printed only
        # after the stock's latest action: HPG's 2025-12-01 close is 23,654 on both today,
        # which is no HOSE tick, while the tape printed 26,500 before the May 2026 dividends.
        #
        # So the ADJUSTED label is the truthful one for equities, and KBS serves it: it is
        # reachable from Railway, whose egress Vietcap refuses often enough that VCI cannot
        # be the chart's source, and it returns ~10 years in one call. VCI goes back to
        # listing but is left for indices, which KBS does not carry. CWs carry no corporate
        # actions, so their KBS series is as-traded and stays RAW.
        use_adjusted = bool(adjusted and not _is_cw(sym) and not _is_index(sym) and interval == "1D")
        source_name = "vci" if _is_index(sym) else "kbs"
        try:
            # Scoped by source. RAW bars come from KBS and ADJUSTED from VCI, and Vietcap refuses
            # some Railway egress outright; under one shared "history" scope each refusal
            # blocked every KBS chart fill for the next 60 seconds as well.
            rows = _records(await self._call(
                f"history_{source_name}", self._history_fetcher, sym, source_name, start, end, interval,
                key=sym,
            ))
        except Exception as exc:
            code = classify_provider_error(exc)
            if code == "AUTH_REQUIRED":
                raise HistoricalAuthError("Vnstock authentication is unavailable") from exc
            if code in ("ENTITLEMENT_EXPIRED", "DATASET_FORBIDDEN"):
                raise HistoricalEntitlementError("Vnstock historical dataset is unavailable") from exc
            if code == "RATE_LIMITED":
                raise HistoricalRateLimitError("Vnstock rate limit reached") from exc
            if code == "UPSTREAM_UNAVAILABLE":
                raise HistoricalTransportError("Vnstock historical transport is unavailable") from exc
            # vnstock raises ValueError for BOTH "no rows for this symbol and window"
            # (`Dữ liệu trống cho mã X với interval 1D.`) and for a parameter it will not
            # accept. Neither is fixed by sending the identical request again, so both are
            # answers rather than faults. Matching on the TYPE, not that Vietnamese string,
            # because the string is a third-party message that can be translated or reworded.
            if isinstance(exc, ValueError):
                raise HistoricalNoDataError(
                    f"Vnstock holds no {interval} data for {sym} over {start[:10]}..{end[:10]}"
                ) from exc
            raise HistoricalUpstreamError("Vnstock returned no usable historical data") from exc

        now_vn = market_session.get_vn_now()
        completed_day = latest_completed_trading_session(now_vn)
        bars: list[HistoricalBar] = []
        for row in rows:
            stamp = _iso_timestamp(row.get("time") or row.get("date"))
            day_text = _date_text(row.get("time") or row.get("date"))
            if not stamp or not day_text:
                continue
            day = date.fromisoformat(day_text)
            # Some Vnstock explorers return a small warm-up prefix outside the requested
            # range. The terminal contract is strict: callers must never receive bars they
            # did not request, especially across a display-session boundary.
            if day < requested_start or day > requested_end:
                continue
            open_price = _raw_price(sym, row.get("open"), already_raw=False)
            high_price = _raw_price(sym, row.get("high"), already_raw=False)
            low_price = _raw_price(sym, row.get("low"), already_raw=False)
            close_price = _raw_price(sym, row.get("close"), already_raw=False)
            volume = _finite(row.get("volume"))
            if (
                volume is None or open_price is None or high_price is None
                or low_price is None or close_price is None
            ):
                continue
            if interval == "1D":
                complete = day <= completed_day
                bar_date = day_text
            else:
                opened = datetime.fromisoformat(stamp).astimezone(timezone.utc)
                minutes = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1H": 60}.get(interval, 1)
                complete = intraday_bar_is_complete(opened, minutes, now_vn)
                bar_date = stamp
            price_basis = "ADJUSTED" if use_adjusted else "RAW"
            bars.append(HistoricalBar(
                date=bar_date,
                open=open_price, high=high_price, low=low_price, close=close_price,
                volume=volume,
                value=_finite(row.get("value") if row.get("value") is not None else row.get("va")),
                price_basis=price_basis,
                source=f"VNSTOCK_{source_name.upper()}",
                as_of=stamp,
                complete=complete,
                session_date=day_text,
                adjusted=use_adjusted,
            ))
        bars.sort(key=lambda bar: bar.date)
        return bars

    # -------------------------- profiles/fundamentals ------------------------
    async def _listing_rows(self) -> list[dict[str, Any]]:
        cached_at, rows = self._listing_cache
        if rows and time.monotonic() - cached_at < self._PROFILE_TTL:
            return rows
        rows = _records(await self._call("profiles", self._listing_fetcher))
        self._listing_cache = (time.monotonic(), rows)
        return rows

    async def get_stock_profiles(self, symbols: list[str]) -> list[dict[str, Any]]:
        wanted = {s.strip().upper() for s in symbols if s.strip()}
        rows = await self._listing_rows()
        result = []
        for row in rows:
            symbol = str(row.get("symbol") or "").strip().upper()
            if symbol not in wanted:
                continue
            exchange = str(row.get("exchange") or "").strip().upper()
            result.append({
                "symbol": symbol,
                "name": row.get("organ_name"),
                "short_name": row.get("organ_short_name"),
                "exchange": "HOSE" if exchange == "HSX" else exchange or None,
                "source": row.get("source") or "VNSTOCK_VCI",
            })
        return result

    async def _fundamental_rows(self, symbol: str) -> list[dict[str, Any]]:
        sym = symbol.strip().upper()
        cached = self._fundamental_cache.get(sym)
        if cached and time.monotonic() - cached[0] < self._FUNDAMENTAL_TTL:
            return cached[1]
        rows = _records(await self._call("fundamentals", self._fundamentals_fetcher, sym, key=sym))
        rows.sort(key=lambda row: (_integer(row.get("year") or row.get("year_report")) or 0, _integer(row.get("quarter")) or 0))
        self._fundamental_cache[sym] = (time.monotonic(), rows)
        return rows

    async def _income_statement_rows(self, symbol: str) -> list[dict[str, Any]]:
        sym = symbol.strip().upper()
        cached = self._income_statement_cache.get(sym)
        if cached and time.monotonic() - cached[0] < self._FUNDAMENTAL_TTL:
            return cached[1]
        rows = _records(await self._call(
            "income_statement", self._income_statement_fetcher, sym, key=sym
        ))
        self._income_statement_cache[sym] = (time.monotonic(), rows)
        return rows

    @staticmethod
    def _quarterly_statement_values(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Normalize Vnstock/Vietcap's transposed income statement by quarter.

        Vnstock returns one row per statement item and period columns such as
        ``2026-Q2``. Tests and alternate adapters may already return one row per period,
        so both shapes are accepted at this boundary.
        """
        if not rows:
            return {}

        def period_of(value: Any) -> str | None:
            match = re.fullmatch(r"(\d{4})-?Q([1-4])", str(value or "").upper())
            return f"{match.group(1)}Q{match.group(2)}" if match else None

        def normalized_id(value: Any) -> str:
            return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")

        aliases = {
            "revenue": (
                "net_sales", "net_revenue", "revenue", "sales",
                "total_operating_income", "operating_income",
            ),
            # Net profit attributable to the parent is the figure conventionally charted
            # by Vietnamese equity terminals. Fall back to consolidated after-tax profit.
            "net_profit": (
                "attributable_to_parent_company", "net_profit_attributable_to_parent",
                "net_income_attributable_to_parent", "net_profit_loss_after_tax",
                "profit_after_tax", "net_income",
            ),
            "gross_profit": ("gross_profit",),
            "eps": ("eps_basic_vnd", "basic_eps_vnd", "basic_eps", "eps"),
        }

        # Row-per-period shape, useful for injected adapters and future provider versions.
        by_period: dict[str, dict[str, Any]] = {}
        for row in rows:
            year = _integer(row.get("year") or row.get("year_report"))
            quarter = _integer(row.get("quarter"))
            period = period_of(row.get("period")) or (
                f"{year}Q{quarter}" if year and quarter in (1, 2, 3, 4) else None
            )
            if not period:
                continue
            values = by_period.setdefault(period, {})
            for field, names in aliases.items():
                for name in names:
                    value = _finite(row.get(name))
                    if value is not None:
                        values[field] = value
                        break

        # Transposed Vnstock shape: item_id + one column per quarter.
        item_rows: dict[str, dict[str, Any]] = {}
        period_columns: set[str] = set()
        for row in rows:
            item_id = normalized_id(row.get("item_id") or row.get("item_en") or row.get("item"))
            if item_id:
                item_rows[item_id] = row
            period_columns.update(
                str(key) for key in row if period_of(key) is not None
            )

        for source_period in period_columns:
            period = period_of(source_period)
            if period is None:
                continue
            values = by_period.setdefault(period, {})
            for field, names in aliases.items():
                for name in names:
                    row = item_rows.get(name)
                    value = _finite(row.get(source_period)) if row else None
                    # VCI uses zero for absent EPS in interim periods. Treat it as missing;
                    # an asserted zero EPS needs a source that distinguishes the two.
                    if field == "eps" and value == 0:
                        value = None
                    if value is not None:
                        values[field] = value
                        break
        return by_period

    async def get_stock_valuation(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for symbol in sorted({s.strip().upper() for s in symbols if s.strip()}):
            rows = await self._fundamental_rows(symbol)
            quarterly = [
                row for row in rows
                if _integer(row.get("quarter")) in (1, 2, 3, 4)
            ]
            latest = quarterly[-1] if quarterly else (rows[-1] if rows else {})
            year = _integer(latest.get("year") or latest.get("year_report"))
            quarter = _integer(latest.get("quarter"))
            result[symbol] = {
                "symbol": symbol,
                "pe": _finite(latest.get("pe")),
                "pb": _finite(latest.get("pb")),
                "as_of": f"{year}Q{quarter}" if year and quarter else None,
            }
        return result

    async def get_financial_ratios(self, symbol: str, quarters: int = 8) -> list[dict[str, Any]]:
        rows = await self._fundamental_rows(symbol)
        try:
            statement_values = self._quarterly_statement_values(
                await self._income_statement_rows(symbol)
            )
        except Exception as exc:  # noqa: BLE001 - ratios remain useful without statements
            logger.debug("Vnstock income statement unavailable for %s: %s", symbol, type(exc).__name__)
            statement_values = {}

        result_by_period: dict[str, dict[str, Any]] = {}
        for row in rows:
            year = _integer(row.get("year") or row.get("year_report"))
            quarter = _integer(row.get("quarter"))
            if not year or quarter not in (1, 2, 3, 4):
                continue
            period = f"{year}Q{quarter}"
            result_by_period[period] = {
                "period": period, "year": year, "quarter": quarter,
                "revenue": None, "net_profit": None, "eps": None,
                "ebit": _finite(row.get("ebit")),
                "net_margin": _finite(row.get("after_tax_profit_margin")),
                "roe": _finite(row.get("roe")), "roa": _finite(row.get("roa")),
                "roic": _finite(row.get("roic")),
                "gross_margin": _finite(row.get("gross_margin")),
                "ratio_source": "VNSTOCK_VCI_RATIO_SUMMARY",
            }

        for period, statement in statement_values.items():
            match = re.fullmatch(r"(\d{4})Q([1-4])", period)
            if match is None:
                continue
            item = result_by_period.setdefault(period, {
                "period": period,
                "year": int(match.group(1)),
                "quarter": int(match.group(2)),
                "revenue": None, "net_profit": None, "eps": None,
                "ebit": None, "net_margin": None, "roe": None, "roa": None,
                "roic": None, "gross_margin": None, "ratio_source": None,
            })
            for field in ("revenue", "net_profit", "eps"):
                if statement.get(field) is not None:
                    item[field] = statement[field]
            revenue = _finite(statement.get("revenue"))
            net_profit = _finite(statement.get("net_profit"))
            gross_profit = _finite(statement.get("gross_profit"))
            if item.get("net_margin") is None and revenue not in (None, 0) and net_profit is not None:
                item["net_margin"] = net_profit / revenue
            if item.get("gross_margin") is None and revenue not in (None, 0) and gross_profit is not None:
                item["gross_margin"] = gross_profit / revenue
            item["statement_source"] = "VNSTOCK_VCI_INCOME_STATEMENT"

        ordered = sorted(
            result_by_period.values(), key=lambda item: (item["year"], item["quarter"])
        )
        return ordered[-max(1, quarters):]

    # ------------------------------- overview --------------------------------
    async def _group_symbols(self, group: str) -> list[str]:
        cached = self._group_cache.get(group)
        if cached and time.monotonic() - cached[0] < self._PROFILE_TTL:
            return cached[1]
        value = await self._call(
            f"overview_group_{group.lower()}", self._group_fetcher, group
        )
        if hasattr(value, "tolist"):
            value = value.tolist()
        symbols = sorted({str(item).strip().upper() for item in (value or []) if str(item).strip()})
        if not symbols:
            raise ValueError(f"empty constituent group: {group}")
        self._group_cache[group] = (time.monotonic(), symbols)
        self._group_provenance[group] = {
            "source": "VNSTOCK_VCI_SYMBOLS_BY_GROUP",
            "effective_from": None,
            "valid_through": None,
        }
        return symbols

    async def get_current_warrant_terms(
        self, *, session_date: str | None = None, force_refresh: bool = False
    ) -> dict[str, dict[str, Any]]:
        """Return current effective terms for all trading CWs.

        Vnstock owns listing membership and realtime delivery. VNDirect finfo is queried
        once per refresh window only to enrich that membership with auditable contract
        terms; it never creates an independent stream or SDK session.
        """
        from app.instruments.providers.vndirect_terms_provider import (
            fetch_current_warrant_terms,
            load_bundled_current_warrant_terms,
        )

        session = session_date or reference_session_date().isoformat()
        cached_at, cached_session, cached = self._warrant_terms_cache
        if (
            not force_refresh
            and cached
            and cached_session == session
            and time.monotonic() - cached_at < self._PROFILE_TTL
        ):
            return cached
        try:
            terms = await fetch_current_warrant_terms(
                session,
                base_url=settings.VNDIRECT_FINFO_BASE_URL,
            )
        except Exception as exc:  # noqa: BLE001 - bundled terms keep startup truthful
            terms = load_bundled_current_warrant_terms(session)
            if not terms:
                raise
            logger.warning(
                "Current CW terms endpoint unavailable (%s); using %d bundled terms.",
                type(exc).__name__,
                len(terms),
            )
        self._warrant_terms_cache = (time.monotonic(), session, terms)
        return terms

    async def get_realtime_universe_snapshot(
        self, *, force_refresh: bool = False
    ) -> dict[str, Any]:
        """Khám phá đầy đủ danh sách mã VN30 và CW hiện hành."""
        if force_refresh:
            self._group_cache.pop("VN30", None)
            self._group_cache.pop("CW", None)
            self._group_provenance.pop("VN30", None)
            self._group_provenance.pop("CW", None)

        vn30 = await self._group_symbols("VN30")
        covered_warrants = await self._group_symbols("CW")
        if len(vn30) != 30:
            raise ValueError(f"VN30 discovery returned {len(vn30)} symbols")
        if not covered_warrants:
            raise ValueError("covered-warrant discovery returned no symbols")

        now = market_session.get_vn_now()
        return {
            "vn30_symbols": vn30,
            "covered_warrant_symbols": covered_warrants,
            "as_of": now.isoformat(),
            "session_date": reference_session_date(now).isoformat(),
            "source": "VNSTOCK_VCI_CURRENT_GROUPS",
            "provenance": {
                "VN30": dict(self._group_provenance.get("VN30", {})),
                "CW": dict(self._group_provenance.get("CW", {})),
            },
        }

    def _bundled_group_symbols(self, group: str, session: str) -> list[str]:
        try:
            session_day = date.fromisoformat(session)
        except ValueError:
            return []
        for record in _BUNDLED_INDEX_CONSTITUENTS.get(group, []):
            try:
                effective = date.fromisoformat(str(record["effective_from"]))
                valid_through = date.fromisoformat(str(record["valid_through"]))
            except (KeyError, TypeError, ValueError):
                continue
            if not effective <= session_day <= valid_through:
                continue
            symbols = sorted({
                str(symbol).strip().upper()
                for symbol in record.get("symbols", [])
                if str(symbol).strip()
            })
            if symbols:
                self._group_provenance[group] = {
                    "source": record.get("source"),
                    "source_url": record.get("source_url"),
                    "effective_from": effective.isoformat(),
                    "valid_through": valid_through.isoformat(),
                    "fallback": True,
                }
                return symbols
        return []

    async def _safe_group_symbols(self, group: str, session: str) -> list[str]:
        try:
            return await self._group_symbols(group)
        except Exception as exc:  # noqa: BLE001 - component failure stays scoped
            logger.debug("Vnstock overview group %s unavailable: %s", group, type(exc).__name__)
            cached = self._group_cache.get(group)
            if cached and cached[1]:
                self._group_provenance.setdefault(group, {
                    "source": "RUNTIME_GROUP_CACHE",
                    "effective_from": None,
                    "valid_through": None,
                })
                return list(cached[1])
            # The fallback is limited to the real provider adapter. Tests and alternate
            # callers that inject a group source retain strict failure scoping.
            if self._uses_default_group_fetcher:
                return self._bundled_group_symbols(group, session)
            return []

    async def _safe_listing_rows(self) -> list[dict[str, Any]]:
        try:
            return await self._listing_rows()
        except Exception as exc:  # noqa: BLE001 - component failure stays scoped
            logger.debug("Vnstock overview listing unavailable: %s", type(exc).__name__)
            return list(self._listing_cache[1])

    async def _safe_index_history(
        self, symbol: str, start: str, end: str, interval: str
    ) -> tuple[list[dict[str, Any]], float | None, str | None]:
        """Index OHLCV for the overview: Vietcap, else VNDirect's chart feed, else this
        session's last good answer. Returns the rows, the wall-clock time they were fetched
        when they were carried (None when fresh), and the source that answered.

        Vietcap's CDN refuses some Railway egress IPs outright; on such a container every
        call here failed for the container's whole life (2026-09-30: 3 of 4 deploys), and a
        redeploy was the only cure. The second source keeps the cards live meanwhile.

        One VCI read timeout used to cost a card everything that call carried until the
        next refresh. There were four such timeouts on the morning of 2026-09-30; the one at
        11:03 ICT hit the VNFINLEAD daily call, and the card lost its price, change, volume
        and reference. Without the reference its sparkline fell back to a bare min/max fit
        with no baseline, a grey zigzag. The prior close cannot change within a session and
        the intraday bars only ever grow, so the last answer for the same session is still
        right, merely not the newest. Another session's rows are never carried: `end` is
        the session, and it is part of what is remembered.
        """
        key = (symbol, interval)
        attempts: list[tuple[str, str, Callable[..., Any], tuple[Any, ...]]] = [(
            "VNSTOCK_VCI", f"overview_index_{symbol.lower()}_{interval.lower()}",
            self._history_fetcher, (symbol, "vci", start, end, interval),
        )]
        if self._index_fallback_fetcher is not None:
            attempts.append((
                "VNDIRECT_DCHART", f"overview_index_fallback_{symbol.lower()}_{interval.lower()}",
                self._index_fallback_fetcher, (symbol, start, end, interval),
            ))
        for source, scope, fetcher, args in attempts:
            try:
                rows = _records(await self._call(scope, fetcher, *args))
            except Exception as exc:  # noqa: BLE001 - one index cannot erase its peers
                logger.debug("Overview %s %s from %s unavailable: %s", symbol, interval, source, type(exc).__name__)
                continue
            if rows:
                self._index_history_last_good[key] = (end, time.time(), rows, source)
                return rows, None, source
        last = self._index_history_last_good.get(key)
        if last is not None and last[0] == end:
            return list(last[2]), last[1], last[3]
        return [], None, None

    @staticmethod
    def _market_state(price: float | None, reference: float | None, ceiling: float | None, floor: float | None) -> str:
        if price is None:
            return "UNAVAILABLE"
        if ceiling is not None and math.isclose(price, ceiling):
            return "CEILING"
        if floor is not None and math.isclose(price, floor):
            return "FLOOR"
        if reference is not None and math.isclose(price, reference):
            return "REFERENCE"
        if reference is not None:
            return "UP" if price > reference else "DOWN"
        return "UNAVAILABLE"

    async def get_market_overview(
        self,
        cw_symbols: list[str],
        *,
        cw_quotes: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Market-wide strip. `cw_quotes` carries live covered-warrant values from the
        caller's canonical state.

        The KBS price board returns `volume_accumulated` and `close_price` as literal 0 for
        every covered warrant while giving stocks real figures - verified on 2026-09-23,
        where the board reported 0 for CACB2606 at the same moment the dashboard held
        740,700 for it from the realtime feed. So every CW was dropped by the zero-volume
        guard and TOP COVERED WARRANTS TRADING VOLUME rendered DATA UNAVAILABLE all session.

        The guard is right - a zero-volume board row IS a placeholder - and the board is
        right for stocks. It simply is not a source of covered-warrant volume, so the caller
        supplies those from where the rest of the app already reads them. Absent the map,
        the board path still applies, which keeps every other caller working.
        """
        cached_at, cached = self._overview_cache
        phase = market_session.get_market_phase().value
        if (
            cached and time.monotonic() - cached_at < self._OVERVIEW_TTL
            and self._overview_cache_phase == phase
        ):
            return cached
        session = reference_session_date().isoformat()
        reference_only = phase == "PRE_OPEN"
        index_symbols = ["VN30", "VNINDEX", "VNFINLEAD", "VNDIAMOND"]
        groups = {
            "VN30": await self._safe_group_symbols("VN30", session),
            "VNINDEX": [str(row.get("symbol")).upper() for row in await self._safe_listing_rows()
                        if str(row.get("exchange") or "").upper() == "HSX" and str(row.get("type") or "").upper() == "STOCK"],
            "VNFINLEAD": await self._safe_group_symbols("VNFINLEAD", session),
            "VNDIAMOND": await self._safe_group_symbols("VNDIAMOND", session),
        }
        board_symbols = sorted(set(groups["VNINDEX"]) | {s.upper() for s in cw_symbols})
        board_carried: float | None = None
        try:
            board = await self._board_rows(board_symbols, "overview_board")
        except Exception as exc:  # noqa: BLE001 - index cards can still be returned
            logger.debug("Vnstock overview board unavailable: %s", type(exc).__name__)
            board = {}
        if board:
            self._overview_board_last_good = (session, time.time(), board)
        elif (last_board := self._overview_board_last_good) is not None and last_board[0] == session:
            # Same reasoning as the index series: this session's last good board, marked
            # carried, rather than a refresh with no breadth, leaders or turnover at all.
            # valid_row() below still rejects any row stamped for another session.
            board, board_carried = last_board[2], last_board[1]

        def valid_row(symbol: str) -> dict[str, Any] | None:
            row = board.get(symbol)
            return row if row and _date_text(row.get("TD") or row.get("trading_date")) == session else None

        def leaders(
            symbols: list[str], *, live: dict[str, dict[str, Any]] | None = None
        ) -> list[dict[str, Any]]:
            values = []
            for symbol in symbols:
                supplied = (live or {}).get(symbol)
                if supplied is not None:
                    source = "REALTIME_MARKET_STATE"
                    volume = _finite(supplied.get("total_volume"))
                    price = _finite(supplied.get("last_price"))
                    ref = _finite(supplied.get("reference_price"))
                    ceiling = _finite(supplied.get("ceiling_price"))
                    floor = _finite(supplied.get("floor_price"))
                    # Through the normalizer, never raw: the realtime feed stamps epoch
                    # milliseconds while every other row here carries an ISO string, and
                    # the dashboard slices this value as text.
                    as_of = _iso_timestamp(supplied.get("as_of"), session_date=session)
                else:
                    row = valid_row(symbol)
                    if row is None:
                        continue
                    source = "VNSTOCK_KBS_PRICE_BOARD"
                    volume = _finite(row.get("volume_accumulated"))
                    price = _finite(row.get("close_price"))
                    ref = _finite(row.get("reference_price"))
                    ceiling = _finite(row.get("ceiling_price"))
                    floor = _finite(row.get("floor_price"))
                    as_of = _iso_timestamp(row.get("time"), session_date=session)
                # A zero-volume row is only a pre-open placeholder. Ranking it fabricated a
                # top-five table from whichever zero happened to arrive first and made an
                # empty new session look active. It is also exactly what the KBS board
                # reports for EVERY covered warrant, which is why they now come from `live`.
                if volume is None or volume <= 0:
                    continue
                if price is not None and price <= 0:
                    price = None
                values.append({
                    "symbol": symbol, "volume": volume, "price": price, "reference": ref,
                    "ceiling": ceiling, "floor": floor,
                    "market_state": self._market_state(price, ref, ceiling, floor),
                    "as_of": as_of,
                    "session_date": session,
                    "provenance": {
                        "price": {"source": source, "session_date": session},
                        "volume": {"source": source, "session_date": session},
                        "bands": {"source": source, "session_date": session},
                    },
                })
            return sorted(values, key=lambda item: item["volume"], reverse=True)[:5]

        indices = []
        start = (date.fromisoformat(session) - timedelta(days=7)).isoformat()
        for symbol in index_symbols:
            daily_rows, daily_carried, daily_source = await self._safe_index_history(
                symbol, start, session, "1D"
            )
            intraday_rows, intraday_carried, intraday_source = await self._safe_index_history(
                symbol, session, session, "5m"
            )
            daily: list[tuple[dict[str, Any], str]] = []
            for row in daily_rows:
                day = _date_text(row.get("time"))
                if day is not None:
                    daily.append((row, day))
            daily.sort(key=lambda item: item[1])
            current = next((r for r, day in reversed(daily) if day == session), None)
            previous = next((r for r, day in reversed(daily) if day < session), None)
            price = None if reference_only else _finite((current or {}).get("close"))
            if price is not None and price <= 0:
                price = None
            reference = _finite((previous or {}).get("close"))
            change = price - reference if price is not None and reference is not None else None
            members = [] if reference_only else [valid_row(member) for member in groups[symbol]]
            members = [row for row in members if row is not None]
            states = [self._market_state(_finite(r.get("close_price")), _finite(r.get("reference_price")), _finite(r.get("ceiling_price")), _finite(r.get("floor_price"))) for r in members]
            # VCI's index OHLCV currently omits traded value even though its daily row
            # carries the cumulative volume.  KBS board rows expose raw-VND
            # ``total_value`` for every constituent, so a complete, session-matched
            # constituent set is an authoritative fallback for index turnover.  Do not
            # publish a partial sum as the full index value.
            direct_trading_value = None
            for key in ("value", "va", "trading_value", "total_value"):
                direct_trading_value = _finite((current or {}).get(key))
                if direct_trading_value is not None:
                    break
            constituent_trading_values = [
                value
                for row in members
                if (value := _finite(row.get("total_value"))) is not None
            ]
            sparkline = []
            for row in ([] if reference_only else intraday_rows):
                if _date_text(row.get("time")) != session:
                    continue
                point_stamp = _iso_timestamp(row.get("time"))
                point_value = _finite(row.get("close"))
                if point_stamp and point_value is not None:
                    sparkline.append({"timestamp": point_stamp, "value": point_value, "reference": reference, "volume": _finite(row.get("volume"))})
            price_carried, price_source = daily_carried, daily_source
            if daily_carried is not None and intraday_carried is None and sparkline:
                # The daily answer is an earlier refresh's; the bar just fetched is the
                # index now. The reference it carried cannot have moved.
                price = sparkline[-1]["value"]
                change = price - reference if reference is not None else None
                price_carried, price_source = None, intraday_source
            as_of = sparkline[-1]["timestamp"] if sparkline else (
                None if reference_only else _iso_timestamp((current or {}).get("time"))
            )
            expected_members = len(groups[symbol])
            breadth_coverage = len(members) / expected_members if expected_members else 0.0
            has_breadth = bool(members)
            complete_breadth = bool(expected_members and len(members) == expected_members)
            complete_constituent_value = bool(
                complete_breadth
                and len(constituent_trading_values) == expected_members
            )
            if reference_only:
                trading_value = None
            elif direct_trading_value is not None:
                trading_value = direct_trading_value
            elif complete_constituent_value:
                trading_value = sum(constituent_trading_values)
            else:
                trading_value = None
            trading_value_source = (
                "VNSTOCK_VCI" if direct_trading_value is not None
                else "DERIVED_VNSTOCK_KBS_CONSTITUENTS"
            )
            constituent_value_stamps = [
                stamp for row in members
                if _finite(row.get("total_value")) is not None
                and (stamp := _iso_timestamp(row.get("time"), session_date=session)) is not None
            ]
            trading_value_as_of = (
                as_of if direct_trading_value is not None
                else max(constituent_value_stamps, default=None)
            )
            index_volume = None if reference_only else _finite((current or {}).get("volume"))
            if reference_only:
                totals_availability = "UNAVAILABLE"
            elif index_volume is not None and trading_value is not None:
                totals_availability = "AVAILABLE"
            elif index_volume is not None or trading_value is not None:
                totals_availability = "PARTIAL"
            else:
                totals_availability = "UNAVAILABLE"
            carried = {
                "DAILY_CARRIED_FORWARD": daily_carried,
                "INTRADAY_CARRIED_FORWARD": None if reference_only else intraday_carried,
                "BOARD_CARRIED_FORWARD": board_carried if has_breadth else None,
            }
            used = {daily_source} | (set() if reference_only else {intraday_source})
            from_fallback = "VNDIRECT_DCHART" in used
            availability = (
                "AVAILABLE" if price is not None and sparkline and complete_breadth
                and not any(stamp is not None for stamp in carried.values()) and not from_fallback
                else "PARTIAL" if price is not None or reference is not None or has_breadth else "UNAVAILABLE"
            )
            # No constituent rows is unknown breadth, not a market where nothing moved: these
            # were 0s, which rendered as "0 (0) - 0 - 0 (0)" whenever the board call failed.
            no_breadth = reference_only or not has_breadth
            advancing = None if no_breadth else states.count("UP")
            ceiling_count = None if no_breadth else states.count("CEILING")
            unchanged = None if no_breadth else states.count("REFERENCE")
            declining = None if no_breadth else states.count("DOWN")
            floor_count = None if no_breadth else states.count("FLOOR")
            indices.append({
                "symbol": symbol, "value": price, "change": change,
                "change_percent": change / reference * 100 if change is not None and reference else None,
                "reference": reference,
                "volume": index_volume,
                "trading_value": trading_value,
                "advancing": advancing, "ceiling": ceiling_count,
                "unchanged": unchanged, "declining": declining,
                "floor": floor_count, "as_of": as_of, "session_date": session,
                "breadth_observed": len(members), "breadth_expected": expected_members,
                "breadth_coverage": breadth_coverage,
                "update_mode": "POLLED", "sparkline": sparkline, "availability": availability,
                "partial_reasons": (["PRE_OPEN_REFERENCE_ONLY"] if reference_only else []) + [reason for reason, missing in (
                    ("PRICE_UNAVAILABLE", price is None), ("REFERENCE_UNAVAILABLE", reference is None),
                    ("INTRADAY_UNAVAILABLE", not sparkline),
                    ("BREADTH_UNAVAILABLE", not has_breadth),
                    ("BREADTH_PARTIAL", has_breadth and not complete_breadth),
                    ("TRADING_VALUE_UNAVAILABLE", not reference_only and trading_value is None),
                ) if missing] + [reason for reason, stamp in carried.items() if stamp is not None]
                + (["INDEX_FALLBACK_SOURCE"] if from_fallback else []),
                "provenance": {
                    "price": {"source": price_source or "VNSTOCK_VCI", "as_of": as_of, "session_date": session,
                              "carried_from": _iso_timestamp(None if price is None else price_carried)},
                    "reference": {"source": f"{daily_source or 'VNSTOCK_VCI'}_PRIOR_CLOSE", "as_of": None,
                                  "session_date": session,
                                  "observed_session_date": max((day for _, day in daily if day < session), default=None),
                                  "carried_from": _iso_timestamp(daily_carried)},
                    "totals": {
                        "source": "VNSTOCK_VCI" if direct_trading_value is not None
                        else "MIXED_VNSTOCK_VCI_KBS_CONSTITUENTS",
                        "as_of": as_of, "session_date": session,
                        "availability": totals_availability,
                        "volume": {
                            "source": daily_source or "VNSTOCK_VCI", "as_of": as_of,
                            "availability": "AVAILABLE" if index_volume is not None else "UNAVAILABLE",
                            "carried_from": _iso_timestamp(
                                None if index_volume is None else daily_carried
                            ),
                        },
                        "trading_value": {
                            "source": trading_value_source, "as_of": trading_value_as_of,
                            "availability": "AVAILABLE" if trading_value is not None else "UNAVAILABLE",
                            "observed": len(constituent_trading_values)
                            if direct_trading_value is None else None,
                            "expected": expected_members if direct_trading_value is None else None,
                            "carried_from": _iso_timestamp(
                                None if trading_value is None
                                else daily_carried if direct_trading_value is not None
                                else board_carried
                            ),
                        },
                    },
                    "breadth": {"source": "DERIVED_VNSTOCK_KBS_CONSTITUENTS", "as_of": as_of,
                                "session_date": session,
                                "availability": "AVAILABLE" if complete_breadth else "PARTIAL" if has_breadth else "UNAVAILABLE",
                                "observed": len(members), "expected": expected_members,
                                "constituents": self._group_provenance.get(symbol),
                                "carried_from": _iso_timestamp(carried["BOARD_CARRIED_FORWARD"])},
                    "sparkline": {"source": intraday_source or "VNSTOCK_VCI", "as_of": as_of, "session_date": session,
                                  "timeframe": "5m", "availability": "AVAILABLE" if sparkline else "UNAVAILABLE",
                                  "carried_from": _iso_timestamp(carried["INTRADAY_CARRIED_FORWARD"])},
                },
            })
        stock_leaders = leaders(groups["VNINDEX"])
        cw_leaders = leaders([s.upper() for s in cw_symbols], live=cw_quotes)
        stock_rows = [
            row for symbol in groups["VNINDEX"] if (row := valid_row(symbol)) is not None
        ]

        def observed_total(field: str) -> tuple[float | None, int]:
            values = [_finite(row.get(field)) for row in stock_rows]
            present = [value for value in values if value is not None]
            return (sum(present) if present else None, len(present))

        total_volume, volume_observed = observed_total("volume_accumulated")
        total_value, value_observed = observed_total("total_value")
        foreign_buy, foreign_buy_observed = observed_total("foreign_buy_volume")
        foreign_sell, foreign_sell_observed = observed_total("foreign_sell_volume")
        expected_stocks = len(groups["VNINDEX"])
        metric_stamps = [
            stamp
            for row in stock_rows
            if (stamp := _iso_timestamp(row.get("time"), session_date=session)) is not None
        ]
        metric_as_of = max(metric_stamps, default=None)
        market_metrics = {
            "session_date": session,
            "as_of": None if reference_only else metric_as_of,
            "liquidity": {
                "total_volume": None if reference_only else total_volume,
                "total_value": None if reference_only else total_value,
                "observed": 0 if reference_only else min(volume_observed, value_observed),
                "expected": expected_stocks,
                "coverage": 0.0 if reference_only or not expected_stocks else (
                    min(volume_observed, value_observed) / expected_stocks
                ),
                "availability": "UNAVAILABLE" if reference_only or total_volume is None else (
                    "AVAILABLE" if volume_observed == expected_stocks and value_observed == expected_stocks
                    else "PARTIAL"
                ),
                "source": "DERIVED_VNSTOCK_KBS_PRICE_BOARD",
            },
            "foreign_flow": {
                "buy_volume": None if reference_only else foreign_buy,
                "sell_volume": None if reference_only else foreign_sell,
                "net_volume": None if reference_only or foreign_buy is None or foreign_sell is None
                else foreign_buy - foreign_sell,
                "observed": 0 if reference_only else min(
                    foreign_buy_observed, foreign_sell_observed
                ),
                "expected": expected_stocks,
                "coverage": 0.0 if reference_only or not expected_stocks else (
                    min(foreign_buy_observed, foreign_sell_observed) / expected_stocks
                ),
                "availability": "UNAVAILABLE" if reference_only or foreign_buy is None
                or foreign_sell is None else (
                    "AVAILABLE" if foreign_buy_observed == expected_stocks
                    and foreign_sell_observed == expected_stocks else "PARTIAL"
                ),
                "source": "DERIVED_VNSTOCK_KBS_PRICE_BOARD",
            },
        }
        useful = bool(stock_leaders or cw_leaders or any(i["availability"] != "UNAVAILABLE" for i in indices))
        availability = (
            "AVAILABLE" if all(i["availability"] == "AVAILABLE" for i in indices) and stock_leaders and cw_leaders
            else "PARTIAL" if useful else "UNAVAILABLE"
        )
        valid_board_rows = [row for symbol in board_symbols if (row := valid_row(symbol)) is not None]
        bands_available = bool(valid_board_rows) and all(
            _finite(row.get("ceiling_price")) is not None and _finite(row.get("floor_price")) is not None
            for row in valid_board_rows
        )
        result = {
            "display_session": session, "indices": indices,
            "top_stock_volume": stock_leaders, "top_cw_volume": cw_leaders,
            "market_metrics": market_metrics,
            "as_of": max((i.get("as_of") for i in indices if i.get("as_of")), default=None),
            "market_session_active": market_session.is_trading_active(),
            "market_phase": phase,
            "stock_scope": "HOSE (VNINDEX constituents)", "cw_scope": "active CW registry",
            "source": "VNSTOCK", "availability": availability,
            "components": {
                "indices": "AVAILABLE" if all(i["value"] is not None for i in indices) else "PARTIAL",
                "top_stock_volume": "AVAILABLE" if stock_leaders else "UNAVAILABLE",
                "top_cw_volume": "AVAILABLE" if cw_leaders else "UNAVAILABLE",
                "breadth": "AVAILABLE" if all(i["provenance"]["breadth"]["availability"] == "AVAILABLE" for i in indices) else "PARTIAL",
                "bands": "AVAILABLE" if bands_available else "PARTIAL" if valid_board_rows else "UNAVAILABLE",
                "liquidity": market_metrics["liquidity"]["availability"],
                "foreign_flow": market_metrics["foreign_flow"]["availability"],
            },
        }
        self._overview_cache = (time.monotonic(), result)
        self._overview_cache_phase = phase
        return result

    # -------------------------------- health ---------------------------------
    @staticmethod
    def _ms_iso(value: int | None) -> str | None:
        return datetime.fromtimestamp(value / 1000.0, timezone.utc).isoformat() if value else None

    def get_health(self) -> dict[str, Any]:
        active = market_session.is_trading_active()
        display_session = reference_session_date().isoformat()
        check_age = (
            max(0.0, time.monotonic() - self._last_board_check_monotonic)
            if self._last_board_check_monotonic is not None else None
        )
        board_data_age = (
            max(0.0, time.monotonic() - self._last_board_data_monotonic)
            if self._last_board_data_monotonic is not None else None
        )
        pollers_running = bool(
            self._connected and self._active_symbols and self._quote_task and not self._quote_task.done()
        )
        realtime_task_running = bool(
            self._connected and self._active_symbols and self._realtime_task
            and not self._realtime_task.done()
        )
        realtime_age = (
            max(0.0, time.monotonic() - self._last_realtime_message_monotonic)
            if self._last_realtime_message_monotonic is not None else None
        )
        current_session_data = self._last_data_session == display_session
        poll_fresh = bool(
            pollers_running and board_data_age is not None and board_data_age <= self._freshness
        )
        realtime_fresh = bool(
            self._realtime_connected and self._realtime_session == display_session
            and realtime_age is not None and realtime_age <= self._freshness
        )
        fresh = bool(
            active and current_session_data and (poll_fresh or realtime_fresh)
        )
        upstream = (
            "UNAVAILABLE" if not self._enabled else "DISCONNECTED" if not self._connected
            else "READY" if not self._active_symbols or not active
            else "LIVE" if fresh else "STALE" if current_session_data else "CONNECTING"
        )
        last_data = self._ms_iso(self._last_data_at_ms)
        return {
            "feedStatus": self._access.wire(
                fresh=fresh,
                active=active,
                last_data_at=last_data if current_session_data else None,
            ),
            "provider": "vnstock", "source": "VNSTOCK_KBS_VCI_SSI",
            "transport_mode": "HYBRID" if self._realtime_enabled else "POLLING",
            "access_tier": "UNVERIFIED",
            "api_key_configured": self._api_key_present, "license_verified": None,
            # Public Vnstock datasets do not establish a login session. Keep the legacy
            # field false instead of equating "a key file exists" with authentication.
            "authenticated": False, "upstream_status": upstream,
            "trade_stream_connected": self._realtime_connected or pollers_running,
            "bid_ask_stream_connected": self._realtime_connected or pollers_running,
            "subscription_count": len(self._active_symbols), "max_subscriptions": self.max_symbols,
            "subscriptions": self.get_active_subscriptions(), "feed_fresh": fresh,
            "feed_freshness_seconds": self._freshness,
            "latest_tick_age_seconds": min(
                (age for age in (board_data_age, realtime_age) if age is not None), default=None
            ),
            "latest_board_check_age_seconds": check_age,
            "trade_tick_age_seconds": (
                max(0.0, time.time() - self._last_trade_at_ms / 1000.0) if self._last_trade_at_ms else None
            ),
            "book_tick_age_seconds": (
                max(0.0, time.time() - self._last_book_at_ms / 1000.0) if self._last_book_at_ms else None
            ),
            "last_trade_tick_at": self._ms_iso(self._last_trade_at_ms),
            "last_book_tick_at": self._ms_iso(self._last_book_at_ms), "last_tick_at": last_data,
            "last_error": self._last_error_code, "request_count": self._request_count,
            "request_failure_count": self._request_failures,
            "quote_poll_seconds": self._quote_interval,
            "idle_quote_poll_seconds": self._idle_quote_interval,
            "tape_sweep_seconds": self._tape_sweep,
            "min_request_interval_seconds": self._request_floor,
            "reconnect_count": self._realtime_reconnect_count,
            "realtime_reconnect_count": self._realtime_reconnect_count,
            "silent_stream_reconnect_count": 0,
            "stream_watchdog_active": realtime_task_running,
            "stream_silence_reconnect_seconds": self._realtime_deadman if self._realtime_enabled else 0.0,
            "signalr_decode_error_count": 0,
            "realtime_source": "VNSTOCK_JS_SSI_REALTIME" if self._realtime_enabled else None,
            "realtime_socket_connected": self._realtime_connected,
            "realtime_message_age_seconds": realtime_age,
            "realtime_message_count": self._realtime_message_count,
            "realtime_quote_count": self._realtime_quote_count,
            "realtime_parse_error_count": self._realtime_parse_errors,
            "realtime_session": self._realtime_session,
            "realtime_observed_symbols": sorted(self._realtime_observed_symbols),
            "realtime_observed_stock_count": sum(
                1 for symbol in self._realtime_observed_symbols if not _is_cw(symbol)
            ),
            "realtime_observed_cw_count": sum(
                1 for symbol in self._realtime_observed_symbols if _is_cw(symbol)
            ),
        }
