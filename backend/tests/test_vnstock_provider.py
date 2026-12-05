from __future__ import annotations

import os
import time
from datetime import date, datetime, timedelta

import pytest

from app.market_data.market_schemas import CanonicalQuote, HistoricalNoDataError
from app.market_data.market_state import MarketState
from app.market_data.providers.ssi_realtime import parse_realtime_frame, subscription_message
from app.market_data.providers.vnstock_provider import VnstockProvider
from app.market_data.traded_log import TradedLog
from app.market_data.trading_calendar import VN_TZ, MarketPhase

SESSION = "2026-09-08"
STAMP_MS = int(datetime(2026, 9, 8, 10, 54, 59, tzinfo=VN_TZ).timestamp() * 1000)
SSI_FRAME = (
    "MAIN|S#MBB|26550|32400|26500|582000|26450|1505900|||||||||||||||"
    "26600|102800|26650|254300|26700|450500|||||||||||||||26550|1000|26800|hose|"
    "26500|26618|3828200|101926470000|1051200|27997390000|100|0.38|11773300|"
    "313381740000||||28300|24600|26450||||0|s|N||||0|0|VSDMBBX||26800|||||||||||||||||||||27"
)


def auction_frame(
    *, symbol="HPG", price="21350", quantity="39700", change="150", percent="0.71"
):
    parts = SSI_FRAME.split("|")
    parts.extend([""] * (102 - len(parts)))
    parts[1] = f"S#{symbol}"
    parts[42] = ""
    parts[43] = ""
    parts[54] = "0"
    parts[-6:] = [price, quantity, change, percent, "1789697060263", "1789697060263"]
    return "|".join(parts)


def board_row(symbol="CHPG2625", session="08/09/2026"):
    return {
        "symbol": symbol, "TD": session, "time": STAMP_MS,
        "close_price": 590, "reference_price": 550, "ceiling_price": 1300,
        "floor_price": 10, "open_price": 560, "high_price": 600,
        "low_price": 560, "average_price": 575, "price_change": 40,
        "percent_change": 7.272727, "volume_accumulated": 541300,
        "total_value": 311694000, "bid_price_1": "570.0", "bid_vol_1": 10000,
        "ask_price_1": "580.0", "ask_vol_1": 100000,
    }


def provider(**kwargs):
    p = VnstockProvider(**kwargs)
    p._request_floor = 0
    return p


@pytest.mark.asyncio
async def test_realtime_universe_discovery_reads_current_vn30_and_cw_groups(monkeypatch):
    vn30 = [f"S{i:02d}" for i in range(30)]
    calls = []

    def groups(group):
        calls.append(group)
        return vn30 if group == "VN30" else ["CHPG2625", "CTPB2601"]

    p = provider(group_fetcher=groups)
    snapshot = await p.get_realtime_universe_snapshot(force_refresh=True)

    assert snapshot["vn30_symbols"] == sorted(vn30)
    assert snapshot["covered_warrant_symbols"] == ["CHPG2625", "CTPB2601"]
    assert snapshot["source"] == "VNSTOCK_VCI_CURRENT_GROUPS"
    assert calls == ["VN30", "CW"]


def test_ssi_realtime_parser_keeps_terminal_raw_vnd_units():
    quote = parse_realtime_frame(SSI_FRAME)
    assert quote["symbol"] == "MBB"
    assert quote["bids"][0] == {"price": 26550, "volume": 32400}
    assert quote["asks"][0] == {"price": 26600, "volume": 102800}
    assert quote["matched_price"] == 26550
    assert quote["matched_volume"] == 1000
    assert quote["change"] == 100
    assert quote["change_percent"] == .38
    assert quote["total_volume"] == 11_773_300


def test_ssi_realtime_parser_reads_call_auction_trailer_without_inventing_a_trade():
    quote = parse_realtime_frame(auction_frame())
    assert quote["matched_price"] is None
    assert quote["matched_volume"] is None
    assert quote["total_volume"] == 0
    assert quote["auction_payload_present"] is True
    assert quote["indicative_price"] == 21_350
    assert quote["indicative_volume"] == 39_700
    assert quote["indicative_change"] == 150
    assert quote["indicative_change_percent"] == pytest.approx(.71)


def test_ssi_subscription_contract_is_stable_and_deduplicated():
    import json

    payload = json.loads(subscription_message(["mbb", "HPG", "MBB"]))
    assert payload == {
        "type": "sub",
        "topic": "stockRealtimeBySymbolsAndBoards",
        "variables": {"symbols": ["HPG", "MBB"], "boardIds": ["MAIN"]},
        "component": "priceTableEquities",
    }


def test_ssi_realtime_frame_emits_book_and_observed_latest_match():
    p = provider()
    p._active_symbols = ["MBB"]
    events = []
    p.set_event_callback(lambda kind, row, symbol: events.append((kind, row, symbol)))

    observed = datetime(2026, 9, 9, 10, 0, tzinfo=VN_TZ)
    assert p._handle_realtime_text(SSI_FRAME, received_at=observed) is True

    assert [kind for kind, _, _ in events] == ["bidask", "trade"]
    book = events[0][1]
    trade = events[1][1]
    assert book["Best1Bid"] == 26550
    assert book["Best3Ask"] == 26700
    assert book["_full_book_snapshot"] is True
    assert trade["Close"] == 26550
    assert trade["MatchVolume"] == 1000
    assert trade["PercentPriceChange"] == pytest.approx(.0038)
    assert trade["_observed_latest_match"] is True
    assert trade["_timestamp_basis"] == "SERVER_OBSERVED"
    assert trade["_trade_identity"].startswith("SSI_OBSERVED|2026-09-09|MBB|")
    assert trade["TradingDate"] == "2026-09-09"
    assert p._realtime_observed_symbols == {"MBB"}


def test_ssi_ato_frame_emits_realtime_indicative_price_and_amount_without_trade():
    p = provider()
    p._active_symbols = ["HPG"]
    events = []
    p.set_event_callback(lambda kind, row, symbol: events.append((kind, row, symbol)))

    observed = datetime(2026, 9, 18, 9, 5, tzinfo=VN_TZ)
    assert p._handle_realtime_text(auction_frame(), received_at=observed) is True

    assert [kind for kind, _, _ in events] == ["bidask", "auction"]
    projected = events[1][1]
    assert projected["IndicativePrice"] == 21_350
    assert projected["IndicativeVolume"] == 39_700
    assert projected["PercentPriceChange"] == pytest.approx(.0071)
    assert projected["MarketStatus"] == "ATO"
    assert p._last_trade_at_ms is None

    events.clear()
    assert p._handle_realtime_text(
        auction_frame(), received_at=observed.replace(second=1)
    ) is True
    assert [kind for kind, _, _ in events] == ["bidask"]

    events.clear()
    assert p._handle_realtime_text(
        auction_frame(quantity="40100"), received_at=observed.replace(second=2)
    ) is True
    assert [kind for kind, _, _ in events] == ["bidask", "auction"]
    assert events[1][1]["IndicativeVolume"] == 40_100


def test_market_state_keeps_auction_projection_separate_from_confirmed_trade():
    state = MarketState()
    state.apply_reference_metadata(
        "HPG", session_date="2026-09-18", reference_price=21_200,
    )
    projected, diff = state.apply_auction_event({
        "Ticker": "HPG",
        "IndicativePrice": 21_350,
        "IndicativeVolume": 39_700,
        "Change": 150,
        "PercentPriceChange": .0071,
        "TradingDate": "2026-09-18",
        "Timestamp": "2026-09-18T09:05:00+07:00",
        "MarketStatus": "ATO",
        "_full_auction_snapshot": True,
    })

    assert projected.last_price is None
    assert projected.traded_quantity is None
    assert projected.total_volume is None
    assert projected.trade_revision is None
    assert projected.auction_price == 21_350
    assert projected.auction_quantity == 39_700
    row = projected.to_wire_snapshot_row()
    assert row["Traded"] == 21.35
    assert row["Traded_Qty"] == 39_700
    assert row["change"] == .15
    assert row["_auction_indicative"] is True
    patch = projected.to_wire_patch(diff)
    assert patch["Traded"] == 21.35
    assert patch["Traded_Qty"] == 39_700
    assert "_ts_source" not in patch

    repeated, repeated_diff = state.apply_auction_event({
        "Ticker": "HPG",
        "IndicativePrice": 21_350,
        "IndicativeVolume": 39_700,
        "Change": 150,
        "PercentPriceChange": .0071,
        "TradingDate": "2026-09-18",
        "Timestamp": "2026-09-18T09:05:01+07:00",
        "MarketStatus": "ATO",
        "_full_auction_snapshot": True,
    })
    assert repeated_diff == {}
    assert repeated.auction_timestamp > projected.auction_timestamp

    cleared = state.clear_auction_indicatives("CONTINUOUS_AM")
    assert len(cleared) == 1
    confirmed, clear_diff = cleared[0]
    assert confirmed.auction_price is None
    clear_patch = confirmed.to_wire_patch(clear_diff)
    assert clear_patch["Traded"] is None
    assert clear_patch["Traded_Qty"] is None
    assert clear_patch["_auction_indicative"] is False


