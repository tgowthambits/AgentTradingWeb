"""Celery tasks for backtests and live trading.

All progress, log lines and closed trades are pushed to the frontend through
Channels groups (Redis-backed), so a worker running in a separate process
streams updates in real time to the Django/ASGI process that serves the
WebSocket. Task control (pause / resume / stop) is coordinated through the DB
`control` field on the run/session model, which the task re-reads on every
loop iteration.
"""
import json
import logging
import os
import sys
import threading
import time
import traceback
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from celery import shared_task
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync
from django.utils import timezone

logger = logging.getLogger("trading.tasks")


# ── ProcessPool worker globals ─────────────────────────────────
# These are populated by ``_pool_init`` once per child process and reused
# across the trials that get scheduled on the same worker. Keeping the
# preloaded dataframes here means each worker pays the load cost once
# instead of once-per-trial.
_POOL_FRAMES: Optional[Dict[str, Any]] = None
_POOL_BASE_CONFIG: Optional[Dict[str, Any]] = None


# ── channels helpers ───────────────────────────────────────────

def _send(group: str, data: Dict[str, Any]) -> None:
    """Broadcast a JSON payload to a channels group (blocking)."""
    try:
        layer = get_channel_layer()
        if layer is None:
            return
        async_to_sync(layer.group_send)(
            group,
            {"type": "broadcast_message", "data": data},
        )
    except Exception as exc:  # noqa: BLE001
        # Don't use `logger.warning` here: that would be captured by the log
        # handler which calls back into `_send` and recurses.
        print(f"channel_layer.group_send failed: {exc}")


class LogBatcher:
    """Collects log entries and drains them synchronously when asked.

    Why no background thread: under the Celery gevent pool every greenlet
    shares one asyncio event loop, so `async_to_sync(group_send)` from a
    secondary greenlet collides with the main one ("AsyncToSync in the same
    thread as an async event loop"). Instead, `emit()` just appends to a
    bounded deque and the task's main loop calls `flush()` at a throttled
    cadence - all channel I/O happens from the main greenlet.
    """

    def __init__(
        self,
        group: str,
        max_per_flush: int = 100,
        max_buffered: int = 2000,
    ) -> None:
        self.group = group
        self.max_per_flush = max_per_flush
        self._buf: deque = deque(maxlen=max_buffered)
        self._lock = threading.Lock()

    def append(self, entry: Dict[str, Any]) -> None:
        with self._lock:
            self._buf.append(entry)

    def _drain_one_batch(self) -> List[Dict[str, Any]]:
        batch: List[Dict[str, Any]] = []
        with self._lock:
            while self._buf and len(batch) < self.max_per_flush:
                batch.append(self._buf.popleft())
        return batch

    def __len__(self) -> int:
        with self._lock:
            return len(self._buf)

    def flush(self, max_batches: int = 5) -> int:
        """Send up to `max_batches * max_per_flush` buffered lines.

        Cheap when the buffer is empty. Call on every iteration of the task's
        main loop so logs never trail more than one iteration behind.
        """
        sent = 0
        for _ in range(max_batches):
            batch = self._drain_one_batch()
            if not batch:
                break
            _send(self.group, {"type": "logs", "entries": batch})
            sent += len(batch)
        return sent

    def drain_all(self) -> None:
        """Flush every remaining entry (called on task teardown)."""
        while True:
            batch = self._drain_one_batch()
            if not batch:
                return
            _send(self.group, {"type": "logs", "entries": batch})


class ChannelsLogHandler(logging.Handler):
    """Pushes log records into a `LogBatcher`. Emit is always non-blocking."""

    _in_flight = False

    def __init__(self, batcher: LogBatcher, level: int = logging.INFO):
        super().__init__(level=level)
        self.batcher = batcher
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        if ChannelsLogHandler._in_flight:
            return
        ChannelsLogHandler._in_flight = True
        try:
            self.batcher.append({
                "level": record.levelname,
                "logger": record.name,
                "message": self.format(record),
                "ts": timezone.now().isoformat(),
            })
        except Exception:  # noqa: BLE001
            pass
        finally:
            ChannelsLogHandler._in_flight = False


# Only attach to loggers we care about; DO NOT include "" (root) or "celery"
# because raising those to INFO drags in noise from django/urllib3/etc.
_LOG_TARGETS = ("trading", "engine", "trading_system")


def _attach_log_stream(group: str) -> Tuple[ChannelsLogHandler, LogBatcher]:
    batcher = LogBatcher(group)
    handler = ChannelsLogHandler(batcher, level=logging.INFO)
    for name in _LOG_TARGETS:
        lg = logging.getLogger(name)
        lg.addHandler(handler)
        # Only relax level if it's more restrictive than INFO.
        if lg.level == logging.NOTSET or lg.level > logging.INFO:
            lg.setLevel(logging.INFO)
    return handler, batcher


def _detach_log_stream(state: Tuple[ChannelsLogHandler, LogBatcher]) -> None:
    handler, batcher = state
    for name in _LOG_TARGETS:
        logging.getLogger(name).removeHandler(handler)
    batcher.drain_all()


# ── backtest task ─────────────────────────────────────────────

@shared_task(bind=True, max_retries=0, name="trading.tasks.run_backtest_task")
def run_backtest_task(self, run_id: int) -> None:
    """Execute a backtest run, streaming progress over channels."""
    from trading.models import BacktestRun, BacktestTrade

    group = f"backtest_{run_id}"
    log_handler = _attach_log_stream(group)

    try:
        run = BacktestRun.objects.get(pk=run_id)
    except BacktestRun.DoesNotExist:
        logger.error("BacktestRun %s missing", run_id)
        _detach_log_stream(log_handler)
        return

    run.status = "running"
    run.control = "run"
    run.celery_task_id = self.request.id or ""
    run.save(update_fields=["status", "control", "celery_task_id"])

    _send(group, {
        "type": "status",
        "status": "running",
        "message": "Initializing engine...",
    })

    saved_order_ids: Set[int] = set()

    try:
        from django.conf import settings
        from engine.bridge import (
            build_engine,
            create_backtest_generators,
            get_backtest_summary,
            load_indicators_from_config_paths,
            run_backtest_iteration,
        )

        config = dict(run.config_snapshot or {})
        if not config:
            raise ValueError("No config snapshot found on run")

        config["symbols"] = run.symbols
        config.setdefault("date_range", {})
        config["date_range"]["start_date"] = run.start_date
        config["date_range"]["end_date"] = run.end_date
        config["resolution"] = run.resolution
        config.setdefault("backtest", {})
        config["backtest"]["enabled"] = True
        config["backtest"]["resolution"] = run.resolution
        config["backtest"]["start_date"] = run.start_date
        config["backtest"]["end_date"] = run.end_date

        engine = build_engine(config)
        load_indicators_from_config_paths(
            engine,
            str(settings.INDICATORS_CONFIG_PATH),
            str(settings.TRADING_CONFIG_PATH),
        )

        _send(group, {
            "type": "status",
            "status": "running",
            "message": "Fetching market data...",
        })

        data_dir = config.get("data_dir", str(settings.BASE_DIR / "data"))
        generators = create_backtest_generators(
            run.symbols, run.start_date, run.end_date, run.resolution,
            data_dir=data_dir,
        )
        if not generators:
            raise ValueError("No data generators created. Check symbols and date range.")

        total_bars = sum(len(g.full_data) for g in generators.values())
        run.total_bars = total_bars
        run.save(update_fields=["total_bars"])

        _send(group, {
            "type": "status",
            "status": "running",
            "message": f"Starting backtest ({total_bars} bars)",
            "total_bars": total_bars,
        })

        allow_buy = config.get("trading", {}).get("allow_buy", True)
        allow_sell = config.get("trading", {}).get("allow_sell", False)

        iteration = 0
        stopped_by_user = False
        last_push = 0.0
        PUSH_EVERY_SEC = 0.5

        # Buffer bars produced between throttled progress pushes so the chart
        # doesn't drop any candles (one new bar per symbol per iteration).
        bars_buffer: Dict[str, List[Dict[str, Any]]] = {}

        # Unpack log streamer so we can flush from the loop.
        _, log_batcher = log_handler  # type: ignore[misc]

        while True:
            # Drain buffered log records on every iteration - the engine emits
            # logs synchronously during `run_backtest_iteration`, so without
            # this the log panel would lag behind the actual work.
            log_batcher.flush()

            control = _read_control(BacktestRun, run_id)
            if control == "stop":
                stopped_by_user = True
                run.status = "stopping"
                run.save(update_fields=["status"])
                _send(group, {"type": "status", "status": "stopping", "message": "Stop requested"})
                break
            if control == "pause":
                if run.status != "paused":
                    run.status = "paused"
                    run.save(update_fields=["status"])
                    _send(group, {"type": "status", "status": "paused", "message": "Paused"})
                time.sleep(0.5)
                continue
            if run.status == "paused":
                run.status = "running"
                run.save(update_fields=["status"])
                _send(group, {"type": "status", "status": "running", "message": "Resumed"})

            iteration += 1
            results = run_backtest_iteration(
                engine, generators, config,
                allow_buy=allow_buy, allow_sell=allow_sell,
            )

            # Buffer one candle per symbol that produced a bar this iteration
            # so every candle ends up on the chart, even when progress is
            # throttled.
            for r in results:
                sym = r.get("symbol")
                cb = r.get("current_bar")
                if not sym or not cb:
                    continue
                aware = _to_aware(cb.get("time"))
                if aware is None:
                    continue
                bars_buffer.setdefault(sym, []).append({
                    "time": int(aware.timestamp()),
                    "open": cb["open"],
                    "high": cb["high"],
                    "low": cb["low"],
                    "close": cb["close"],
                    "volume": cb["volume"],
                })

            processed = sum(g.current_index for g in generators.values())
            all_done = all(g.is_complete() for g in generators.values())

            now = time.monotonic()
            should_push = all_done or (now - last_push) >= PUSH_EVERY_SEC
            if should_push:
                last_push = now
                run.processed_bars = processed
                run.save(update_fields=["processed_bars"])

                new_trades = _persist_new_trades(
                    run=run,
                    engine=engine,
                    saved_order_ids=saved_order_ids,
                )

                open_df = engine.get_open_positions()

                # Live summary + metrics (same shape as the final payload so the
                # frontend can reuse a single renderer).
                try:
                    live = get_backtest_summary(engine)
                    live_summary = live["summary"]
                    live_metrics = live["metrics"]
                    running_pnl = float(live_summary.get("total_pnl", 0))
                    trade_count = int(live_metrics.get("total_trades", 0))
                except Exception as exc:  # noqa: BLE001
                    logger.debug("live summary failed: %s", exc)
                    live_summary = None
                    live_metrics = None
                    closed = engine.get_closed_orders()
                    running_pnl = float(closed["pnl"].sum()) if not closed.empty else 0.0
                    trade_count = len(closed) if not closed.empty else 0

                open_positions = _serialize_open_positions(open_df)

                pct = (processed / total_bars * 100) if total_bars else 0.0

                # Per-symbol ticker (LTP + current bar time) for the Run Info
                # panel - the UI shows one line per symbol that refreshes each
                # progress push.
                symbol_ticks = []
                latest_bar_time: Optional[str] = None
                for r in results:
                    ct_iso = None
                    ct_raw = r.get("current_time")
                    if ct_raw is not None:
                        aware = _to_aware(ct_raw)
                        if aware is not None:
                            ct_iso = aware.isoformat()
                            if latest_bar_time is None or ct_iso > latest_bar_time:
                                latest_bar_time = ct_iso
                    symbol_ticks.append({
                        "symbol": r.get("symbol", ""),
                        "signal": r.get("final_signal", "HOLD"),
                        "price": float(r.get("current_price", 0) or 0),
                        "time": ct_iso,
                    })

                payload = {
                    "type": "progress",
                    "iteration": iteration,
                    "processed_bars": processed,
                    "total_bars": total_bars,
                    "progress_pct": round(pct, 1),
                    "running_pnl": round(running_pnl, 2),
                    "trade_count": trade_count,
                    "open_positions": open_positions,
                    "bar_time": latest_bar_time,
                    "latest_results": symbol_ticks,
                }
                if bars_buffer:
                    try:
                        from trading.bar_store import append_bars
                        append_bars(run_id, bars_buffer)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("bar_store.append_bars failed: %s", exc)
                    payload["bars"] = bars_buffer
                    bars_buffer = {}
                if live_summary is not None:
                    payload["summary"] = live_summary
                if live_metrics is not None:
                    payload["metrics"] = live_metrics
                if new_trades:
                    payload["new_trades"] = new_trades
                _send(group, payload)

            if all_done:
                break

        _persist_new_trades(run=run, engine=engine, saved_order_ids=saved_order_ids)

        summary_data = get_backtest_summary(engine)

        run.status = "stopped" if stopped_by_user else "completed"
        run.summary_json = summary_data["summary"]
        run.metrics_json = summary_data["metrics"]
        run.processed_bars = sum(g.current_index for g in generators.values())
        run.completed_at = timezone.now()
        run.save()

        _send(group, {
            "type": "completed" if not stopped_by_user else "stopped",
            "status": run.status,
            "summary": summary_data["summary"],
            "metrics": summary_data["metrics"],
            "trade_count": len(summary_data["trades"]),
        })

        logger.info("Backtest #%d %s. PnL: %s", run_id, run.status,
                    summary_data["summary"].get("total_pnl"))

    except Exception as exc:  # noqa: BLE001
        logger.error("Backtest #%d failed: %s\n%s", run_id, exc, traceback.format_exc())
        try:
            run.refresh_from_db()
            run.status = "failed"
            run.error_message = str(exc)
            run.save(update_fields=["status", "error_message"])
        except Exception:  # noqa: BLE001
            pass
        _send(group, {"type": "error", "message": str(exc)})

    finally:
        _detach_log_stream(log_handler)