def test_ssi_realtime_repeated_book_frame_does_not_duplicate_latest_match():
    p = provider()
    p._active_symbols = ["MBB"]
    events = []
    p.set_event_callback(lambda kind, row, symbol: events.append((kind, row, symbol)))

    observed = datetime(2026, 9, 9, 10, 0, tzinfo=VN_TZ)
    assert p._handle_realtime_text(SSI_FRAME, received_at=observed) is True
    first_trade = next(row for kind, row, _ in events if kind == "trade")

    events.clear()
    assert p._handle_realtime_text(
        SSI_FRAME, received_at=observed.replace(second=1)
    ) is True
    assert [kind for kind, _, _ in events] == ["bidask"]

    parts = SSI_FRAME.split("|")
    parts[43] = "500"
    parts[54] = "11773800"
    events.clear()
    assert p._handle_realtime_text(
        "|".join(parts), received_at=observed.replace(second=2)
    ) is True
    assert [kind for kind, _, _ in events] == ["bidask", "trade"]
    next_trade = events[1][1]
    assert next_trade["MatchVolume"] == 500
    assert next_trade["TotalMatchVolume"] == 11_773_800
    assert next_trade["_trade_identity"] != first_trade["_trade_identity"]


def test_ssi_realtime_derives_missing_cw_match_volume_from_observed_session_delta():
    p = provider()
    p._active_symbols = ["CHPG2625"]
    events = []
    p.set_event_callback(lambda kind, row, symbol: events.append((kind, row, symbol)))

    baseline = SSI_FRAME.split("|")
    baseline[1] = "S#CHPG2625"
    baseline[42] = ""
    baseline[43] = ""
    baseline[54] = "0"
    observed = datetime(2026, 9, 9, 9, 5, tzinfo=VN_TZ)
    assert p._handle_realtime_text("|".join(baseline), received_at=observed) is True
    assert [kind for kind, _, _ in events] == ["bidask"]

    matched = list(baseline)
    matched[42] = "570"
    matched[54] = "300"
    events.clear()
    assert p._handle_realtime_text(
        "|".join(matched), received_at=observed.replace(minute=15)
    ) is True

    assert [kind for kind, _, _ in events] == ["bidask", "trade"]
    trade = events[1][1]
    assert trade["MatchVolume"] == 300
    assert trade["TotalMatchVolume"] == 300


def test_ssi_realtime_does_not_treat_mid_session_cumulative_as_latest_match_volume():
    p = provider()
    p._active_symbols = ["CHPG2625"]
    events = []
    p.set_event_callback(lambda kind, row, symbol: events.append((kind, row, symbol)))

    first_seen = SSI_FRAME.split("|")
    first_seen[1] = "S#CHPG2625"
    first_seen[42] = "570"
    first_seen[43] = ""
    first_seen[54] = "5000"
    observed = datetime(2026, 9, 9, 10, 0, tzinfo=VN_TZ)
    assert p._handle_realtime_text("|".join(first_seen), received_at=observed) is True

    trade = next(row for kind, row, _ in events if kind == "trade")
    assert trade["MatchVolume"] is None
    assert trade["TotalMatchVolume"] == 5000


def test_ssi_realtime_rejects_unsubscribed_and_late_generation_frames():
    p = provider()
    p._active_symbols = ["HPG"]
    observed = datetime(2026, 9, 9, 10, 0, tzinfo=VN_TZ)
    assert p._handle_realtime_text(SSI_FRAME, received_at=observed) is False
    p._active_symbols = ["MBB"]
    p._generation = 4
    assert p._handle_realtime_text(SSI_FRAME, generation=3, received_at=observed) is False


def test_full_book_snapshot_clears_levels_that_disappeared():
    state = MarketState()
    base = {
        "Ticker": "MBB", "TradingDate": "2026-09-09",
        "Timestamp": "2026-09-09T10:00:00+07:00", "_full_book_snapshot": True,
        "Best1Bid": 26550, "Best1BidVolume": 100,
        "Best1Ask": 26600, "Best1AskVolume": 200,
    }
    state.apply_bidask_event(base)
    quote, diff = state.apply_bidask_event({
        **base, "Timestamp": "2026-09-09T10:00:01+07:00",
        "Best1Bid": None, "Best1BidVolume": 0,
        "Best1Ask": None, "Best1AskVolume": 0,
    })
    assert quote.bid1_price is None and quote.ask1_price is None
    assert diff["bid1_price"] is None and diff["ask1_price"] is None


@pytest.mark.asyncio
async def test_board_is_emitted_in_raw_vnd_with_confirmed_session():
    p = provider(board_fetcher=lambda symbols: [board_row()])
    events = []
    p.set_event_callback(lambda kind, row, symbol: events.append((kind, row, symbol)))
    p._active_symbols = ["CHPG2625"]

    assert await p._poll_quotes_once() == 2
    trade = next(row for kind, row, _ in events if kind == "trade")
    book = next(row for kind, row, _ in events if kind == "bidask")
    assert trade["Close"] == 590
    assert trade["Reference"] == 550
    assert trade["PercentPriceChange"] == pytest.approx(0.07272727)
    assert trade["TradingDate"] == SESSION
    assert trade["_synthetic_session_snapshot"] is True
    assert book["Best1Bid"] == 570
    assert book["Best1Ask"] == 580
    assert trade["Timestamp"].startswith(f"{SESSION}T10:54:59")


@pytest.mark.asyncio
async def test_undated_board_snapshot_cannot_overwrite_ordered_push_state():
    row = board_row()
    row.pop("time")
    p = provider(board_fetcher=lambda symbols: [row])
    events = []
    p.set_event_callback(lambda kind, item, symbol: events.append((kind, item, symbol)))
    p._active_symbols = ["CHPG2625"]

    assert await p._poll_quotes_once() == 0
    assert events == []
    assert p._last_board_check_monotonic is not None
    assert p._last_board_data_monotonic is None


@pytest.mark.asyncio
async def test_reference_and_snapshot_reject_a_different_session(monkeypatch):
    p = provider(board_fetcher=lambda symbols: [board_row(session="07/09/2026")])
    assert await p.get_session_reference_data(["CHPG2625"], date(2026, 9, 8)) == {}
    assert await p.get_session_trade_snapshot(["CHPG2625"], date(2026, 9, 8)) == {}


@pytest.mark.asyncio
async def test_reference_keeps_independent_provider_fields():
    row = board_row()
    row["ceiling_price"] = None
    p = provider(board_fetcher=lambda symbols: [row])
    result = await p.get_session_reference_data(["CHPG2625"], date(2026, 9, 8))
    assert result["CHPG2625"]["reference_price"] == 550
    assert result["CHPG2625"]["ceiling_price"] is None
    assert result["CHPG2625"]["floor_price"] == 10
    assert result["CHPG2625"]["session_date"] == SESSION
    assert result["CHPG2625"]["source"] == "VNSTOCK_KBS_PRICE_BOARD"


@pytest.mark.asyncio
async def test_reference_and_session_snapshot_share_recent_board_observation():
    calls = []

    def fetch(symbols):
        calls.append(symbols)
        return [board_row()]

    p = provider(board_fetcher=fetch)
    first = await p.get_session_reference_data(["CHPG2625"], date(2026, 9, 8))
    second = await p.get_session_trade_snapshot(["CHPG2625"], date(2026, 9, 8))
    assert first["CHPG2625"]["reference_price"] == 550
    assert second["CHPG2625"]["last_price"] == 590
    assert second["CHPG2625"]["session_date"] == SESSION
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_kbs_history_is_rescaled_to_raw_vnd(monkeypatch):
    def fetch(symbol, source, start, end, interval):
        assert source == "kbs"
        return [{"time": "2026-09-07 07:00:00", "open": .56, "high": .61,
                 "low": .55, "close": .55, "volume": 541100}]

    p = provider(history_fetcher=fetch)
    bars = await p.get_historical_bars(
        "CHPG2625", from_date="2026-09-07", to_date="2026-09-07", adjusted=True
    )
    assert [(b.open, b.high, b.low, b.close) for b in bars] == [(560, 610, 550, 550)]
    assert bars[0].adjusted is False
    assert bars[0].price_basis == "RAW"
    assert bars[0].source == "VNSTOCK_KBS"


@pytest.mark.asyncio
async def test_adjusted_equity_history_comes_from_kbs_rescaled_and_marked_adjusted():
    """KBS serves the restated series too (HPG 2025-12-01 is 23,654 on both, no HOSE tick),
    and unlike VCI it is reachable from Railway. The label is ADJUSTED because that is what
    the numbers are."""
    def fetch(symbol, source, start, end, interval):
        assert source == "kbs"
        return [{"time": "2026-09-07 07:00:00", "open": 21.8, "high": 22.15,
                 "low": 21.55, "close": 21.55, "volume": 19957800}]

    p = provider(history_fetcher=fetch)
    bars = await p.get_historical_bars(
        "HPG", from_date="2026-09-07", to_date="2026-09-07", adjusted=True
    )
    assert bars[0].close == 21550
    assert bars[0].adjusted is True
    assert bars[0].price_basis == "ADJUSTED"
    assert bars[0].source == "VNSTOCK_KBS"