# ── live task ────────────────────────────────────────────────

@shared_task(bind=True, max_retries=0, name="trading.tasks.run_live_task")
def run_live_task(self, session_id: int) -> None:
    """Execute a live trading session, streaming updates over channels."""
    from trading.models import LiveSession

    group = f"live_{session_id}"
    log_handler = _attach_log_stream(group)

    try:
        session = LiveSession.objects.get(pk=session_id)
    except LiveSession.DoesNotExist:
        logger.error("LiveSession %s missing", session_id)
        _detach_log_stream(log_handler)
        return

    session.status = "running"
    session.control = "run"
    session.celery_task_id = self.request.id or ""
    if not session.started_at:
        session.started_at = timezone.now()
    session.save(update_fields=["status", "control", "celery_task_id", "started_at"])

    saved_order_ids: Set[int] = set()

    try:
        from django.conf import settings
        from engine.bridge import (
            build_engine,
            get_backtest_summary as get_engine_summary,
            load_indicators_from_config_paths,
        )
        from engine.data.data_loader import DataLoader

        config = dict(session.config_snapshot or {})
        if not config:
            raise ValueError("No config snapshot on session")

        live_testing_cfg = config.get("live_testing") or {}
        use_testing_feed = bool(live_testing_cfg.get("enabled", False))
        if use_testing_feed:
            # In testing mode, align engine behavior with backtest path.
            bt_cfg = dict(config.get("backtest") or {})
            bt_cfg["enabled"] = True
            config["backtest"] = bt_cfg

        engine = build_engine(config)
        load_indicators_from_config_paths(
            engine,
            str(settings.INDICATORS_CONFIG_PATH),
            str(settings.TRADING_CONFIG_PATH),
        )

        data_loader = DataLoader()
        symbols = session.symbols
        allow_buy = config.get("trading", {}).get("allow_buy", True)
        allow_sell = config.get("trading", {}).get("allow_sell", False)
        refresh_interval = float(config.get("trading", {}).get("refresh_interval", 5))
        if use_testing_feed:
            # In testing mode we advance one simulated bar per second.
            refresh_interval = 0.2
        try:
            lookback_cfg = (config.get("backtest") or {}) if use_testing_feed else (config.get("trading") or {})
            live_lookback = int(lookback_cfg.get("lookback_bars") or 0)
        except (TypeError, ValueError):
            live_lookback = 0

        testing_state: Dict[str, Dict[str, Any]] = {}
        testing_api_base_url = "http://127.0.0.1:8000"
        if use_testing_feed:
            start_date, end_date, resolution = _resolve_live_feed_window(config)
            testing_api_base_url = str(live_testing_cfg.get("api_base_url") or testing_api_base_url).strip() or testing_api_base_url
            testing_state = {
                sym: {"cursor": 0, "bars": [], "done": False}
                for sym in symbols
            }

        mode_msg = "Live session started (testing feed)" if use_testing_feed else "Live session started"
        _send(group, {"type": "status", "status": "running", "message": mode_msg})

        _, log_batcher = log_handler  # type: ignore[misc]

        iteration = 0
        stopped_by_user = False

        last_bar_ts: Dict[str, int] = {}
        try:
            from trading.bar_store import list_symbols as _ls_live, read_bars as _rb_live
            for _sym in _ls_live(session_id, kind="live"):
                _prev = _rb_live(session_id, _sym, kind="live")
                if _prev:
                    last_bar_ts[_sym] = int(_prev[-1]["time"])
        except Exception as exc:  # noqa: BLE001
            logger.debug("bar_store: could not recover last_bar_ts for session %s: %s", session_id, exc)

        while True:
            log_batcher.flush()
            control = _read_control(LiveSession, session_id)
            if control == "stop":
                stopped_by_user = True
                session.status = "stopping"
                session.save(update_fields=["status"])
                _send(group, {"type": "status", "status": "stopping", "message": "Stop requested"})
                break
            if control == "pause":
                if session.status != "paused":
                    session.status = "paused"
                    session.save(update_fields=["status"])
                    _send(group, {"type": "status", "status": "paused", "message": "Paused"})
                time.sleep(1.0)
                continue
            if session.status == "paused":
                session.status = "running"
                session.save(update_fields=["status"])
                _send(group, {"type": "status", "status": "running", "message": "Resumed"})

            iteration += 1
            results: List[Dict[str, Any]] = []
            live_bars: Dict[str, List[Dict[str, Any]]] = {}
            persist_bars: Dict[str, List[Dict[str, Any]]] = {}
            symbol_ticks: List[Dict[str, Any]] = []
            latest_bar_time: Optional[str] = None

            for symbol in symbols:
                try:
                    if use_testing_feed:
                        df = _next_testing_slice_from_api(
                            state=testing_state,
                            symbol=symbol,
                            start_date=start_date,
                            end_date=end_date,
                            api_base_url=testing_api_base_url,
                        )
                    else:
                        df = data_loader.load_symbol_data(
                            symbol,
                            config.get("date_range", {}).get("start_date", ""),
                            config.get("date_range", {}).get("end_date", ""),
                            config.get("resolution", "1"),
                        )
                    if df is None or df.empty:
                        continue
                    df = data_loader.prepare_for_indicators(df)
                    if live_lookback > 0 and len(df) > live_lookback:
                        df = df.tail(live_lookback)
                    result = engine.analyze_symbol(df, symbol, verbose=False)

                    current_price = float(df["close"].iloc[-1])
                    signal = result.get("final_signal", "HOLD")

                    bar_time = None
                    for col in ("datetime", "date", "timestamp", "time"):
                        if col in df.columns:
                            val = df[col].iloc[-1]
                            aware = _to_aware(val)
                            if aware is not None:
                                bar_time = aware
                                break
                    if bar_time is None:
                        bar_time = timezone.now()
                    bar_iso = bar_time.isoformat()
                    if latest_bar_time is None or bar_iso > latest_bar_time:
                        latest_bar_time = bar_iso

                    bars_all = _df_to_bars(df)
                    if bars_all:
                        prev_ts = last_bar_ts.get(symbol, 0)
                        fresh = [b for b in bars_all if b["time"] > prev_ts]
                        payload_list = list(fresh)
                        if not payload_list or payload_list[-1]["time"] != bars_all[-1]["time"]:
                            payload_list.append(bars_all[-1])
                        live_bars[symbol] = payload_list
                        if fresh:
                            persist_bars[symbol] = fresh
                            last_bar_ts[symbol] = fresh[-1]["time"]

                    # TradingEngine exposes a single entry-point that handles
                    # entries, position checks and exit-strategy evaluation.
                    # analyze_symbol already ran the exit logic, so we only
                    # need to gate unwanted entries here and call the
                    # decision executor once.
                    gated = signal
                    if gated == "BUY" and not allow_buy:
                        gated = "HOLD"
                    elif gated == "SELL" and not allow_sell:
                        gated = "HOLD"

                    decision = dict(result)
                    decision["symbol"] = symbol
                    decision["final_signal"] = gated
                    decision["latest_price"] = current_price
                    decision["current_price"] = current_price
                    engine_timestamp = (
                        bar_time.replace(tzinfo=None) if timezone.is_aware(bar_time) else bar_time
                    )
                    decision["current_time"] = engine_timestamp

                    qty = _resolve_quantity_like_backtest(config, symbol)
                    engine.execute_trading_decision(
                        decision,
                        quantity=qty,
                        df=df,
                        current_timestamp=engine_timestamp,
                    )

                    results.append({
                        "symbol": symbol,
                        "signal": signal,
                        "price": current_price,
                        "time": bar_iso,
                        "indicators": result.get("indicator_signals", {}),
                    })
                    symbol_ticks.append({
                        "symbol": symbol,
                        "signal": signal,
                        "price": current_price,
                        "time": bar_iso,
                    })
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Live analysis error for %s: %s", symbol, exc)

            # Persist newly closed trades + cache bars.
            new_trades = _persist_new_live_trades(
                session=session, engine=engine, saved_order_ids=saved_order_ids,
            )
            if persist_bars:
                try:
                    from trading.bar_store import append_bars
                    append_bars(session_id, persist_bars, kind="live")
                except Exception as exc:  # noqa: BLE001
                    logger.debug("bar_store.append_bars failed: %s", exc)

            # Live summary + metrics (same shape as the backtest payload so the
            # frontend can share one renderer).
            try:
                live = get_engine_summary(engine)
                live_summary = live["summary"]
                live_metrics = live["metrics"]
                total_pnl = float(live_summary.get("total_pnl", 0))
                trade_count = int(live_metrics.get("total_trades", 0))
            except Exception as exc:  # noqa: BLE001
                logger.debug("live summary failed: %s", exc)
                live_summary = None
                live_metrics = None
                closed = engine.get_closed_orders()
                total_pnl = float(closed["pnl"].sum()) if not closed.empty else 0.0
                trade_count = len(closed) if not closed.empty else 0

            session.total_pnl = total_pnl
            session.total_trades = trade_count
            session.iterations = iteration
            if live_summary is not None:
                session.summary_json = live_summary
            if live_metrics is not None:
                session.metrics_json = live_metrics
            session.save(update_fields=[
                "total_pnl", "total_trades", "iterations",
                "summary_json", "metrics_json",
            ])

            open_positions = _serialize_open_positions(engine.get_open_positions())

            update_payload: Dict[str, Any] = {
                "type": "update",
                "iteration": iteration,
                "results": results,
                "total_pnl": round(total_pnl, 2),
                "running_pnl": round(total_pnl, 2),
                "trade_count": trade_count,
                "open_positions": open_positions,
                "bar_time": latest_bar_time,
                "latest_results": symbol_ticks,
            }
            if live_bars:
                update_payload["bars"] = live_bars
            if live_summary is not None:
                update_payload["summary"] = live_summary
            if live_metrics is not None:
                update_payload["metrics"] = live_metrics
            if new_trades:
                update_payload["new_trades"] = new_trades
            _send(group, update_payload)

            if use_testing_feed and _testing_feed_complete(symbols, testing_state):
                _send(group, {
                    "type": "status",
                    "status": "stopping",
                    "message": "Live testing feed completed",
                })
                break

            time.sleep(refresh_interval)

        # Final persist + summary refresh.
        _persist_new_live_trades(session=session, engine=engine, saved_order_ids=saved_order_ids)
        try:
            final = get_engine_summary(engine)
            session.summary_json = final["summary"]
            session.metrics_json = final["metrics"]
        except Exception:  # noqa: BLE001
            pass

        session.status = "stopped" if stopped_by_user else "stopped"
        session.stopped_at = timezone.now()
        session.save()

        _send(group, {
            "type": "stopped",
            "status": session.status,
            "summary": session.summary_json,
            "metrics": session.metrics_json,
            "trade_count": session.total_trades,
            "total_pnl": round(session.total_pnl, 2),
            "message": "Live session stopped",
        })

    except Exception as exc:  # noqa: BLE001
        logger.error("Live session #%d failed: %s\n%s", session_id, exc, traceback.format_exc())
        try:
            session.refresh_from_db()
            session.status = "error"
            session.error_message = str(exc)
            session.save(update_fields=["status", "error_message"])
        except Exception:  # noqa: BLE001
            pass
        _send(group, {"type": "error", "message": str(exc)})

    finally:
        _detach_log_stream(log_handler)