@pytest.mark.asyncio
async def test_indices_still_come_from_vci():
    sources = []

    def fetch(symbol, source, start, end, interval):
        sources.append(source)
        return [{"time": "2026-09-07 07:00:00", "open": 1900, "high": 1910,
                 "low": 1890, "close": 1905, "volume": 1}]

    p = provider(history_fetcher=fetch)
    await p.get_historical_bars("VN30", from_date="2026-09-07", to_date="2026-09-07", adjusted=False)
    assert sources == ["vci"]


@pytest.mark.asyncio
async def test_history_filters_vendor_warmup_rows_outside_requested_range():
    p = provider(history_fetcher=lambda *args: [
        {"time": "2026-09-04 07:00:00", "open": 21, "high": 22,
         "low": 20, "close": 21, "volume": 1},
        {"time": "2026-09-08 07:00:00", "open": 22, "high": 23,
         "low": 21, "close": 22, "volume": 2},
    ])
    bars = await p.get_historical_bars(
        "HPG", from_date="2026-09-07", to_date="2026-09-08", adjusted=True
    )
    assert [bar.session_date for bar in bars] == ["2026-09-08"]


def test_tape_normalization_uses_full_footprint_for_dedup(monkeypatch):
    p = provider()
    events = []
    p.set_event_callback(lambda kind, row, symbol: events.append((kind, row, symbol)))
    rows = [
        {"time": "2026-09-08 10:54:59", "price": .59, "volume": 1000,
         "match_type": "buy", "id": "same", "trading_date": "08/09/2026",
         "accumulated_volume": 484400, "accumulated_value": 278123000},
        {"time": "2026-09-08 10:54:59", "price": .59, "volume": 1000,
         "match_type": "buy", "id": "same", "trading_date": "08/09/2026",
         "accumulated_volume": 485400, "accumulated_value": 278713000},
    ]
    monkeypatch.setattr(
        "app.market_data.providers.vnstock_provider.reference_session_date",
        lambda *args, **kwargs: date(2026, 9, 8),
    )
    p._emit_confirmed_prints("CHPG2625", rows)
    p._emit_confirmed_prints("CHPG2625", rows)
    prints = [row for kind, row, _ in events if kind == "trade_print"]
    assert len(prints) == 2
    assert prints[0]["Close"] == 590
    assert prints[0]["MatchVolume"] == 1000
    assert prints[0]["TradeId"] != prints[1]["TradeId"]


@pytest.mark.asyncio
async def test_confirmed_trade_prints_can_backfill_an_instrument_on_demand(monkeypatch):
    p = provider(tape_fetcher=lambda symbol, limit: [{
        "time": "2026-09-08 10:54:59", "price": .59, "volume": 1000,
        "match_type": "buy", "trading_date": "08/09/2026",
        "accumulated_volume": 484400,
    }])
    monkeypatch.setattr(
        "app.market_data.providers.vnstock_provider.reference_session_date",
        lambda *args, **kwargs: date(2026, 9, 8),
    )

    rows = await p.get_confirmed_trade_prints("CHPG2625", limit=50)

    assert len(rows) == 1
    assert rows[0]["Close"] == 590
    assert rows[0]["_provider_source"] == "VNSTOCK_KBS_TAPE"


def test_confirmed_provider_print_does_not_require_quote_rollback(monkeypatch):
    monkeypatch.setattr(
        "app.market_data.traded_log.reference_session_date", lambda *args, **kwargs: date(2026, 9, 8)
    )
    tape = TradedLog(max_entries=10, memory_entries=10)
    quote = CanonicalQuote(
        symbol="CHPG2625", instrument_type="CW", last_price=600, reference_price=550,
        bid1_price=590, ask1_price=600, market_session_date=SESSION,
    )
    raw = {
        "Timestamp": "2026-09-08T10:54:59+07:00", "TradingDate": SESSION,
        "Close": 590, "MatchVolume": 1000, "TotalMatchVolume": 484400,
        "Side": "buy", "TradeId": "confirmed-1",
    }
    item = tape.record_provider_print("CHPG2625", raw, quote=quote)
    assert item["price"] == 590
    assert item["side"] == "B"
    assert item["side_basis"] == "PROVIDER"
    assert item["source"] == "PROVIDER_TAPE"
    assert quote.last_price == 600
    assert tape.get("CHPG2625")["side_basis"] == "PROVIDER"


@pytest.mark.asyncio
async def test_profiles_normalize_hsx_to_hose():
    p = provider(listing_fetcher=lambda: [{
        "symbol": "HPG", "exchange": "HSX", "type": "STOCK",
        "organ_name": "Hoa Phat", "organ_short_name": "HPG",
    }])
    rows = await p.get_stock_profiles(["HPG"])
    assert rows == [{"symbol": "HPG", "name": "Hoa Phat", "short_name": "HPG",
                     "exchange": "HOSE", "source": "VNSTOCK_VCI"}]


@pytest.mark.asyncio
async def test_fundamentals_use_latest_quarter_and_expose_available_ratios():
    p = provider(fundamentals_fetcher=lambda symbol: [
        {"year": "2026", "quarter": 1, "pe": 8, "pb": 1.2},
        {"year": "2026", "quarter": 2, "pe": 7.9, "pb": 1.3,
         "after_tax_profit_margin": .115, "roe": .21, "roa": .12,
         "roic": .18, "gross_margin": .24, "ebit": 12_000},
    ], income_statement_fetcher=lambda symbol: [])
    valuation = await p.get_stock_valuation(["HPG"])
    ratios = await p.get_financial_ratios("HPG")
    assert valuation["HPG"] == {"symbol": "HPG", "pe": 7.9, "pb": 1.3, "as_of": "2026Q2"}
    assert ratios[-1]["period"] == "2026Q2"
    assert ratios[-1]["net_margin"] == .115
    assert ratios[-1]["roe"] == .21


@pytest.mark.asyncio
async def test_fundamentals_merge_public_income_statement_without_calling_q5_a_quarter():
    p = provider(
        fundamentals_fetcher=lambda symbol: [
            {"year": "2025", "quarter": 5, "pe": 9.4, "pb": 1.1},
            {"year": "2026", "quarter": 1, "pe": 8.4, "pb": 1.2,
             "roe": .18, "gross_margin": .22},
            {"year": "2026", "quarter": 2, "pe": 7.9, "pb": 1.3,
             "roe": .21, "gross_margin": .24},
        ],
        income_statement_fetcher=lambda symbol: [
            {"item_id": "net_sales", "2026-Q1": 53_000, "2026-Q2": 55_000},
            {"item_id": "attributable_to_parent_company",
             "2026-Q1": 8_900, "2026-Q2": 6_300},
            {"item_id": "eps_basic_vnd", "2026-Q1": 0, "2026-Q2": 1781},
        ],
    )

    valuation = await p.get_stock_valuation(["HPG"])
    rows = await p.get_financial_ratios("HPG")

    assert valuation["HPG"]["as_of"] == "2026Q2"
    assert [row["period"] for row in rows] == ["2026Q1", "2026Q2"]
    assert rows[0]["eps"] is None
    assert rows[-1]["revenue"] == 55_000
    assert rows[-1]["net_profit"] == 6_300
    assert rows[-1]["eps"] == 1781
    assert rows[-1]["statement_source"] == "VNSTOCK_VCI_INCOME_STATEMENT"


def test_health_does_not_report_previous_session_data_as_fresh(monkeypatch):
    p = provider()
    p._connected = True
    p._active_symbols = ["HPG"]
    p._quote_task = type("Task", (), {"done": lambda self: False})()
    p._last_board_check_monotonic = time.monotonic()
    p._last_data_session = "2026-09-07"
    p._last_data_at_ms = int(datetime(2026, 9, 7, 15, 0, tzinfo=VN_TZ).timestamp() * 1000)
    monkeypatch.setattr(
        "app.market_data.providers.vnstock_provider.reference_session_date",
        lambda *args, **kwargs: date(2026, 9, 8),
    )
    monkeypatch.setattr(
        "app.market_data.providers.vnstock_provider.market_session.is_trading_active",
        lambda: True,
    )

    health = p.get_health()
    assert health["feed_fresh"] is False
    assert health["upstream_status"] == "CONNECTING"
    assert health["feedStatus"]["code"] == "AWAITING_DATA"
    assert health["feedStatus"]["lastDataAt"] is None
    assert health["last_tick_at"] is not None