# ── optimization task ────────────────────────────────────────

@shared_task(bind=True, max_retries=0, name="trading.tasks.run_optimization_task")
def run_optimization_task(self, run_id: int) -> None:
    """Run a parameter optimization (grid or random search).

    Each parameter combination is a "trial": we apply the overrides on top of
    the run's ``config_snapshot``, run a full backtest using cached symbol
    data, then persist the metrics into an ``OptimizationTrial`` row. The
    best trial so far is tracked on the ``OptimizationRun`` and broadcast over
    the ``optimization_<id>`` channels group after each completed trial.
    """
    from trading.models import OptimizationRun

    group = f"optimization_{run_id}"
    log_handler = _attach_log_stream(group)
    _, log_batcher = log_handler

    try:
        opt_run = OptimizationRun.objects.get(pk=run_id)
    except OptimizationRun.DoesNotExist:
        logger.error("OptimizationRun %s missing", run_id)
        _detach_log_stream(log_handler)
        return

    opt_run.status = "running"
    opt_run.control = "run"
    opt_run.celery_task_id = self.request.id or ""
    opt_run.save(update_fields=["status", "control", "celery_task_id"])

    _send(group, {
        "type": "status",
        "status": "running",
        "message": "Preparing optimization...",
    })

    try:
        from django.conf import settings
        from engine.bridge import (
            build_engine,
            create_backtest_generators,
            get_backtest_summary,
            load_indicators_from_config_paths,
            run_backtest_iteration,
        )
        from engine.data.data_loader import DataLoader

        base_config = dict(opt_run.config_snapshot or {})
        if not base_config:
            raise ValueError("No config snapshot on optimization run")

        symbols: List[str] = list(opt_run.symbols or [])
        if not symbols:
            raise ValueError("No symbols configured for optimization")

        method = opt_run.method or "grid"
        objective = opt_run.objective or "total_pnl"
        max_trials = int(opt_run.max_trials or 50)
        min_trades = int(opt_run.min_trades or 0)
        param_space = list(opt_run.parameter_space or [])
        if not param_space:
            raise ValueError("No parameters configured for optimization")

        resolved_space = _resolve_parameter_space(param_space)
        if method == "random":
            combinations = _random_combinations(resolved_space, max_trials)
        else:
            combinations = _grid_combinations(resolved_space, max_trials)

        total = len(combinations)
        if total == 0:
            raise ValueError("Parameter space resolved to 0 combinations")

        opt_run.total_trials = total
        opt_run.save(update_fields=["total_trials"])

        # Pre-load market data once and reuse for every trial.
        loader = DataLoader()
        data_dir = base_config.get("data_dir", str(settings.BASE_DIR / "data"))
        loaded_frames: Dict[str, Any] = {}
        for symbol in symbols:
            df = _load_symbol_dataframe(
                loader=loader,
                symbol=symbol,
                start_date=opt_run.start_date,
                end_date=opt_run.end_date,
                resolution=opt_run.resolution,
                data_dir=data_dir,
            )
            if df is not None and not getattr(df, "empty", True):
                loaded_frames[symbol] = df
        if not loaded_frames:
            raise ValueError(
                "Could not load any market data for the selected symbols. "
                "Upload matching CSVs or check Fyers configuration."
            )

        _send(group, {
            "type": "status",
            "status": "running",
            "message": f"Loaded {len(loaded_frames)} symbols. Starting {total} trials.",
            "total_trials": total,
            "loaded_symbols": list(loaded_frames.keys()),
        })

        # Detect indicators that the sweep targets but that are currently
        # `enabled: false`. The per-trial YAML helper flips them on for the
        # run, and we both persist + stream the list so the UI can warn.
        auto_enabled = _compute_auto_enabled_indicators(
            param_space, str(settings.INDICATORS_CONFIG_PATH),
        )
        if auto_enabled:
            try:
                snapshot = dict(opt_run.config_snapshot or {})
                meta = dict(snapshot.get("__opt_meta__") or {})
                meta["auto_enabled_indicators"] = auto_enabled
                snapshot["__opt_meta__"] = meta
                opt_run.config_snapshot = snapshot
                opt_run.save(update_fields=["config_snapshot"])
            except Exception as exc:  # noqa: BLE001
                logger.warning("Run %s: failed to persist auto-enable meta: %s", run_id, exc)
        _send(group, {
            "type": "run_meta",
            "auto_enabled_indicators": auto_enabled,
        })

        worker_count = max(1, int(opt_run.worker_count or 1))
        ctx: Dict[str, Any] = {
            "run_id": run_id,
            "group": group,
            "start_date": opt_run.start_date,
            "end_date": opt_run.end_date,
            "resolution": opt_run.resolution,
            "data_dir": data_dir,
            "objective": objective,
            "min_trades": min_trades,
            "indicators_path": str(settings.INDICATORS_CONFIG_PATH),
            "trading_path": str(settings.TRADING_CONFIG_PATH),
        }

        best_value: Optional[float] = None
        best_trial_idx: Optional[int] = None
        stopped = False

        def _absorb_trial_result(result: Dict[str, Any]) -> None:
            """Apply a child's trial result to the run-level scoreboard.

            Workers stream `trial_progress` themselves; the coordinator owns
            `trial_completed` (run-wide best tracking, completed_trials count)
            so the UI sees a single coherent leaderboard regardless of which
            worker finished the trial.
            """
            nonlocal best_value, best_trial_idx
            t_idx = result.get("index")
            t_status = result.get("status", "failed")
            t_params = result.get("params", {})
            t_summary = result.get("summary")
            t_metrics = result.get("metrics")
            obj_value = result.get("objective_value")
            t_error = result.get("error", "")

            is_best = False
            if obj_value is not None and (best_value is None or obj_value > best_value):
                best_value = obj_value
                best_trial_idx = t_idx
                opt_run.best_trial_index = t_idx
                opt_run.best_params_json = t_params
                opt_run.best_metrics_json = t_metrics
                opt_run.best_summary_json = t_summary
                is_best = True

            opt_run.completed_trials = (opt_run.completed_trials or 0) + 1
            opt_run.save(update_fields=[
                "completed_trials",
                "best_trial_index",
                "best_params_json",
                "best_metrics_json",
                "best_summary_json",
            ])

            payload: Dict[str, Any] = {
                "type": "trial_completed",
                "index": t_idx,
                "total": total,
                "params": t_params,
                "summary": t_summary,
                "metrics": t_metrics,
                "objective": objective,
                "objective_value": obj_value,
                "is_best": is_best,
                "best_objective_value": best_value,
                "best_index": best_trial_idx,
                "trial_status": t_status,
                "completed_trials": opt_run.completed_trials,
                "total_trials": total,
                "progress_pct": round(opt_run.completed_trials / total * 100, 1),
                "iteration": result.get("iteration", 0),
                "processed_bars": result.get("processed_bars", 0),
                "total_bars": result.get("total_bars", 0),
                "running_pnl": round(float((t_summary or {}).get("total_pnl", 0) or 0), 2),
                "trade_count": int(result.get("trade_count", 0) or 0),
            }
            if t_error:
                payload["error_message"] = t_error
            _send(group, payload)

        if worker_count <= 1:
            # Sequential path: behaves exactly like before but flows through the
            # same `_run_one_trial` body so there's one code path to maintain.
            global _POOL_FRAMES, _POOL_BASE_CONFIG
            _POOL_FRAMES = loaded_frames
            _POOL_BASE_CONFIG = base_config

            for idx, params in enumerate(combinations):
                log_batcher.flush()

                while True:
                    control = _read_control(OptimizationRun, run_id)
                    if control == "stop":
                        opt_run.status = "stopping"
                        opt_run.save(update_fields=["status"])
                        _send(group, {
                            "type": "status",
                            "status": "stopping",
                            "message": "Stop requested",
                        })
                        raise _OptimizationStopped()
                    if control == "pause":
                        if opt_run.status != "paused":
                            opt_run.status = "paused"
                            opt_run.save(update_fields=["status"])
                            _send(group, {
                                "type": "status",
                                "status": "paused",
                                "message": "Paused",
                            })
                        time.sleep(0.5)
                        continue
                    if opt_run.status == "paused":
                        opt_run.status = "running"
                        opt_run.save(update_fields=["status"])
                        _send(group, {
                            "type": "status",
                            "status": "running",
                            "message": "Resumed",
                        })
                    break

                result = _run_one_trial(idx, params, ctx)
                if result.get("status") == "stopped":
                    raise _OptimizationStopped()
                _absorb_trial_result(result)
        else:
            # Parallel path: brand-new Python subprocesses via
            # ``subprocess.Popen``. ``ProcessPoolExecutor`` is intentionally
            # not used here -- its internal ``multiprocessing.Queue`` relies
            # on an OS-thread feeder that breaks under Celery's gevent /
            # eventlet pools (the symptom in the wild is
            # ``OSError: handle is closed`` from
            # ``multiprocessing.queues._feed``). Plain subprocesses inherit
            # nothing from the monkey-patched parent and communicate by a
            # one-shot stdin payload + a result file, which works regardless
            # of the Celery pool flag.
            import subprocess
            import shutil
            import pickle
            import tempfile

            _send(group, {
                "type": "status",
                "status": "running",
                "message": f"Spawning {worker_count} workers (subprocess)...",
            })

            tmp_dir = Path(tempfile.mkdtemp(prefix=f"opt_run_{run_id}_"))
            frames_path = tmp_dir / "frames.pkl"
            try:
                with open(frames_path, "wb") as f:
                    pickle.dump(loaded_frames, f, protocol=pickle.HIGHEST_PROTOCOL)
            except Exception as exc:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise RuntimeError(f"failed to serialize symbol data: {exc}") from exc

            # In-flight bookkeeping: each entry is
            # ``proc -> (idx, params, result_path)``.
            in_flight: Dict[Any, Tuple[int, Dict[str, Any], Path]] = {}
            queue: List[Tuple[int, Dict[str, Any]]] = list(enumerate(combinations))
            last_control = "run"
            last_control_check = 0.0
            paused_announced = False

            child_env = os.environ.copy()
            child_env.setdefault("DJANGO_SETTINGS_MODULE", "web_platform.settings")
            child_env.setdefault("PYTHONIOENCODING", "utf-8")
            child_env.setdefault("PYTHONUNBUFFERED", "1")

            creation_flags = 0
            if hasattr(subprocess, "CREATE_NO_WINDOW"):
                creation_flags = subprocess.CREATE_NO_WINDOW

            def _spawn(idx: int, params: Dict[str, Any]):
                """Launch one worker subprocess for trial ``idx``.

                The child reads its single-line JSON payload from stdin,
                executes ``_run_one_trial``, writes the result file, and
                exits. We pipe stdin (to send the payload) and discard
                stdout/stderr -- engine logs would otherwise flood the
                pipes and deadlock the child when its buffers fill up.
                """
                result_path = tmp_dir / f"result_{idx}.json"
                payload = {
                    "idx": idx,
                    "params": params,
                    "ctx": ctx,
                    "base_config": base_config,
                    "frames_path": str(frames_path),
                    "result_path": str(result_path),
                }
                try:
                    proc = subprocess.Popen(
                        [sys.executable, "-m", "trading.optimization_worker"],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        cwd=str(settings.BASE_DIR),
                        env=child_env,
                        creationflags=creation_flags,
                    )
                    proc.stdin.write(json.dumps(payload).encode("utf-8"))
                    proc.stdin.close()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Failed to spawn worker for trial %s: %s", idx, exc)
                    _absorb_trial_result({
                        "index": idx, "status": "failed", "params": params,
                        "error": f"spawn failed: {exc}",
                    })
                    return
                in_flight[proc] = (idx, params, result_path)

            def _collect_finished() -> int:
                """Reap any subprocess that has exited; absorb its result."""
                finished = [p for p in list(in_flight.keys()) if p.poll() is not None]
                for proc in finished:
                    idx, params, result_path = in_flight.pop(proc)
                    try:
                        if result_path.exists():
                            with open(result_path, "r", encoding="utf-8") as f:
                                result = json.load(f)
                        else:
                            result = {
                                "index": idx, "status": "failed", "params": params,
                                "error": f"worker exited (code {proc.returncode}) with no result file",
                            }
                    except Exception as exc:  # noqa: BLE001
                        result = {
                            "index": idx, "status": "failed", "params": params,
                            "error": f"result parse failed: {exc}",
                        }
                    finally:
                        try:
                            if result_path.exists():
                                result_path.unlink()
                        except Exception:  # noqa: BLE001
                            pass

                    if result.get("status") == "stopped":
                        nonlocal_state["stopped"] = True
                    else:
                        _absorb_trial_result(result)
                return len(finished)

            # Closures can't rebind outer-function locals; bag stop state
            # in a dict so `_collect_finished` can flip it.
            nonlocal_state: Dict[str, bool] = {"stopped": False}

            try:
                while len(in_flight) < worker_count and queue:
                    idx, params = queue.pop(0)
                    _spawn(idx, params)

                while in_flight or queue:
                    log_batcher.flush()

                    now = time.monotonic()
                    if now - last_control_check >= 1.0:
                        last_control_check = now
                        last_control = _read_control(OptimizationRun, run_id) or "run"

                    if last_control == "stop":
                        nonlocal_state["stopped"] = True
                        opt_run.status = "stopping"
                        opt_run.save(update_fields=["status"])
                        _send(group, {
                            "type": "status",
                            "status": "stopping",
                            "message": "Stop requested",
                        })
                        # Children re-read the control flag on their bar loop
                        # and exit gracefully on their own; give them a short
                        # grace period and then hard-kill any holdouts.
                        deadline = time.monotonic() + 8.0
                        for proc in list(in_flight.keys()):
                            remaining = max(0.0, deadline - time.monotonic())
                            try:
                                proc.wait(timeout=remaining)
                            except subprocess.TimeoutExpired:
                                try:
                                    proc.kill()
                                except Exception:  # noqa: BLE001
                                    pass
                        _collect_finished()
                        break

                    if last_control == "pause":
                        if not paused_announced:
                            paused_announced = True
                            opt_run.status = "paused"
                            opt_run.save(update_fields=["status"])
                            _send(group, {
                                "type": "status",
                                "status": "paused",
                                "message": "Paused (in-flight trials will finish)",
                            })
                    else:
                        if paused_announced:
                            paused_announced = False
                            opt_run.status = "running"
                            opt_run.save(update_fields=["status"])
                            _send(group, {
                                "type": "status",
                                "status": "running",
                                "message": "Resumed",
                            })
                        while len(in_flight) < worker_count and queue:
                            idx, params = queue.pop(0)
                            _spawn(idx, params)

                    finished = _collect_finished()
                    if not finished:
                        # Sleep briefly under eventlet/gevent this yields to
                        # other greenlets, so the Channels layer / log batcher
                        # keep moving while children crunch.
                        time.sleep(0.2)

                stopped = nonlocal_state["stopped"]
                if stopped:
                    raise _OptimizationStopped()
            finally:
                # Reap anything still alive, then nuke the scratch dir.
                for proc in list(in_flight.keys()):
                    try:
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait(timeout=2)
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                except Exception:  # noqa: BLE001
                    pass

        opt_run.status = "completed"
        opt_run.completed_at = timezone.now()
        opt_run.save()

        _send(group, {
            "type": "completed",
            "status": "completed",
            "best_index": best_trial_idx,
            "best_params": opt_run.best_params_json,
            "best_metrics": opt_run.best_metrics_json,
            "best_summary": opt_run.best_summary_json,
            "completed_trials": opt_run.completed_trials,
            "total_trials": total,
        })

        logger.info(
            "Optimization #%d completed. best=%s value=%s",
            run_id, best_trial_idx, best_value,
        )

    except _OptimizationStopped:
        try:
            opt_run.refresh_from_db()
            opt_run.status = "stopped"
            opt_run.completed_at = timezone.now()
            opt_run.save(update_fields=["status", "completed_at"])
        except Exception:  # noqa: BLE001
            pass
        _send(group, {
            "type": "stopped",
            "status": "stopped",
            "best_index": opt_run.best_trial_index,
            "best_params": opt_run.best_params_json,
            "best_metrics": opt_run.best_metrics_json,
            "best_summary": opt_run.best_summary_json,
            "completed_trials": opt_run.completed_trials,
            "total_trials": opt_run.total_trials,
        })

    except Exception as exc:  # noqa: BLE001
        logger.error("Optimization #%d failed: %s\n%s", run_id, exc, traceback.format_exc())
        try:
            opt_run.refresh_from_db()
            opt_run.status = "failed"
            opt_run.error_message = str(exc)
            opt_run.save(update_fields=["status", "error_message"])
        except Exception:  # noqa: BLE001
            pass
        _send(group, {"type": "error", "message": str(exc)})

    finally:
        _detach_log_stream(log_handler)