@pytest.mark.asyncio
async def test_overview_keeps_other_indices_when_one_dataset_fails(monkeypatch):
    monkeypatch.setattr(
        "app.market_data.providers.vnstock_provider.market_session.get_market_phase",
        lambda *args, **kwargs: MarketPhase.CONTINUOUS_AM,
    )
    monkeypatch.setattr(
        "app.market_data.providers.vnstock_provider.market_session.is_trading_active",
        lambda *args, **kwargs: True,
    )
    def history(symbol, source, start, end, interval):
        if symbol == "VNFINLEAD":
            raise RuntimeError("connection error")
        if interval == "1D":
            return [
                {"time": "2026-09-07 15:00:00", "close": 1000, "volume": 1},
                {"time": "2026-09-08 15:00:00", "close": 1010, "volume": 2},
            ]
        return [{"time": "2026-09-08 09:05:00", "close": 1005, "volume": 1}]

    def board(symbols):
        return [
            {**board_row(symbol=symbol), "close_price": 22000, "reference_price": 21500}
            for symbol in symbols
        ]

    def group(name):
        if name == "VNFINLEAD":
            raise RuntimeError("connection error")
        return ["HPG"]

    p = provider(
        board_fetcher=board,
        history_fetcher=history,
        listing_fetcher=lambda: [{"symbol": "HPG", "exchange": "HSX", "type": "STOCK"}],
        group_fetcher=group,
    )
    monkeypatch.setattr(
        "app.market_data.providers.vnstock_provider.reference_session_date",
        lambda *args, **kwargs: date(2026, 9, 8),
    )
    result = await p.get_market_overview(["CHPG2625"])
    by_symbol = {item["symbol"]: item for item in result["indices"]}
    assert by_symbol["VNINDEX"]["value"] == 1010
    assert by_symbol["VNFINLEAD"]["availability"] == "UNAVAILABLE"
    assert "PRICE_UNAVAILABLE" in by_symbol["VNFINLEAD"]["partial_reasons"]
    assert by_symbol["VNDIAMOND"]["breadth_expected"] == 1
    assert by_symbol["VNDIAMOND"]["breadth_observed"] == 1
    assert result["availability"] == "PARTIAL"
    assert result["top_stock_volume"]


class _OverviewWorld:
    """One provider refreshed twice, the way production refreshes it every minute: the
    first refresh answers everything, the second loses whatever `fail` names."""

    def __init__(self, monkeypatch, *, fallback: bool = False):
        self.monkeypatch = monkeypatch
        self.fail: set[tuple[str, str]] = set()
        self.board_fails = False
        self.fallback_fails = False
        self.fallback_calls: list[tuple[str, str]] = []
        self.close, self.volume = 1010, 2
        self.bar_time, self.bar = "09:20:00", 1005
        self.set_session(date(2026, 9, 8))
        monkeypatch.setattr(
            "app.market_data.providers.vnstock_provider.market_session.get_market_phase",
            lambda *args, **kwargs: MarketPhase.CONTINUOUS_AM,
        )
        monkeypatch.setattr(
            "app.market_data.providers.vnstock_provider.market_session.is_trading_active",
            lambda *args, **kwargs: True,
        )

        def history(symbol, source, start, end, interval):
            if (symbol, interval) in self.fail:
                # What vnstock raises for the 30s read timeouts seen on 2026-09-30.
                raise ConnectionError("API request failed: Read timed out. (read timeout=30)")
            if interval == "1D":
                return [
                    {"time": "2026-09-07 00:00:00", "close": 1000, "volume": 1},
                    {"time": f"{end} 00:00:00", "close": self.close, "volume": self.volume},
                ]
            return [
                {"time": f"{end} 09:15:00", "close": 1003, "volume": 5},
                {"time": f"{end} {self.bar_time}", "close": self.bar, "volume": 7},
            ]

        def board(symbols):
            if self.board_fails:
                raise ConnectionError("board unavailable")
            return [
                {**board_row(symbol=symbol), "close_price": 22000, "reference_price": 21500}
                for symbol in symbols
            ]

        def second_source(symbol, start, end, interval):
            """VNDirect's shape once converted: prices, no daily volume."""
            self.fallback_calls.append((symbol, interval))
            if self.fallback_fails:
                raise ConnectionError("dchart unavailable")
            if interval == "1D":
                return [
                    {"time": "2026-09-07", "close": 1000, "volume": None},
                    {"time": end, "close": 1011, "volume": None},
                ]
            return [
                {"time": f"{end} 09:15:00", "close": 1003, "volume": 4},
                {"time": f"{end} 09:25:00", "close": 1011, "volume": 6},
            ]

        self.provider = provider(
            board_fetcher=board,
            history_fetcher=history,
            listing_fetcher=lambda: [{"symbol": "HPG", "exchange": "HSX", "type": "STOCK"}],
            group_fetcher=lambda name: ["HPG"],
            index_fallback_fetcher=second_source if fallback else None,
        )

    def set_session(self, day):
        self.monkeypatch.setattr(
            "app.market_data.providers.vnstock_provider.reference_session_date",
            lambda *args, **kwargs: day,
        )

    async def refresh(self):
        # The provider keeps its own 60s overview and board caches; production's next
        # refresh is a minute later, past both.
        self.provider._overview_cache = (0.0, None)
        self.provider._board_cache_at = 0.0
        result = await self.provider.get_market_overview(["CHPG2625"])
        return result, {item["symbol"]: item for item in result["indices"]}


@pytest.mark.asyncio
async def test_a_failed_daily_call_keeps_the_sessions_reference_and_prices_from_the_fresh_bar(monkeypatch):
    """2026-09-30 11:03 ICT: VCI timed out on the VNFINLEAD daily call and the card lost its
    price, change, volume and reference until the next refresh."""
    world = _OverviewWorld(monkeypatch)
    _, before = await world.refresh()
    assert before["VNFINLEAD"]["availability"] == "AVAILABLE"
    assert before["VNFINLEAD"]["partial_reasons"] == []

    world.fail = {("VNFINLEAD", "1D")}
    world.close, world.volume = 1020, 9  # the daily answer this refresh never got
    world.bar_time, world.bar = "09:25:00", 1012
    _, after = await world.refresh()
    card = after["VNFINLEAD"]

    assert card["reference"] == 1000, "the prior close cannot change within a session"
    assert card["value"] == 1012, "the bar just fetched is the index now"
    assert card["change"] == 12
    assert card["volume"] == 2, "the last good daily volume, marked carried"
    assert card["sparkline"][-1]["value"] == 1012
    assert card["as_of"] == "2026-09-08T09:25:00+07:00"
    assert "DAILY_CARRIED_FORWARD" in card["partial_reasons"]
    assert "PRICE_UNAVAILABLE" not in card["partial_reasons"]
    assert card["availability"] == "PARTIAL"
    prov = card["provenance"]
    assert prov["reference"]["carried_from"] is not None
    assert prov["totals"]["volume"]["carried_from"] is not None
    assert prov["price"]["carried_from"] is None
    assert prov["sparkline"]["carried_from"] is None
    # Its peers answered and are exactly as fresh as before.
    assert after["VN30"]["value"] == 1020
    assert after["VN30"]["partial_reasons"] == []


@pytest.mark.asyncio
async def test_losing_both_series_carries_the_whole_card_with_its_own_older_as_of(monkeypatch):
    world = _OverviewWorld(monkeypatch)
    await world.refresh()
    world.fail = {("VNFINLEAD", "1D"), ("VNFINLEAD", "5m")}
    world.close, world.bar_time, world.bar = 1020, "09:25:00", 1012
    _, after = await world.refresh()
    card = after["VNFINLEAD"]

    assert (card["value"], card["reference"], card["volume"]) == (1010, 1000, 2)
    assert [p["value"] for p in card["sparkline"]] == [1003, 1005]
    # The card's time is the last bar it actually has, so it reads as older than its peers.
    assert card["as_of"] == "2026-09-08T09:20:00+07:00"
    assert after["VN30"]["as_of"] == "2026-09-08T09:25:00+07:00"
    assert {"DAILY_CARRIED_FORWARD", "INTRADAY_CARRIED_FORWARD"} <= set(card["partial_reasons"])
    assert card["provenance"]["price"]["carried_from"] is not None
    assert card["provenance"]["sparkline"]["carried_from"] is not None


@pytest.mark.asyncio
async def test_an_empty_answer_is_carried_like_a_failed_one(monkeypatch):
    world = _OverviewWorld(monkeypatch)
    await world.refresh()
    original = world.provider._history_fetcher

    def empty_for_finlead(symbol, *args):
        return [] if symbol == "VNFINLEAD" else original(symbol, *args)

    world.provider._history_fetcher = empty_for_finlead
    _, after = await world.refresh()
    assert after["VNFINLEAD"]["reference"] == 1000
    assert after["VNFINLEAD"]["sparkline"]


@pytest.mark.asyncio
async def test_another_sessions_rows_are_never_carried(monkeypatch):
    world = _OverviewWorld(monkeypatch)
    await world.refresh()
    world.set_session(date(2026, 9, 9))
    world.fail = {("VNFINLEAD", "1D"), ("VNFINLEAD", "5m")}
    _, after = await world.refresh()
    card = after["VNFINLEAD"]

    assert card["value"] is None and card["reference"] is None and card["volume"] is None
    assert card["sparkline"] == []
    assert card["availability"] == "UNAVAILABLE"
    assert not {"DAILY_CARRIED_FORWARD", "INTRADAY_CARRIED_FORWARD"} & set(card["partial_reasons"])
    # ...while the peers that answered describe the new session.
    assert after["VN30"]["value"] == 1010
    assert after["VN30"]["as_of"] == "2026-09-09T09:20:00+07:00"


@pytest.mark.asyncio
async def test_a_failed_board_keeps_the_sessions_breadth_leaders_and_turnover(monkeypatch):
    world = _OverviewWorld(monkeypatch)
    before, cards = await world.refresh()
    assert cards["VN30"]["advancing"] == 1
    assert before["top_stock_volume"]

    world.board_fails = True
    after, cards = await world.refresh()
    card = cards["VN30"]
    assert card["advancing"] == 1
    assert card["breadth_observed"] == card["breadth_expected"] == 1
    assert "BOARD_CARRIED_FORWARD" in card["partial_reasons"]
    assert card["provenance"]["breadth"]["carried_from"] is not None
    assert card["availability"] == "PARTIAL"
    assert after["top_stock_volume"] == before["top_stock_volume"]


@pytest.mark.asyncio
async def test_the_overview_service_keeps_retrying_while_a_card_is_carried(monkeypatch):
    """The join: the reason codes this provider writes are the ones the service reads to
    keep a carried card off the stretched off-session TTL."""
    from app.market_data.market_overview_service import _cards_settled

    world = _OverviewWorld(monkeypatch)
    clean, _ = await world.refresh()
    assert _cards_settled(clean) is True
    for fail in ({("VNFINLEAD", "1D")}, {("VNFINLEAD", "5m")}):
        world.fail = fail
        carried, _ = await world.refresh()
        assert _cards_settled(carried) is False, fail
    world.fail, world.board_fails = set(), True
    carried, _ = await world.refresh()
    assert _cards_settled(carried) is False


@pytest.mark.asyncio
async def test_a_restart_onto_a_refused_vietcap_keeps_the_saved_cards(monkeypatch):
    """The join across a restart (2026-09-30 11:38 ICT): the payload the service saved from a
    working provider is what it measures a fresh, Vietcap-refused provider's answer against."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.market_data.market_overview_service import MarketOverviewService

    monkeypatch.setattr(
        "app.market_data.market_overview_service.reference_session_date",
        lambda *args: date(2026, 9, 8),
    )
    saved: dict = {}

    async def save(payload):
        saved.update(payload)

    before = MarketOverviewService()
    before.configure(_OverviewWorld(monkeypatch).provider, SimpleNamespace(
        load_market_overview=AsyncMock(return_value=None), save_market_overview=save,
    ))
    await before._refresh([])
    assert {c["symbol"]: c["value"] for c in saved["payload"]["indices"]}["VNFINLEAD"] == 1010

    restarted = _OverviewWorld(monkeypatch)  # a new process: nothing fetched, nothing to carry
    restarted.fail = {
        (index, interval)
        for index in ("VN30", "VNINDEX", "VNFINLEAD", "VNDIAMOND") for interval in ("1D", "5m")
    }
    after = MarketOverviewService()
    after.configure(restarted.provider, SimpleNamespace(
        load_market_overview=AsyncMock(return_value=dict(saved)), save_market_overview=AsyncMock(),
    ))
    await after._refresh([])
    cards = {c["symbol"]: c for c in after._payload()["indices"]}
    assert cards["VNFINLEAD"]["value"] == 1010
    assert cards["VNFINLEAD"]["reference"] == 1000
    assert "CARD_CARRIED_FORWARD" in cards["VNFINLEAD"]["partial_reasons"]
    assert len(cards) == 4 and all(c["value"] is not None for c in cards.values())


ALL_VCI_INDEX_CALLS = {
    (index, interval) for index in ("VN30", "VNINDEX", "VNFINLEAD", "VNDIAMOND") for interval in ("1D", "5m")
}


@pytest.mark.asyncio
async def test_a_refused_vietcap_serves_the_index_cards_from_the_second_source(monkeypatch):
    """Vietcap's CDN refuses some Railway egress IPs for the container's whole life (3 of 4
    deploys on 2026-09-30). The cards now come from VNDirect's chart feed meanwhile."""
    world = _OverviewWorld(monkeypatch, fallback=True)
    world.fail = set(ALL_VCI_INDEX_CALLS)  # a fresh, refused container: nothing to carry
    _, cards = await world.refresh()
    card = cards["VNFINLEAD"]

    assert (card["value"], card["reference"], card["change"]) == (1011, 1000, 11)
    assert [p["value"] for p in card["sparkline"]] == [1003, 1011]
    assert card["volume"] is None, "VNDirect's daily volume is matched orders only - not shown"
    assert "INDEX_FALLBACK_SOURCE" in card["partial_reasons"]
    assert not {"DAILY_CARRIED_FORWARD", "INTRADAY_CARRIED_FORWARD"} & set(card["partial_reasons"])
    assert card["availability"] == "PARTIAL"
    prov = card["provenance"]
    assert prov["price"]["source"] == "VNDIRECT_DCHART"
    assert prov["reference"]["source"] == "VNDIRECT_DCHART_PRIOR_CLOSE"
    assert prov["sparkline"]["source"] == "VNDIRECT_DCHART"


@pytest.mark.asyncio
async def test_the_second_source_is_asked_only_when_vietcap_does_not_answer(monkeypatch):
    world = _OverviewWorld(monkeypatch, fallback=True)
    _, cards = await world.refresh()
    assert world.fallback_calls == []
    assert cards["VNFINLEAD"]["provenance"]["price"]["source"] == "VNSTOCK_VCI"
    assert cards["VNFINLEAD"]["partial_reasons"] == []

    world.fail = {("VNFINLEAD", "5m")}
    _, cards = await world.refresh()
    assert world.fallback_calls == [("VNFINLEAD", "5m")]
    assert cards["VNFINLEAD"]["provenance"]["sparkline"]["source"] == "VNDIRECT_DCHART"
    assert cards["VNFINLEAD"]["provenance"]["price"]["source"] == "VNSTOCK_VCI"


@pytest.mark.asyncio
async def test_with_both_sources_down_the_session_is_still_carried(monkeypatch):
    world = _OverviewWorld(monkeypatch, fallback=True)
    await world.refresh()
    world.fail, world.fallback_fails = set(ALL_VCI_INDEX_CALLS), True
    _, cards = await world.refresh()
    card = cards["VNFINLEAD"]
    assert (card["value"], card["reference"]) == (1010, 1000)
    assert {"DAILY_CARRIED_FORWARD", "INTRADAY_CARRIED_FORWARD"} <= set(card["partial_reasons"])
    assert card["provenance"]["price"]["source"] == "VNSTOCK_VCI", "carried from what answered then"


def test_dchart_bars_arrive_in_the_row_shape_vci_history_has(monkeypatch):
    import requests

    asked = {}

    class _Response:
        def __init__(self, body):
            self.body = body

        def raise_for_status(self):
            return None

        def json(self):
            return self.body

    def fake_get(url, params=None, **_):
        asked.update(params)
        if params["resolution"] == "D":
            # 2026-09-29 and 2026-09-30, stamped 00:00 UTC as the feed stamps its days.
            return _Response({"s": "ok", "t": [1790640000, 1790726400], "o": [1, 2], "h": [3, 4],
                              "l": [0, 1], "c": [2776.98, 2778.42], "v": [58_000_000, 62_084_516]})
        # 09:15 and 11:25 ICT on 2026-09-30.
        return _Response({"s": "ok", "t": [1790734500, 1790742300], "o": [1, 2], "h": [3, 4],
                          "l": [0, 1], "c": [2788.23, 2778.52], "v": [5_639_436, 4_520_559]})

    monkeypatch.setattr(requests, "get", fake_get)
    daily = VnstockProvider._fetch_index_dchart_sync("VNFINLEAD", "2026-09-23", "2026-09-30", "1D")
    assert asked["symbol"] == "VNFINLEAD" and asked["resolution"] == "D"
    assert asked["from"] == int(datetime(2026, 9, 23, tzinfo=VN_TZ).timestamp())
    assert [(r["time"], r["close"], r["volume"]) for r in daily] == [
        ("2026-09-29", 2776.98, None), ("2026-09-30", 2778.42, None),
    ]
    bars = VnstockProvider._fetch_index_dchart_sync("VNFINLEAD", "2026-09-30", "2026-09-30", "5m")
    assert asked["resolution"] == "5"
    assert [(r["time"], r["volume"]) for r in bars] == [
        ("2026-09-30 09:15:00", 5_639_436), ("2026-09-30 11:25:00", 4_520_559),
    ]

    monkeypatch.setattr(requests, "get", lambda *a, **k: _Response({"s": "no_data"}))
    assert VnstockProvider._fetch_index_dchart_sync("VNFINLEAD", "2026-09-30", "2026-09-30", "5m") == []