class _OptimizationStopped(RuntimeError):
    """Signals graceful early termination of the optimization loop."""


def _pool_init(loaded_frames: Dict[str, Any], base_config: Dict[str, Any]) -> None:
    """ProcessPoolExecutor initializer.

    Runs **once per child process** when the pool starts:
    - Boots Django so models, settings and channels are usable.
    - Closes any DB connection handles inherited from the parent so each
      worker opens its own (otherwise SQLite/Postgres can wedge under load).
    - Caches the preloaded symbol dataframes and base config in module-level
      globals so subsequent trials on this worker pay zero load cost.
    """
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "web_platform.settings")
    try:
        import django
        django.setup()
        from django.db import connections
        connections.close_all()
    except Exception as exc:  # noqa: BLE001
        print(f"_pool_init: django setup failed: {exc}")

    global _POOL_FRAMES, _POOL_BASE_CONFIG
    _POOL_FRAMES = loaded_frames
    _POOL_BASE_CONFIG = base_config


def _run_one_trial(
    idx: int, params: Dict[str, Any], ctx: Dict[str, Any],
) -> Dict[str, Any]:
    """Execute a single optimization trial.

    Designed to be pickled and submitted to a ``ProcessPoolExecutor``: all
    inputs are plain dicts and all heavy state (dataframes, base config)
    comes from module-level globals populated by ``_pool_init``. Streams
    ``trial_started`` / ``trial_progress`` payloads to the
    ``optimization_<run_id>`` channels group directly so the UI updates in
    real time regardless of which worker picked the trial up.

    Returns a dict consumed by the coordinator to update the run-level
    scoreboard and broadcast ``trial_completed``.
    """
    from django.conf import settings
    from django.db import connections
    from trading.models import OptimizationRun, OptimizationTrial
    from engine.bridge import (
        build_engine,
        create_backtest_generators,
        get_backtest_summary,
        load_indicators_from_config_paths,
        run_backtest_iteration,
    )

    loaded_frames = _POOL_FRAMES
    base_config = _POOL_BASE_CONFIG
    if loaded_frames is None or base_config is None:
        return {
            "index": idx,
            "status": "failed",
            "params": params,
            "error": "Trial context not initialized",
        }

    group = ctx["group"]
    run_id = ctx["run_id"]

    try:
        connections.close_if_unusable_or_obsolete()
    except Exception:  # noqa: BLE001
        pass

    trial_config = _build_trial_config(base_config, params)

    try:
        trial, _ = OptimizationTrial.objects.update_or_create(
            run_id=run_id, index=idx,
            defaults={
                "params_json": params,
                "status": "running",
                "started_at": timezone.now(),
                "error_message": "",
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Trial %s row create failed: %s", idx, exc)
        return {
            "index": idx,
            "status": "failed",
            "params": params,
            "error": str(exc),
        }

    _send(group, {
        "type": "trial_started",
        "index": idx,
        "params": params,
    })

    if _read_control(OptimizationRun, run_id) == "stop":
        trial.status = "skipped"
        trial.error_message = "Stopped by user"
        trial.completed_at = timezone.now()
        trial.save()
        return {"index": idx, "status": "stopped", "params": params}

    # Any param paths under `indicators.*` need to flow into
    # ``indicators_config.yaml`` (the file the IndicatorLoader actually reads),
    # not just the trading_config snapshot. We materialize a per-trial copy of
    # the indicators YAML with those overrides applied and feed that path to
    # the loader. Falls back to the global path when the trial only sweeps
    # non-indicator parameters.
    indicators_yaml_override = _maybe_build_indicator_yaml(idx, params, ctx)
    indicators_path_for_trial = indicators_yaml_override or ctx["indicators_path"]

    try:
        engine = build_engine(trial_config)
        load_indicators_from_config_paths(
            engine,
            indicators_path_for_trial,
            ctx["trading_path"],
        )

        generators = create_backtest_generators(
            list(loaded_frames.keys()),
            ctx["start_date"],
            ctx["end_date"],
            ctx["resolution"],
            data_dir=ctx["data_dir"],
            dataframes=loaded_frames,
        )
        if not generators:
            raise ValueError("No data generators created for trial")

        allow_buy = trial_config.get("trading", {}).get("allow_buy", True)
        allow_sell = trial_config.get("trading", {}).get("allow_sell", False)

        total_bars = sum(len(g.full_data) for g in generators.values())

        _send(group, {
            "type": "trial_progress",
            "index": idx,
            "iteration": 0,
            "processed_bars": 0,
            "total_bars": total_bars,
            "progress_pct": 0.0,
            "running_pnl": 0.0,
            "trade_count": 0,
            "open_positions": [],
            "latest_results": [],
            "summary": None,
            "metrics": None,
        })

        trial_seen_orders: Set[int] = set()
        iteration = 0
        processed_bars = 0
        last_push = 0.0
        PUSH_EVERY_SEC = 0.4
        stop_requested = False

        while True:
            control = _read_control(OptimizationRun, run_id)
            if control == "stop":
                stop_requested = True
                break
            if control == "pause":
                time.sleep(0.5)
                continue

            iteration += 1
            results = run_backtest_iteration(
                engine, generators, trial_config,
                allow_buy=allow_buy, allow_sell=allow_sell,
            )
            processed_bars = sum(g.current_index for g in generators.values())
            all_done = all(g.is_complete() for g in generators.values())

            now = time.monotonic()
            if all_done or (now - last_push) >= PUSH_EVERY_SEC:
                last_push = now

                new_trades = _collect_new_trial_trades(engine, trial_seen_orders)

                try:
                    partial = get_backtest_summary(engine)
                    partial_summary = partial["summary"]
                    partial_metrics = partial["metrics"]
                    running_pnl = float(partial_summary.get("total_pnl", 0) or 0)
                    trade_count = int(partial_metrics.get("total_trades", 0) or 0)
                except Exception:  # noqa: BLE001
                    partial_summary = None
                    partial_metrics = None
                    closed_df = engine.get_closed_orders()
                    running_pnl = (
                        float(closed_df["pnl"].sum())
                        if closed_df is not None and not closed_df.empty else 0.0
                    )
                    trade_count = (
                        len(closed_df) if closed_df is not None and not closed_df.empty else 0
                    )

                open_positions = _serialize_open_positions(engine.get_open_positions())

                symbol_ticks: List[Dict[str, Any]] = []
                latest_bar_time: Optional[str] = None
                for r in results:
                    ct_iso = None
                    ct_raw = r.get("current_time")
                    if ct_raw is not None:
                        aware = _to_aware(ct_raw)
                        if aware is not None:
                            ct_iso = aware.isoformat()
                            if latest_bar_time is None or ct_iso > latest_bar_time:
                                latest_bar_time = ct_iso
                    symbol_ticks.append({
                        "symbol": r.get("symbol", ""),
                        "signal": r.get("final_signal", "HOLD"),
                        "price": float(r.get("current_price", 0) or 0),
                        "time": ct_iso,
                    })

                pct = (processed_bars / total_bars * 100) if total_bars else 0.0
                payload: Dict[str, Any] = {
                    "type": "trial_progress",
                    "index": idx,
                    "iteration": iteration,
                    "processed_bars": processed_bars,
                    "total_bars": total_bars,
                    "progress_pct": round(pct, 1),
                    "running_pnl": round(running_pnl, 2),
                    "trade_count": trade_count,
                    "open_positions": open_positions,
                    "bar_time": latest_bar_time,
                    "latest_results": symbol_ticks,
                    "summary": partial_summary,
                    "metrics": partial_metrics,
                }
                if new_trades:
                    payload["new_trades"] = new_trades
                _send(group, payload)
            if all_done:
                break

        if stop_requested:
            trial.status = "skipped"
            trial.error_message = "Stopped by user"
            trial.completed_at = timezone.now()
            trial.save()
            return {"index": idx, "status": "stopped", "params": params}

        tail_trades = _collect_new_trial_trades(engine, trial_seen_orders)
        if tail_trades:
            _send(group, {
                "type": "trial_progress",
                "index": idx,
                "iteration": iteration,
                "processed_bars": processed_bars,
                "total_bars": total_bars,
                "progress_pct": 100.0,
                "new_trades": tail_trades,
            })

        summary_data = get_backtest_summary(engine)
        summary = summary_data["summary"]
        metrics = summary_data["metrics"]
        trade_count = int(metrics.get("total_trades", 0))

        min_trades = int(ctx.get("min_trades", 0) or 0)
        if trade_count < min_trades:
            trial.status = "skipped"
            obj_value = None
        else:
            obj_value = _extract_objective(ctx.get("objective", "total_pnl"), summary, metrics)
            trial.status = "done"
            trial.objective_value = obj_value

        trial.summary_json = summary
        trial.metrics_json = metrics
        trial.total_trades = trade_count
        trial.total_pnl = float(summary.get("total_pnl", 0) or 0)
        trial.returns_pct = float(summary.get("returns_pct", 0) or 0)
        trial.win_rate = float(metrics.get("win_rate", 0) or 0)
        trial.profit_factor = float(metrics.get("profit_factor", 0) or 0)
        trial.expectancy = float(metrics.get("expectancy", 0) or 0)
        trial.max_win = float(metrics.get("max_win", 0) or 0)
        trial.max_loss = float(metrics.get("max_loss", 0) or 0)
        trial.completed_at = timezone.now()
        trial.save()

        return {
            "index": idx,
            "status": trial.status,
            "params": params,
            "summary": summary,
            "metrics": metrics,
            "objective_value": obj_value,
            "iteration": iteration,
            "processed_bars": processed_bars,
            "total_bars": total_bars,
            "trade_count": trade_count,
        }

    except Exception as exc:  # noqa: BLE001
        logger.warning("Trial %s failed: %s\n%s", idx, exc, traceback.format_exc())
        try:
            trial.status = "failed"
            trial.error_message = str(exc)
            trial.completed_at = timezone.now()
            trial.save()
        except Exception:  # noqa: BLE001
            pass
        return {
            "index": idx,
            "status": "failed",
            "params": params,
            "error": str(exc),
        }
    finally:
        if indicators_yaml_override:
            try:
                os.unlink(indicators_yaml_override)
            except Exception:  # noqa: BLE001
                pass


def _compute_auto_enabled_indicators(
    parameter_space: List[Dict[str, Any]],
    indicators_yaml_path: str,
) -> List[str]:
    """Return indicator names that the sweep would silently auto-enable.

    Cross-reference each ``indicators.<name>.*`` path in the parameter space
    with the current ``enabled`` flag in ``indicators_config.yaml``. Names that
    show up in the sweep but are ``enabled: false`` today are the ones the
    per-trial YAML will flip on; the UI shows a notice listing them. Names that
    are already enabled don't need a notice (the user didn't change anything
    for them).
    """
    swept: Set[str] = set()
    for entry in parameter_space or []:
        path = (entry or {}).get("path", "") or ""
        if not path.startswith("indicators."):
            continue
        parts = path.split(".")
        if len(parts) >= 2 and parts[1]:
            swept.add(parts[1])

    if not swept:
        return []

    try:
        import yaml as _yaml
        with open(indicators_yaml_path, "r", encoding="utf-8") as f:
            ind_cfg = _yaml.safe_load(f) or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Unable to read indicators_config.yaml: %s", exc)
        return []

    cur = (ind_cfg.get("indicators") or {})
    auto_enabled = sorted(
        name for name in swept
        if not bool((cur.get(name) or {}).get("enabled", False))
    )
    return auto_enabled


def _maybe_build_indicator_yaml(
    idx: int, params: Dict[str, Any], ctx: Dict[str, Any],
) -> Optional[str]:
    """Materialize a per-trial ``indicators_config.yaml`` if needed.

    The IndicatorLoader reads tunable parameters from the file at
    ``indicators_config.yaml``, NOT from the in-memory trading config dict
    that the optimization task patches with overrides. To make
    ``indicators.<name>.weight`` and ``indicators.<name>.params.<key>`` sweeps
    actually take effect, we load the base YAML, apply each indicator-scoped
    override on top, and write the result to a temp file whose path we return.

    Returns ``None`` if the trial has no indicator overrides, signalling that
    the caller should keep using the global ``indicators_config.yaml``.
    """
    indicator_overrides = {
        k: v for k, v in (params or {}).items() if k.startswith("indicators.")
    }
    if not indicator_overrides:
        return None

    import yaml as _yaml
    import tempfile

    base_path = ctx.get("indicators_path")
    if not base_path:
        return None

    try:
        with open(base_path, "r", encoding="utf-8") as f:
            ind_cfg = _yaml.safe_load(f) or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Trial %s: failed to read indicators_config.yaml: %s", idx, exc)
        return None

    indicator_names_touched: Set[str] = set()
    for path, value in indicator_overrides.items():
        _set_dotted(ind_cfg, path, value)
        # path looks like `indicators.<name>.<...>` — capture the <name>.
        parts = path.split(".")
        if len(parts) >= 2:
            indicator_names_touched.add(parts[1])

    # Force-enable every indicator the trial is sweeping. Sweeping a `weight`
    # or `params.*` for an indicator that's `enabled: false` in the source
    # YAML would otherwise be a silent no-op: IndicatorLoader skips disabled
    # indicators entirely, so every trial would produce identical results.
    indicators_block = ind_cfg.setdefault("indicators", {})
    for name in indicator_names_touched:
        block = indicators_block.setdefault(name, {})
        if not block.get("enabled", False):
            block["enabled"] = True

    try:
        tmpf = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=f"_ind_t{idx}.yaml", delete=False,
        )
        _yaml.safe_dump(ind_cfg, tmpf)
        tmpf.close()
        return tmpf.name
    except Exception as exc:  # noqa: BLE001
        logger.warning("Trial %s: failed to write trial indicators yaml: %s", idx, exc)
        return None


def _resolve_parameter_space(space: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalise each space entry to ``{path, values: [list of values]}``.

    Accepts either ``values: [...]`` directly or a numeric range described as
    ``min/max/step``. Range bounds are inclusive on the ``min`` side and
    expanded floats are rounded to 6 decimal places to avoid jitter when
    rendering them back in the UI.
    """
    out: List[Dict[str, Any]] = []
    for entry in space:
        path = str(entry.get("path", "")).strip()
        if not path:
            continue
        if entry.get("values"):
            values = list(entry["values"])
        else:
            try:
                lo = float(entry.get("min"))
                hi = float(entry.get("max"))
                step = float(entry.get("step") or 0)
            except (TypeError, ValueError):
                continue
            if step <= 0 or hi < lo:
                continue
            values = []
            v = lo
            # `<= hi + step/2` handles the typical float drift on the last tick.
            while v <= hi + step / 2.0:
                values.append(round(v, 6))
                v += step
        if not values:
            continue
        param_type = entry.get("type") or "float"
        if param_type == "int":
            values = [int(round(float(v))) for v in values]
        elif param_type == "bool":
            values = [bool(v) for v in values]
        out.append({
            "path": path,
            "values": values,
            "type": param_type,
        })
    return out


def _grid_combinations(
    space: List[Dict[str, Any]], max_trials: int,
) -> List[Dict[str, Any]]:
    from itertools import product

    paths = [p["path"] for p in space]
    value_lists = [p["values"] for p in space]
    combos: List[Dict[str, Any]] = []
    for combo in product(*value_lists):
        combos.append(dict(zip(paths, combo)))
        if max_trials and len(combos) >= max_trials:
            break
    return combos


def _random_combinations(
    space: List[Dict[str, Any]], max_trials: int,
) -> List[Dict[str, Any]]:
    import random

    paths = [p["path"] for p in space]
    value_lists = [p["values"] for p in space]
    seen: set = set()
    combos: List[Dict[str, Any]] = []
    max_possible = 1
    for vl in value_lists:
        max_possible *= max(len(vl), 1)
    target = min(max_trials or max_possible, max_possible)
    attempts = 0
    while len(combos) < target and attempts < target * 10:
        attempts += 1
        combo = tuple(random.choice(vl) for vl in value_lists)
        if combo in seen:
            continue
        seen.add(combo)
        combos.append(dict(zip(paths, combo)))
    return combos


def _build_trial_config(
    base_config: Dict[str, Any], overrides: Dict[str, Any],
) -> Dict[str, Any]:
    """Deep-copy ``base_config`` and apply each dotted-path override.

    Numeric overrides coming back from JSON arrive as Python primitives so we
    set them as-is; ``_set_dotted`` creates intermediate dicts when a path
    crosses a missing branch.
    """
    import copy
    cfg = copy.deepcopy(base_config)
    cfg.setdefault("backtest", {})
    cfg["backtest"]["enabled"] = True
    for path, value in overrides.items():
        _set_dotted(cfg, path, value)
    return cfg


def _set_dotted(d: Dict[str, Any], path: str, value: Any) -> None:
    parts = [p for p in path.split(".") if p]
    if not parts:
        return
    cur = d
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def _extract_objective(
    objective: str, summary: Dict[str, Any], metrics: Dict[str, Any],
) -> Optional[float]:
    if objective == "total_pnl":
        return float(summary.get("total_pnl", 0) or 0)
    if objective == "returns_pct":
        return float(summary.get("returns_pct", 0) or 0)
    if objective == "win_rate":
        return float(metrics.get("win_rate", 0) or 0)
    if objective == "profit_factor":
        return float(metrics.get("profit_factor", 0) or 0)
    if objective == "expectancy":
        return float(metrics.get("expectancy", 0) or 0)
    if objective == "net_profit":
        # Fall back to total_pnl minus total_charges when 'net_profit' is not
        # surfaced directly by the summary.
        pnl = float(summary.get("total_pnl", 0) or 0)
        charges = float(metrics.get("total_charges", 0) or 0)
        return pnl - charges
    return float(summary.get("total_pnl", 0) or 0)


def _load_symbol_dataframe(
    *,
    loader,
    symbol: str,
    start_date: str,
    end_date: str,
    resolution: str,
    data_dir: str,
):
    """Resolve a symbol's data the same way the backtest task does."""
    from pathlib import Path
    candidates = [symbol, symbol.replace(":", "_").replace("/", "_")]
    for name in candidates:
        csv_path = Path(data_dir) / f"{name}.csv"
        if csv_path.exists():
            try:
                return loader.load_from_csv(str(csv_path))
            except Exception as exc:  # noqa: BLE001
                logger.warning("CSV load failed for %s: %s", symbol, exc)
                break
    try:
        return loader.load_symbol_data(symbol, start_date, end_date, resolution)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Live load failed for %s: %s", symbol, exc)
        return None


# ── helpers ──────────────────────────────────────────────────

def _resolve_live_feed_window(config: Dict[str, Any]) -> Tuple[str, str, str]:
    date_range = config.get("date_range") or {}
    backtest = config.get("backtest") or {}

    start_date = (
        date_range.get("start_date")
        or backtest.get("start_date")
        or ""
    )
    end_date = (
        date_range.get("end_date")
        or backtest.get("end_date")
        or ""
    )
    resolution = (
        config.get("resolution")
        or date_range.get("resolution")
        or backtest.get("resolution")
        or "1"
    )

    start_date = str(start_date).strip()
    end_date = str(end_date).strip()
    resolution = str(resolution).strip() or "1"
    if not start_date or not end_date:
        raise ValueError("Live testing requires start_date and end_date in trading config")
    return start_date, end_date, resolution


def _next_testing_slice_from_api(
    *,
    state: Dict[str, Dict[str, Any]],
    symbol: str,
    start_date: str,
    end_date: str,
    api_base_url: str,
):
    import pandas as pd

    sym_state = state.get(symbol)
    if not sym_state:
        return None
    if sym_state.get("done") and not sym_state.get("bars"):
        return None

    if not sym_state.get("done"):
        payload = _fetch_testing_next_bar(
            symbol=symbol,
            cursor=int(sym_state.get("cursor", 0)),
            start_date=start_date,
            end_date=end_date,
            api_base_url=api_base_url,
        )
        bar = payload.get("bar")
        if bar:
            sym_state.setdefault("bars", []).append({
                "time": int(bar.get("time", 0)),
                "open": float(bar.get("open", 0) or 0),
                "high": float(bar.get("high", 0) or 0),
                "low": float(bar.get("low", 0) or 0),
                "close": float(bar.get("close", 0) or 0),
                "volume": float(bar.get("volume", 0) or 0),
            })
        sym_state["cursor"] = int(payload.get("next_cursor", sym_state.get("cursor", 0)))
        sym_state["done"] = not bool(payload.get("has_more", False))

    bars = sym_state.get("bars") or []
    if not bars:
        return None
    return pd.DataFrame(bars)


def _fetch_testing_next_bar(
    *,
    symbol: str,
    cursor: int,
    start_date: str,
    end_date: str,
    api_base_url: str,
) -> Dict[str, Any]:
    import requests

    base = api_base_url.rstrip("/")
    url = f"{base}/api/fyers/live-feed/next/"
    params = {
        "symbol": symbol,
        "cursor": int(cursor),
        "start_date": start_date,
        "end_date": end_date,
    }
    try:
        resp = requests.get(url, params=params, timeout=30)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"Testing feed request failed for {symbol}: {exc}") from exc
    if resp.status_code >= 400:
        raise RuntimeError(f"Testing feed HTTP {resp.status_code} for {symbol}: {resp.text[:200]}")
    try:
        return resp.json() or {}
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"Testing feed returned non-JSON for {symbol}: {exc}") from exc