def test_the_listing_falls_back_to_kbs_in_vcis_vocabulary(monkeypatch):
    """The overview reads VNINDEX's members from this listing; a refused container lost TOP
    STOCK and VNINDEX breadth with it. KBS lists the same 405 HOSE stocks as "HOSE"."""
    import pandas as pd
    import vnstock.explorer.kbs.listing as kbs
    import vnstock.explorer.vci.listing as vci

    class Refused:
        def __init__(self, **_):
            pass

        def symbols_by_exchange(self, **_):
            raise ConnectionError("Failed to fetch data: 400 - Bad Request")

    class Kbs:
        def __init__(self, **_):
            pass

        def symbols_by_exchange(self, **_):
            return pd.DataFrame([
                {"symbol": "HPG", "organ_name": "Hoa Phat", "exchange": "HOSE", "type": "stock"},
                {"symbol": "CHPG2618", "organ_name": None, "exchange": "HOSE", "type": "cw"},
                {"symbol": "SHS", "organ_name": "SHS", "exchange": "HNX", "type": "stock"},
            ])

    monkeypatch.setattr(vci, "Listing", Refused)
    monkeypatch.setattr(kbs, "Listing", Kbs)
    rows = VnstockProvider._fetch_listing_sync().to_dict(orient="records")
    assert [(r["symbol"], r["exchange"], r["type"], r["source"]) for r in rows] == [
        ("HPG", "HSX", "STOCK", "VNSTOCK_KBS"),
        ("CHPG2618", "HSX", "CW", "VNSTOCK_KBS"),
        ("SHS", "HNX", "STOCK", "VNSTOCK_KBS"),
    ]

    class Answered(Refused):
        def symbols_by_exchange(self, **_):
            return pd.DataFrame([{"symbol": "HPG", "exchange": "HSX", "type": "STOCK", "organ_short_name": "Hoa Phat"}])

    monkeypatch.setattr(vci, "Listing", Answered)
    assert "source" not in VnstockProvider._fetch_listing_sync().columns


@pytest.mark.asyncio
async def test_a_card_from_the_second_source_keeps_the_service_retrying(monkeypatch):
    """Off-session, a card served from VNDirect is not settled: the service keeps asking,
    so the volume Vietcap reports comes back once Vietcap does."""
    from app.market_data.market_overview_service import _cards_settled

    world = _OverviewWorld(monkeypatch, fallback=True)
    world.fail = set(ALL_VCI_INDEX_CALLS)
    result, _ = await world.refresh()
    assert _cards_settled(result) is False


@pytest.mark.asyncio
async def test_no_board_at_all_is_unknown_breadth_not_a_market_where_nothing_moved(monkeypatch):
    world = _OverviewWorld(monkeypatch)
    world.board_fails = True
    _, cards = await world.refresh()
    for card in cards.values():
        assert card["breadth_observed"] == 0
        assert [card[k] for k in ("advancing", "ceiling", "unchanged", "declining", "floor")] == [None] * 5
        assert "BREADTH_UNAVAILABLE" in card["partial_reasons"]
        assert "BOARD_CARRIED_FORWARD" not in card["partial_reasons"]


@pytest.mark.asyncio
async def test_current_finlead_and_diamond_constituents_fallback_when_vci_group_is_empty():
    def empty_group(_name):
        raise ValueError("JSON data is empty or not provided")

    p = provider(group_fetcher=empty_group)
    # Exercise the production boundary: only the built-in VCI fetcher is allowed to use
    # audited bundled membership; an injected/custom dataset continues to fail closed.
    p._uses_default_group_fetcher = True

    finlead = await p._safe_group_symbols("VNFINLEAD", "2026-09-10")
    diamond = await p._safe_group_symbols("VNDIAMOND", "2026-09-10")

    assert len(finlead) == 24
    assert {"TCX", "VCK", "VPB"}.issubset(finlead)
    assert len(diamond) == 18
    assert {"FPT", "MWG", "PNJ"}.issubset(diamond)
    assert p._group_provenance["VNFINLEAD"]["fallback"] is True
    assert p._group_provenance["VNDIAMOND"]["valid_through"] == "2026-10-31"
    # Never let an undated static list silently survive a future index review.
    assert await p._safe_group_symbols("VNDIAMOND", "2026-11-02") == []


@pytest.mark.asyncio
async def test_overview_exposes_session_scoped_liquidity_and_foreign_flow(monkeypatch):
    def history(symbol, source, start, end, interval):
        if interval == "1D":
            return [
                {"time": "2026-09-07 15:00:00", "close": 1000, "volume": 1},
                {"time": "2026-09-08 10:00:00", "close": 1010, "volume": 2},
            ]
        return [{"time": "2026-09-08 10:00:00", "close": 1010, "volume": 2}]

    def board(symbols):
        rows = []
        for index, symbol in enumerate(symbols, start=1):
            rows.append({
                **board_row(symbol=symbol),
                "volume_accumulated": index * 100,
                "total_value": index * 1_000_000,
                "foreign_buy_volume": index * 10,
                "foreign_sell_volume": index * 4,
            })
        return rows

    p = provider(
        board_fetcher=board,
        history_fetcher=history,
        listing_fetcher=lambda: [
            {"symbol": "HPG", "exchange": "HSX", "type": "STOCK"},
            {"symbol": "MBB", "exchange": "HSX", "type": "STOCK"},
        ],
        group_fetcher=lambda _: ["HPG", "MBB"],
    )
    monkeypatch.setattr(
        "app.market_data.providers.vnstock_provider.reference_session_date",
        lambda *args, **kwargs: date(2026, 9, 8),
    )
    monkeypatch.setattr(
        "app.market_data.providers.vnstock_provider.market_session.get_market_phase",
        lambda *args, **kwargs: MarketPhase.CONTINUOUS_AM,
    )
    monkeypatch.setattr(
        "app.market_data.providers.vnstock_provider.market_session.is_trading_active",
        lambda *args, **kwargs: True,
    )

    result = await p.get_market_overview([])
    metrics = result["market_metrics"]
    assert metrics["session_date"] == SESSION
    assert metrics["liquidity"]["availability"] == "AVAILABLE"
    assert metrics["liquidity"]["total_volume"] == 300
    assert metrics["liquidity"]["total_value"] == 3_000_000
    assert metrics["foreign_flow"]["buy_volume"] == 30
    assert metrics["foreign_flow"]["sell_volume"] == 12
    assert metrics["foreign_flow"]["net_volume"] == 18
    assert result["components"]["foreign_flow"] == "AVAILABLE"
    # VCI index OHLCV has no traded-value field.  A complete, same-session KBS
    # constituent board is the authoritative raw-VND fallback for each index.
    for item in result["indices"]:
        assert item["trading_value"] == 3_000_000
        assert item["provenance"]["totals"]["trading_value"] == {
            "source": "DERIVED_VNSTOCK_KBS_CONSTITUENTS",
            "as_of": "2026-09-08T10:54:59+07:00",
            "availability": "AVAILABLE",
            "observed": 2,
            "expected": 2,
            "carried_from": None,
        }
        assert "TRADING_VALUE_UNAVAILABLE" not in item["partial_reasons"]


@pytest.mark.asyncio
async def test_preopen_overview_is_reference_only_and_does_not_rank_zero_volume_rows(monkeypatch):
    def history(symbol, source, start, end, interval):
        if interval == "1D":
            return [{"time": "2026-09-08 15:00:00", "close": 1000, "volume": 10}]
        return []

    def board(symbols):
        return [{
            **board_row(symbol=symbol, session="09/09/2026"),
            "close_price": 0,
            "reference_price": 1000,
            "volume_accumulated": 0,
        } for symbol in symbols]

    p = provider(
        board_fetcher=board,
        history_fetcher=history,
        listing_fetcher=lambda: [{"symbol": "HPG", "exchange": "HSX", "type": "STOCK"}],
        group_fetcher=lambda _: ["HPG"],
    )
    monkeypatch.setattr(
        "app.market_data.providers.vnstock_provider.reference_session_date",
        lambda *args, **kwargs: date(2026, 9, 9),
    )
    monkeypatch.setattr(
        "app.market_data.providers.vnstock_provider.market_session.get_market_phase",
        lambda: MarketPhase.PRE_OPEN,
    )
    monkeypatch.setattr(
        "app.market_data.providers.vnstock_provider.market_session.is_trading_active",
        lambda: False,
    )

    result = await p.get_market_overview(["CHPG2625"])

    assert result["display_session"] == "2026-09-09"
    assert result["top_stock_volume"] == []
    assert result["top_cw_volume"] == []
    assert result["availability"] == "PARTIAL"
    for item in result["indices"]:
        assert item["value"] is None
        assert item["reference"] == 1000
        assert item["sparkline"] == []
        assert item["volume"] is None
        assert item["advancing"] is None
        assert item["declining"] is None
        assert item["partial_reasons"][0] == "PRE_OPEN_REFERENCE_ONLY"