def _testing_feed_complete(
    symbols: List[str],
    state: Dict[str, Dict[str, Any]],
) -> bool:
    has_any = False
    for symbol in symbols:
        sym_state = state.get(symbol) or {}
        if sym_state:
            has_any = True
        if not bool(sym_state.get("done", False)):
            return False
    return has_any


def _resolve_quantity_like_backtest(config: Dict[str, Any], symbol: str) -> int:
    """Use same quantity source as engine.bridge._get_quantity."""
    lot_sizes = config.get("lot_sizes", (config.get("trading") or {}).get("lot_sizes", {}))
    default_lot = (config.get("trading") or {}).get("default_lot_size", 20)
    try:
        return int(lot_sizes.get(symbol, default_lot))
    except (TypeError, ValueError):
        return int(default_lot)

def _read_control(model_cls, pk: int) -> Optional[str]:
    """Cheap `control` column read used every iteration."""
    try:
        return model_cls.objects.filter(pk=pk).values_list("control", flat=True).first()
    except Exception as exc:  # noqa: BLE001
        logger.warning("control read failed: %s", exc)
        return "run"


def _serialize_open_positions(open_df) -> List[Dict[str, Any]]:
    """Turn the engine's open-positions DataFrame into ws-safe dicts.

    Enriches each row with ``entry_time`` (ISO) and ``unrealized_pnl``
    so the frontend can show MTM P&L without extra round-trips.
    """
    import pandas as pd  # noqa: PLC0415

    if open_df is None or open_df.empty:
        return []

    out: List[Dict[str, Any]] = []
    for _, row in open_df.iterrows():
        entry_price = float(row.get("entry_price", 0) or 0)
        ltp = float(row.get("ltp", entry_price) or entry_price)
        qty = int(row.get("quantity", 0) or 0)
        ptype = str(row.get("type", "")).upper()
        if ptype == "LONG":
            unreal = (ltp - entry_price) * qty
        elif ptype == "SHORT":
            unreal = (entry_price - ltp) * qty
        else:
            unreal = 0.0
        pct = ((ltp - entry_price) / entry_price * 100) if entry_price else 0.0
        if ptype == "SHORT":
            pct = -pct

        entry_time_raw = row.get("entry_time")
        entry_iso = None
        if entry_time_raw is not None and (not hasattr(pd, "isna") or not pd.isna(entry_time_raw)):
            aware = _to_aware(entry_time_raw)
            if aware is not None:
                entry_iso = aware.isoformat()

        sl_resets_raw = row.get("sl_recovery_resets", 0)
        try:
            sl_resets_open = int(sl_resets_raw or 0)
        except (TypeError, ValueError):
            sl_resets_open = 0

        sl_events_raw_open = row.get("sl_recovery_events", []) or []
        if not isinstance(sl_events_raw_open, list):
            sl_events_raw_open = []
        sl_events_open: List[Dict[str, Any]] = []
        for ev in sl_events_raw_open:
            if not isinstance(ev, dict):
                continue
            ev_time = ev.get("time")
            if ev_time is not None and not isinstance(ev_time, str):
                aware = _to_aware(ev_time)
                ev_time = aware.isoformat() if aware else None
            sl_events_open.append({
                "time": ev_time,
                "price": float(ev.get("price", 0) or 0),
                "stop_price": float(ev.get("stop_price", 0) or 0),
                "reset_no": int(ev.get("reset_no", 0) or 0),
                "max_resets": int(ev.get("max_resets", 0) or 0),
                "observe_seconds": float(ev.get("observe_seconds", 0) or 0),
                "position_type": str(ev.get("position_type", "")),
            })

        out.append({
            "order_id": int(row.get("order_id", 0) or 0),
            "symbol": str(row.get("symbol", "")),
            "type": ptype,
            "entry_price": entry_price,
            "ltp": ltp,
            "quantity": qty,
            "entry_time": entry_iso,
            "unrealized_pnl": round(unreal, 2),
            "unrealized_pct": round(pct, 2),
            "sl_recovery_resets": sl_resets_open,
            "sl_recovery_events": sl_events_open,
        })
    return out


def _to_aware(ts):
    """Convert pandas Timestamp / naive datetime / string / unix ts / arrow
    object into a tz-aware ``datetime``. Returns None if it can't be parsed.
    """
    import pandas as pd
    from numbers import Real
    from datetime import datetime

    if ts is None:
        return None
    try:
        if hasattr(pd, "isna") and not isinstance(ts, (str, bytes)) and pd.isna(ts):
            return None
    except (TypeError, ValueError):
        pass

    # arrow.Arrow has a .datetime attribute
    if hasattr(ts, "datetime") and not isinstance(ts, datetime):
        try:
            cand = ts.datetime
            if isinstance(cand, datetime):
                ts = cand
        except Exception:  # noqa: BLE001
            pass

    # pandas Timestamp / numpy datetime64
    if hasattr(ts, "to_pydatetime"):
        try:
            ts = ts.to_pydatetime()
        except Exception:  # noqa: BLE001
            pass

    # Unix epoch (seconds or milliseconds)
    if isinstance(ts, Real) and not isinstance(ts, bool):
        try:
            ts_val = float(ts)
            secs = ts_val / 1000.0 if ts_val > 10_000_000_000 else ts_val
            ts = datetime.fromtimestamp(secs)
        except Exception:  # noqa: BLE001
            return None

    # String like "MM-DD-YYYY HH:mm:ss" or ISO-ish
    if isinstance(ts, str):
        try:
            parsed = pd.to_datetime(ts, errors="coerce")
            if parsed is pd.NaT or parsed is None:
                return None
            ts = parsed.to_pydatetime()
        except Exception:  # noqa: BLE001
            return None

    if not isinstance(ts, datetime):
        return None
    if timezone.is_aware(ts):
        return ts
    try:
        return timezone.make_aware(ts, timezone.get_current_timezone())
    except Exception:  # noqa: BLE001
        return ts.replace(tzinfo=timezone.get_current_timezone())