@pytest.mark.asyncio
async def test_overnight_overview_shows_the_completed_session_not_a_reference_only_card(monkeypatch):
    """03:30 on a trading day, the real calendar, no phase stub.

    The screen still holds yesterday's completed session until the 08:00 rollover. With
    PRE_OPEN starting at midnight the overview built that session as reference-only: the
    index cards had a REF and nothing else, every night (seen 2026-12-03 03:35 ICT).
    """
    overnight = datetime(2026, 9, 9, 3, 30, tzinfo=VN_TZ)  # Wed; 09-08 traded
    monkeypatch.setattr("app.market_data.trading_calendar._vn_now", lambda: overnight)
    monkeypatch.setattr(
        "app.market_data.providers.vnstock_provider.market_session.get_vn_now",
        lambda: overnight,
    )

    def history(symbol, source, start, end, interval):
        if interval == "1D":
            return [
                {"time": "2026-09-07 15:00:00", "close": 1000, "volume": 1},
                {"time": "2026-09-08 15:00:00", "close": 1010, "volume": 2},
            ]
        return [{"time": "2026-09-08 10:00:00", "close": 1010, "volume": 2}]

    def board(symbols):
        return [
            {**board_row(symbol=symbol), "volume_accumulated": index * 100}
            for index, symbol in enumerate(symbols, start=1)
        ]

    p = provider(
        board_fetcher=board,
        history_fetcher=history,
        listing_fetcher=lambda: [
            {"symbol": "HPG", "exchange": "HSX", "type": "STOCK"},
            {"symbol": "MBB", "exchange": "HSX", "type": "STOCK"},
        ],
        group_fetcher=lambda _: ["HPG", "MBB"],
    )

    result = await p.get_market_overview([])

    assert result["display_session"] == "2026-09-08"
    assert [row["symbol"] for row in result["top_stock_volume"]] == ["MBB", "HPG"]
    for item in result["indices"]:
        assert "PRE_OPEN_REFERENCE_ONLY" not in item["partial_reasons"]
        assert item["value"] == 1010
        assert item["reference"] == 1000
        assert item["sparkline"]


def test_adapter_disables_vendor_agent_file_injection():
    assert os.environ["VNSTOCK_DISABLE_AGENT_SETUP"] == "1"
    assert os.environ["VNSTOCK_DISABLE_GLOBAL_AGENT"] == "1"


# --------------------------------------------------------------------------- #
# Covered-warrant volume does not come from the price board.
#
# Verified against KBS on 2026-09-23, mid-session, one call, four symbols:
#   CACB2606  volume_accumulated=0          close_price=0      reference_price=600
#   CFPT2614  volume_accumulated=0          close_price=0      reference_price=640
#   HPG       volume_accumulated=2,476,300  close_price=21150
#   TPB       volume_accumulated=13,562,800 close_price=14650
# At that same moment /api/market/dashboard held 740,700 for CACB2606 from the realtime
# feed. So the board is simply not a source of CW volume, the zero-volume guard correctly
# dropped every warrant, and TOP COVERED WARRANTS TRADING VOLUME read DATA UNAVAILABLE.
# --------------------------------------------------------------------------- #
def _overview_provider(board_rows):
    return provider(
        board_fetcher=lambda symbols: board_rows(symbols),
        history_fetcher=lambda *a, **k: [{"time": "2026-09-08 09:05:00", "close": 1005, "volume": 1}],
        listing_fetcher=lambda: [{"symbol": "HPG", "exchange": "HSX", "type": "STOCK"}],
        group_fetcher=lambda name: ["HPG"],
    )


def _pin_session(monkeypatch):
    monkeypatch.setattr(
        "app.market_data.providers.vnstock_provider.reference_session_date",
        lambda *a, **k: date(2026, 9, 8),
    )


def _zero_volume_cw_board(symbols):
    """What KBS actually returns: real numbers for the stock, zeros for every warrant."""
    rows = []
    for symbol in symbols:
        row = board_row(symbol=symbol)
        if symbol.startswith("C") and len(symbol) == 8:
            row = {**row, "volume_accumulated": 0, "close_price": 0}
        else:
            row = {**row, "volume_accumulated": 2_476_300, "close_price": 21150}
        rows.append(row)
    return rows


@pytest.mark.asyncio
async def test_warrants_are_ranked_from_supplied_live_quotes_not_the_board(monkeypatch):
    _pin_session(monkeypatch)
    p = _overview_provider(_zero_volume_cw_board)
    result = await p.get_market_overview(
        ["CHPG2625", "CFPT2614"],
        cw_quotes={
            "CHPG2625": {"total_volume": 740_700, "last_price": 590, "reference_price": 550,
                         "ceiling_price": 1300, "floor_price": 10, "as_of": "2026-09-08T10:00:00+07:00"},
            "CFPT2614": {"total_volume": 127_800, "last_price": 640, "reference_price": 640,
                         "ceiling_price": 1400, "floor_price": 20, "as_of": "2026-09-08T10:00:00+07:00"},
        },
    )
    rows = result["top_cw_volume"]
    assert [r["symbol"] for r in rows] == ["CHPG2625", "CFPT2614"], "ranked by real volume"
    assert rows[0]["volume"] == 740_700
    assert rows[0]["price"] == 590, "the board's zero close must not win over the live price"
    assert result["components"]["top_cw_volume"] == "AVAILABLE"
    assert rows[0]["provenance"]["volume"]["source"] == "REALTIME_MARKET_STATE"


@pytest.mark.asyncio
async def test_without_live_quotes_the_zero_volume_guard_still_holds(monkeypatch):
    """The guard is not the bug and must not be loosened: a zero-volume board row is a
    pre-open placeholder, and ranking it fabricates a table out of whichever zero arrived
    first."""
    _pin_session(monkeypatch)
    p = _overview_provider(_zero_volume_cw_board)
    result = await p.get_market_overview(["CHPG2625", "CFPT2614"])
    assert result["top_cw_volume"] == []
    assert result["components"]["top_cw_volume"] == "UNAVAILABLE"


@pytest.mark.asyncio
async def test_a_live_quote_with_no_volume_is_not_ranked_either(monkeypatch):
    _pin_session(monkeypatch)
    p = _overview_provider(_zero_volume_cw_board)
    result = await p.get_market_overview(
        ["CHPG2625"],
        cw_quotes={"CHPG2625": {"total_volume": 0, "last_price": 590, "reference_price": 550}},
    )
    assert result["top_cw_volume"] == []


@pytest.mark.asyncio
async def test_stocks_keep_coming_from_the_board(monkeypatch):
    """The board is right for equities - only warrants move sources."""
    _pin_session(monkeypatch)
    p = _overview_provider(_zero_volume_cw_board)
    result = await p.get_market_overview(["CHPG2625"], cw_quotes={})
    stocks = result["top_stock_volume"]
    assert stocks and stocks[0]["symbol"] == "HPG"
    assert stocks[0]["provenance"]["volume"]["source"] == "VNSTOCK_KBS_PRICE_BOARD"


@pytest.mark.asyncio
async def test_an_epoch_stamp_from_the_feed_is_rendered_as_an_iso_string(monkeypatch):
    """The realtime feed stamps epoch milliseconds; the board path stamps ISO text. Passing
    the feed's number straight through blanked the whole dashboard - `as_of` is sliced as
    text downstream, and `row.as_of?.slice` survives null but not a number."""
    _pin_session(monkeypatch)
    p = _overview_provider(_zero_volume_cw_board)
    result = await p.get_market_overview(
        ["CHPG2625"],
        cw_quotes={"CHPG2625": {"total_volume": 740_700, "last_price": 590,
                                "reference_price": 550, "as_of": 1790136335009}},
    )
    as_of = result["top_cw_volume"][0]["as_of"]
    assert isinstance(as_of, str), f"as_of must be text, got {type(as_of).__name__}"
    assert as_of.startswith("2026-09-"), as_of


@pytest.mark.asyncio
async def test_every_row_in_the_payload_carries_a_text_timestamp(monkeypatch):
    """Swept rather than spot-checked: one numeric `as_of` anywhere in this payload is
    enough to take the dashboard down, so no row type is exempt."""
    _pin_session(monkeypatch)
    p = _overview_provider(_zero_volume_cw_board)
    result = await p.get_market_overview(
        ["CHPG2625"],
        cw_quotes={"CHPG2625": {"total_volume": 740_700, "last_price": 590,
                                "reference_price": 550, "as_of": 1790136335009}},
    )
    for section in ("indices", "top_stock_volume", "top_cw_volume"):
        for row in result.get(section) or []:
            stamp = row.get("as_of")
            assert stamp is None or isinstance(stamp, str), (
                f"{section}/{row.get('symbol')}: as_of is {type(stamp).__name__}"
            )


@pytest.mark.asyncio
async def test_a_refused_vci_series_does_not_block_kbs_chart_bars():
    """Indices come from VCI, everything the instrument chart reads from KBS. Vietcap refuses
    some Railway egress outright; under one shared "history" scope each refusal blocked every
    KBS chart fill for the next 60 seconds as well."""
    def fetch(symbol, source, start, end, interval):
        if source == "vci":
            raise ConnectionError("Failed to fetch data: 400 - Bad Request")
        return [{"time": "2026-09-08 07:00:00", "open": 22, "high": 23,
                 "low": 21, "close": 22, "volume": 2}]

    p = provider(history_fetcher=fetch)
    with pytest.raises(Exception):
        await p.get_historical_bars("VN30", from_date="2026-09-07", to_date="2026-09-08", adjusted=False)
    bars = await p.get_historical_bars("HPG", from_date="2026-09-07", to_date="2026-09-08", adjusted=True)
    assert [bar.session_date for bar in bars] == ["2026-09-08"]


@pytest.mark.asyncio
async def test_one_symbol_timing_out_does_not_take_other_symbols_offline():
    """A genuine transient failure for one symbol blocked the whole history scope for 60s,
    so every chart and every warm-pass symbol after it failed fast on someone else's block."""
    asked = []

    def fetch(symbol, source, start, end, interval):
        asked.append(symbol)
        if symbol == "CHPG2618":
            raise ConnectionError("API request failed: Read timed out. (read timeout=30)")
        return [{"time": "2026-09-08 07:00:00", "open": 22, "high": 23, "low": 21, "close": 22, "volume": 2}]

    p = provider(history_fetcher=fetch)
    with pytest.raises(Exception):
        await p.get_historical_bars("CHPG2618", from_date="2026-09-07", to_date="2026-09-08", adjusted=False)
    bars = await p.get_historical_bars("HPG", from_date="2026-09-07", to_date="2026-09-08", adjusted=True)
    assert [bar.session_date for bar in bars] == ["2026-09-08"]

    asked.clear()
    with pytest.raises(Exception):
        await p.get_historical_bars("CHPG2618", from_date="2026-09-07", to_date="2026-09-08", adjusted=False)
    assert asked == [], "the failing symbol itself still backs off"


@pytest.mark.asyncio
async def test_symbols_failing_one_after_another_still_trip_the_whole_scope():
    asked = []

    def fetch(symbol, source, start, end, interval):
        asked.append(symbol)
        raise ConnectionError("API request failed: Read timed out. (read timeout=30)")

    p = provider(history_fetcher=fetch)
    for symbol in ("CHPG2618", "CVPB2615", "CMWG2625"):
        with pytest.raises(Exception):
            await p.get_historical_bars(symbol, from_date="2026-09-07", to_date="2026-09-08", adjusted=False)
    asked.clear()
    with pytest.raises(Exception):
        await p.get_historical_bars("HPG", from_date="2026-09-07", to_date="2026-09-08", adjusted=True)
    assert asked == [], "three symbols in a row is the upstream: stop asking it"


@pytest.mark.asyncio
async def test_an_empty_answer_does_not_take_other_symbols_offline():
    """The first warm-up on 2026-09-29: a warrant with an unknown listing date asked for a
    pre-listing range, vnstock answered ValueError("Dữ liệu trống ..."), and `_call` recorded
    that as upstream_unavailable - blocking the whole history scope for 60 seconds. Every
    symbol after it failed as TRANSPORT: 33 warrants and 13 of 31 stock restatements."""
    def fetch(symbol, source, start, end, interval):
        if symbol == "CFPT2621":
            raise ValueError("Dữ liệu trống cho mã CFPT2621 với interval 1D.")
        return [{"time": "2026-09-08 07:00:00", "open": 22, "high": 23,
                 "low": 21, "close": 22, "volume": 2}]

    p = provider(history_fetcher=fetch)
    with pytest.raises(HistoricalNoDataError):
        await p.get_historical_bars("CFPT2621", from_date="2025-08-25", to_date="2025-09-19", adjusted=False)
    bars = await p.get_historical_bars("HPG", from_date="2026-09-07", to_date="2026-09-08", adjusted=True)
    assert [bar.session_date for bar in bars] == ["2026-09-08"]
    assert p.get_health()["request_failure_count"] == 0, "an answer is not a failure"


def test_index_groups_come_from_kbs_and_fall_back_to_vci(monkeypatch):
    """On 2026-09-30 VCI failed from everywhere around 06:00 ICT and the realtime universe
    sat on its 30-symbol fallback through three restarts, while KBS served the same groups
    (its CW list matched VCI's 328 exactly)."""
    import vnstock.explorer.kbs.listing as kbs
    import vnstock.explorer.vci.listing as vci
    asked = []

    class Kbs:
        def __init__(self, **_):
            pass

        def symbols_by_group(self, group, **_):
            asked.append(("kbs", group))
            if group == "VNFINLEAD":
                raise ValueError("Nhóm không hợp lệ.")
            return ["S1", "S2"]

    class Vci:
        def __init__(self, **_):
            pass

        def symbols_by_group(self, group, **_):
            asked.append(("vci", group))
            return ["V1"]

    monkeypatch.setattr(kbs, "Listing", Kbs)
    monkeypatch.setattr(vci, "Listing", Vci)
    assert VnstockProvider._fetch_group_sync("VN30") == ["S1", "S2"]
    assert VnstockProvider._fetch_group_sync("VNFINLEAD") == ["V1"]
    assert asked == [("kbs", "VN30"), ("kbs", "VNFINLEAD"), ("vci", "VNFINLEAD")]


# --------------------------------------------------------------------------- #
# Board poll cadence: close watch around a session, a slow read the rest of the time
# --------------------------------------------------------------------------- #
THURSDAY = (2026, 11, 12)  # a trading day
SATURDAY = (2026, 11, 14)
HOLIDAY = (2026, 9, 1)     # a weekday exchange holiday (National Day break)


def _vn(day, hour, minute, second=0):
    return datetime(*day, hour, minute, second, tzinfo=VN_TZ)


class _SimClock:
    """Simulated time for the poll loop: every asyncio.sleep advances it instantly."""

    def __init__(self, start: datetime):
        self.start, self.t = start, 0.0

    def monotonic(self) -> float:
        return self.t

    def time(self) -> float:
        return self.start.timestamp() + self.t

    def now(self) -> datetime:
        return self.start + timedelta(seconds=self.t)


async def _board_reads(monkeypatch, start: datetime, seconds: float) -> list[datetime]:
    """Run the real _run_quote_poll for `seconds` of simulated time and return the
    moment of every board fetch it made."""
    import asyncio as aio
    import types

    from app.market_data.providers import vnstock_provider as vp

    clock = _SimClock(start)
    reads: list[datetime] = []

    def board(symbols):
        reads.append(clock.now())
        return [board_row()]

    p = provider(board_fetcher=board)
    p._connected, p._active_symbols, p._generation = True, ["CHPG2625"], 1
    real_sleep = aio.sleep

    async def sim_sleep(delay, *args, **kwargs):
        clock.t += max(0.0, float(delay))
        if clock.t >= seconds:
            p._connected = False
        await real_sleep(0)

    monkeypatch.setattr(vp, "time", types.SimpleNamespace(monotonic=clock.monotonic, time=clock.time))
    monkeypatch.setattr(vp.asyncio, "sleep", sim_sleep)
    monkeypatch.setattr(vp.market_session, "get_vn_now", clock.now)
    await p._run_quote_poll(1)
    return reads


def _gaps(reads: list[datetime]) -> list[float]:
    return [round((b - a).total_seconds(), 1) for a, b in zip(reads, reads[1:])]


def test_the_board_is_watched_closely_only_from_0800_to_1530_on_a_trading_day():
    p = provider()
    active, idle = p._quote_interval, p._idle_quote_interval
    assert idle > active * 10

    assert p._quote_poll_interval(_vn(THURSDAY, 7, 59, 59)) == idle
    assert p._quote_poll_interval(_vn(THURSDAY, 8, 0)) == active      # rollover: new REF
    assert p._quote_poll_interval(_vn(THURSDAY, 12, 0)) == active     # lunch stays watched
    assert p._quote_poll_interval(_vn(THURSDAY, 15, 29, 59)) == active
    assert p._quote_poll_interval(_vn(THURSDAY, 15, 30)) == idle
    assert p._quote_poll_interval(_vn(THURSDAY, 21, 0)) == idle
    assert p._quote_poll_interval(_vn(SATURDAY, 10, 0)) == idle
    assert p._quote_poll_interval(_vn(HOLIDAY, 10, 0)) == idle


@pytest.mark.asyncio
async def test_overnight_the_board_is_read_every_few_minutes_not_back_to_back(monkeypatch):
    reads = await _board_reads(monkeypatch, _vn(THURSDAY, 20, 0), 3600)

    # Back to back at 5 s this hour was 720 reads of five requests each.
    assert len(reads) == 12
    assert set(_gaps(reads)) == {provider()._idle_quote_interval}


@pytest.mark.asyncio
async def test_a_weekend_restart_still_reads_the_board_at_once(monkeypatch):
    reads = await _board_reads(monkeypatch, _vn(SATURDAY, 10, 0), 60)

    assert reads == [_vn(SATURDAY, 10, 0)]


@pytest.mark.asyncio
async def test_the_0800_rollover_cuts_an_idle_wait_short(monkeypatch):
    reads = await _board_reads(monkeypatch, _vn(THURSDAY, 7, 58), 150)

    assert reads[0] == _vn(THURSDAY, 7, 58)
    # Not 08:03, where the idle cadence alone would put it, and nothing in between.
    assert _vn(THURSDAY, 8, 0) <= reads[1] <= _vn(THURSDAY, 8, 0, 16)
    assert set(_gaps(reads[1:])) == {provider()._quote_interval}


@pytest.mark.asyncio
async def test_the_board_keeps_its_session_cadence_until_1530(monkeypatch):
    reads = await _board_reads(monkeypatch, _vn(THURSDAY, 15, 29), 11 * 60)

    before = [r for r in reads if r < _vn(THURSDAY, 15, 30)]
    after = [r for r in reads if r >= _vn(THURSDAY, 15, 30)]
    assert len(before) == 12 and set(_gaps(before)) == {provider()._quote_interval}
    assert len(after) == 2 and set(_gaps(after)) == {provider()._idle_quote_interval}