def _df_to_bars(df) -> List[Dict[str, Any]]:
    """Convert a DataFrame into chart-ready OHLCV dicts sorted ascending.

    Picks the first available time column (datetime / date / timestamp / time)
    or falls back to a DatetimeIndex. Rows whose time cannot be parsed are
    skipped. Duplicate timestamps keep the later value.
    """
    import pandas as pd

    if df is None or getattr(df, "empty", True):
        return []

    time_col = None
    for col in ("datetime", "date", "timestamp", "time"):
        if col in df.columns:
            time_col = col
            break
    use_index = time_col is None and isinstance(df.index, pd.DatetimeIndex)

    by_t: Dict[int, Dict[str, Any]] = {}
    for idx, row in df.iterrows():
        raw_t = row[time_col] if time_col is not None else (idx if use_index else None)
        aware = _to_aware(raw_t)
        if aware is None:
            continue
        try:
            t = int(aware.timestamp())
        except (ValueError, OSError):
            continue
        close_v = row.get("close", None)
        if close_v is None or (hasattr(pd, "isna") and pd.isna(close_v)):
            continue
        try:
            close_f = float(close_v)
        except (TypeError, ValueError):
            continue
        by_t[t] = {
            "time": t,
            "open": float(row.get("open", close_f) or close_f),
            "high": float(row.get("high", close_f) or close_f),
            "low": float(row.get("low", close_f) or close_f),
            "close": close_f,
            "volume": float(row.get("volume", 0) or 0),
        }
    return sorted(by_t.values(), key=lambda b: b["time"])


def _persist_new_trades(run, engine, saved_order_ids: Set[int]) -> List[Dict[str, Any]]:
    from trading.models import BacktestTrade
    return _persist_trades_generic(
        parent=run, engine=engine, saved_order_ids=saved_order_ids,
        trade_model=BacktestTrade, parent_field="run",
    )


def _persist_new_live_trades(
    session, engine, saved_order_ids: Set[int]
) -> List[Dict[str, Any]]:
    from trading.models import LiveTrade
    return _persist_trades_generic(
        parent=session, engine=engine, saved_order_ids=saved_order_ids,
        trade_model=LiveTrade, parent_field="session",
    )


def _collect_new_trial_trades(engine, seen_ids: Set[int]) -> List[Dict[str, Any]]:
    """Return chart-ready dicts for any closed trade not seen before.

    Optimization trials run thousands of fills across many parameter sweeps,
    so we deliberately do **not** persist them - the UI just streams them
    over the WebSocket the same way the live backtest panel does.
    """
    closed = engine.get_closed_orders()
    if closed is None or closed.empty:
        return []

    out: List[Dict[str, Any]] = []
    for _, row in closed.iterrows():
        order_id = int(row["order_id"])
        if order_id in seen_ids:
            continue
        seen_ids.add(order_id)

        trade_type = str(row["type"])
        entry_price = float(row["entry_price"])
        exit_price = float(row["exit_price"])
        pnl = float(row["pnl"])
        quantity = int(row["quantity"])

        if trade_type == "LONG":
            return_pct = ((exit_price - entry_price) / entry_price) * 100 if entry_price else 0
        else:
            return_pct = ((entry_price - exit_price) / entry_price) * 100 if entry_price else 0

        entry_dt = _to_aware(row.get("entry_time"))
        exit_dt = _to_aware(row.get("exit_time"))
        if entry_dt and exit_dt:
            secs = int((exit_dt - entry_dt).total_seconds())
            h, rem = divmod(abs(secs), 3600)
            m, s = divmod(rem, 60)
            duration = f"{h:02d}:{m:02d}:{s:02d}"
        else:
            duration = "N/A"

        out.append({
            "order_id": order_id,
            "symbol": str(row["symbol"]),
            "trade_type": trade_type,
            "entry_price": entry_price,
            "exit_price": exit_price,
            "quantity": quantity,
            "pnl": pnl,
            "return_pct": round(return_pct, 2),
            "total_charges": float(row.get("total_charges", 0.0)),
            "net_profit": float(row.get("net_profit", pnl)),
            "is_paper": bool(row.get("paper_trade", False)),
            "duration": duration,
            "entry_reason": str(row.get("entry_reason", "N/A")),
            "exit_reason": str(row.get("exit_reason", "N/A")),
            "entry_time": entry_dt.isoformat() if entry_dt else None,
            "exit_time": exit_dt.isoformat() if exit_dt else None,
        })
    return out


def _persist_trades_generic(
    *,
    parent,
    engine,
    saved_order_ids: Set[int],
    trade_model,
    parent_field: str,
) -> List[Dict[str, Any]]:
    """Save newly closed trades to ``trade_model`` and return ws-ready dicts.

    Idempotent: tracks ``saved_order_ids`` so we don't insert the same trade
    twice across iterations.
    """
    closed = engine.get_closed_orders()
    if closed is None or closed.empty:
        return []

    new_rows: List[Dict[str, Any]] = []
    for _, row in closed.iterrows():
        order_id = int(row["order_id"])
        if order_id in saved_order_ids:
            continue

        trade_type = str(row["type"])
        entry_price = float(row["entry_price"])
        exit_price = float(row["exit_price"])
        pnl = float(row["pnl"])
        quantity = int(row["quantity"])

        if trade_type == "LONG":
            return_pct = ((exit_price - entry_price) / entry_price) * 100 if entry_price else 0
        else:
            return_pct = ((entry_price - exit_price) / entry_price) * 100 if entry_price else 0

        entry_time = row.get("entry_time")
        exit_time = row.get("exit_time")
        entry_dt = _to_aware(entry_time)
        exit_dt = _to_aware(exit_time)
        if entry_dt and exit_dt:
            secs = int((exit_dt - entry_dt).total_seconds())
            h, rem = divmod(abs(secs), 3600)
            m, s = divmod(rem, 60)
            duration = f"{h:02d}:{m:02d}:{s:02d}"
        else:
            duration = "N/A"

        sl_resets_raw = row.get("sl_recovery_resets", 0)
        try:
            sl_resets = int(sl_resets_raw or 0)
        except (TypeError, ValueError):
            sl_resets = 0

        sl_events_raw = row.get("sl_recovery_events", []) or []
        if not isinstance(sl_events_raw, list):
            sl_events_raw = []
        sl_events: List[Dict[str, Any]] = []
        for ev in sl_events_raw:
            if not isinstance(ev, dict):
                continue
            ev_time = ev.get("time")
            if ev_time is not None and not isinstance(ev_time, str):
                aware = _to_aware(ev_time)
                ev_time = aware.isoformat() if aware else None
            sl_events.append({
                "time": ev_time,
                "price": float(ev.get("price", 0) or 0),
                "stop_price": float(ev.get("stop_price", 0) or 0),
                "reset_no": int(ev.get("reset_no", 0) or 0),
                "max_resets": int(ev.get("max_resets", 0) or 0),
                "observe_seconds": float(ev.get("observe_seconds", 0) or 0),
                "position_type": str(ev.get("position_type", "")),
            })

        trade_payload = {
            "order_id": order_id,
            "symbol": str(row["symbol"]),
            "trade_type": trade_type,
            "entry_price": entry_price,
            "exit_price": exit_price,
            "quantity": quantity,
            "pnl": pnl,
            "return_pct": round(return_pct, 2),
            "total_charges": float(row.get("total_charges", 0.0)),
            "net_profit": float(row.get("net_profit", pnl)),
            "is_paper": bool(row.get("paper_trade", False)),
            "duration": duration,
            "entry_reason": str(row.get("entry_reason", "N/A")),
            "exit_reason": str(row.get("exit_reason", "N/A")),
            "entry_time": entry_dt,
            "exit_time": exit_dt,
            "sl_recovery_resets": sl_resets,
            "sl_recovery_events": sl_events,
        }

        trade_model.objects.create(**{parent_field: parent}, **trade_payload)
        saved_order_ids.add(order_id)

        ws_row = dict(trade_payload)
        ws_row["entry_time"] = entry_dt.isoformat() if entry_dt else None
        ws_row["exit_time"] = exit_dt.isoformat() if exit_dt else None
        new_rows.append(ws_row)

    return new_rows
