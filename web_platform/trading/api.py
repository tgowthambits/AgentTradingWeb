import os
import re
import yaml
from pathlib import Path
from typing import Any, Dict, List, Optional
from datetime import datetime

from ninja import NinjaAPI, Schema, File, UploadedFile
from django.conf import settings
from django.http import JsonResponse

from .models import (
    TradingConfig,
    BacktestRun,
    BacktestTrade,
    LiveSession,
    LiveTrade,
    OptimizationRun,
    OptimizationTrial,  # noqa: F401 -- exposed for schema validation/back-refs
)

api = NinjaAPI(title="Trading Platform API", version="1.0.0", urls_namespace="trading-api")

DATA_DIR = settings.BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)


# ─── Schemas ───────────────────────────────────────────────

class ConfigIn(Schema):
    name: str
    config_json: dict


class ConfigOut(Schema):
    id: int
    name: str
    config_json: dict
    is_active: bool
    created_at: datetime
    updated_at: datetime


class BacktestRunIn(Schema):
    symbols: List[str]
    start_date: str
    end_date: str
    resolution: str = "1"
    config_id: Optional[int] = None
    config_override: Optional[dict] = None


class BacktestRunOut(Schema):
    id: int
    status: str
    symbols: list
    start_date: str
    end_date: str
    resolution: str
    summary_json: Optional[dict] = None
    metrics_json: Optional[dict] = None
    total_bars: int
    processed_bars: int
    error_message: str
    created_at: datetime
    completed_at: Optional[datetime] = None


class TradeOut(Schema):
    id: int
    order_id: int
    symbol: str
    trade_type: str
    entry_price: float
    exit_price: float
    quantity: int
    pnl: float
    return_pct: float
    total_charges: float
    net_profit: float
    is_paper: bool
    duration: str
    entry_reason: str
    exit_reason: str
    entry_time: Optional[datetime] = None
    exit_time: Optional[datetime] = None
    sl_recovery_resets: int = 0
    sl_recovery_events: List[Dict[str, Any]] = []


class BacktestDetailOut(Schema):
    run: BacktestRunOut
    trades: List[TradeOut]


class LiveSessionIn(Schema):
    symbols: List[str]
    config_id: Optional[int] = None
    testing_mode: bool = False
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    resolution: Optional[str] = None


class LiveSessionOut(Schema):
    id: int
    status: str
    symbols: list
    summary_json: Optional[dict] = None
    metrics_json: Optional[dict] = None
    error_message: str = ""
    iterations: int = 0
    total_pnl: float
    total_trades: int
    created_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    stopped_at: Optional[datetime] = None


class LiveSessionDetailOut(Schema):
    session: LiveSessionOut
    trades: List[TradeOut]


class IndicatorOut(Schema):
    name: str
    enabled: bool
    weight: float
    module: str
    params: dict


class MessageOut(Schema):
    message: str


class TradingSymbolsApplyIn(Schema):
    put_symbol: str = ""
    call_symbol: str = ""
    put_symbols: List[str] = []
    call_symbols: List[str] = []
    lot_put: int = 20
    lot_call: int = 20


class FyersFeedNextOut(Schema):
    ok: bool
    symbol: str
    start_date: str
    end_date: str
    resolution: str
    cursor: int
    next_cursor: int
    total_bars: int
    has_more: bool
    bar: Optional[Dict[str, Any]] = None


_FYERS_SYM_RE = re.compile(r"^[A-Z0-9][A-Z0-9:_\-]{4,120}$")


def _validate_option_leg(symbol: str, leg: str) -> Optional[str]:
    s = (symbol or "").strip()
    if not _FYERS_SYM_RE.match(s):
        return f"Invalid {leg} symbol format"
    if leg == "put" and not s.endswith("PE"):
        return "Put symbol must end with PE"
    if leg == "call" and not s.endswith("CE"):
        return "Call symbol must end with CE"
    return None


def _trading_yaml_write_targets() -> List[Path]:
    """Paths to update with selected symbols (platform YAML + repo trading_system if present)."""
    paths: List[Path] = [settings.TRADING_CONFIG_PATH]
    repo = settings.BASE_DIR.parent
    alt = repo / "trading_system" / "config" / "trading_config.yaml"
    if alt.is_file() and alt.resolve() != settings.TRADING_CONFIG_PATH.resolve():
        paths.append(alt)
    return paths


def _write_symbols_to_trading_yaml(
    path: Path,
    puts: List[str],
    calls: List[str],
    lot_put: int,
    lot_call: int,
) -> None:
    if not path.exists():
        return
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    puts = [p.strip() for p in puts if (p or "").strip()]
    calls = [c.strip() for c in calls if (c or "").strip()]
    data["symbols"] = puts + calls
    lot_sizes = data.get("lot_sizes")
    if not isinstance(lot_sizes, dict):
        lot_sizes = {}
    for put in puts:
        lot_sizes[put] = int(lot_put)
    for call in calls:
        lot_sizes[call] = int(lot_call)
    data["lot_sizes"] = lot_sizes
    with open(path, "w", encoding="utf-8") as f:
        yaml.dump(
            data,
            f,
            default_flow_style=False,
            sort_keys=False,
            allow_unicode=True,
            width=120,
        )


# ─── Config Endpoints ──────────────────────────────────────

@api.get("/configs/", response=List[ConfigOut])
def list_configs(request):
    return list(TradingConfig.objects.all().values(
        "id", "name", "config_json", "is_active", "created_at", "updated_at"
    ))


@api.post("/configs/", response=ConfigOut)
def create_config(request, payload: ConfigIn):
    obj = TradingConfig.objects.create(name=payload.name, config_json=payload.config_json)
    return obj


@api.get("/configs/{config_id}/", response=ConfigOut)
def get_config(request, config_id: int):
    return TradingConfig.objects.get(pk=config_id)


@api.put("/configs/{config_id}/", response=ConfigOut)
def update_config(request, config_id: int, payload: ConfigIn):
    obj = TradingConfig.objects.get(pk=config_id)
    obj.name = payload.name
    obj.config_json = payload.config_json
    obj.save()
    return obj


@api.delete("/configs/{config_id}/", response=MessageOut)
def delete_config(request, config_id: int):
    TradingConfig.objects.filter(pk=config_id).delete()
    return {"message": "Deleted"}


@api.get("/configs/default/", response=dict)
def get_default_config(request):
    """Load the current YAML config files and return as JSON."""
    config = {}
    trading_path = settings.TRADING_CONFIG_PATH
    indicators_path = settings.INDICATORS_CONFIG_PATH

    if trading_path.exists():
        with open(trading_path, "r") as f:
            config["trading"] = yaml.safe_load(f)

    if indicators_path.exists():
        with open(indicators_path, "r") as f:
            config["indicators"] = yaml.safe_load(f)

    return config


# ─── Data Upload Endpoints ─────────────────────────────────

class DataFileOut(Schema):
    symbol: str
    filename: str
    rows: int
    columns: List[str]


@api.post("/data/upload/", response=DataFileOut)
def upload_csv(request, symbol: str, file: UploadedFile = File(...)):
    """Upload a CSV file for a trading symbol."""
    import pandas as pd
    import io

    content = file.read().decode("utf-8")
    df = pd.read_csv(io.StringIO(content))

    if df.empty:
        return api.create_response(request, {"message": "CSV file is empty"}, status=400)

    clean_name = symbol.replace(":", "_").replace("/", "_")
    dest = DATA_DIR / f"{clean_name}.csv"
    dest.write_text(content, encoding="utf-8")

    return {
        "symbol": symbol,
        "filename": f"{clean_name}.csv",
        "rows": len(df),
        "columns": list(df.columns),
    }


@api.post("/data/upload-multi/")
def upload_multiple_csvs(request):
    """Upload multiple CSV files. Each file name (without .csv) becomes the symbol."""
    import pandas as pd
    import io

    files = request.FILES.getlist("files")
    if not files:
        return api.create_response(request, {"message": "No files provided"}, status=400)

    results = []
    for f in files:
        content = f.read().decode("utf-8")
        df = pd.read_csv(io.StringIO(content))
        fname = f.name
        if fname.lower().endswith(".csv"):
            fname = fname[:-4]
        clean_name = fname.replace(":", "_").replace("/", "_")
        dest = DATA_DIR / f"{clean_name}.csv"
        dest.write_text(content, encoding="utf-8")
        results.append({
            "symbol": fname,
            "filename": f"{clean_name}.csv",
            "rows": len(df),
            "columns": list(df.columns),
        })

    return results


@api.get("/data/files/")
def list_data_files(request):
    """List all uploaded CSV data files."""
    files = []
    for p in sorted(DATA_DIR.glob("*.csv")):
        files.append({
            "filename": p.name,
            "symbol": p.stem,
            "size_kb": round(p.stat().st_size / 1024, 1),
        })
    return files


@api.delete("/data/files/{filename}/", response=MessageOut)
def delete_data_file(request, filename: str):
    """Delete an uploaded data file."""
    target = DATA_DIR / filename
    if target.exists() and target.suffix == ".csv":
        target.unlink()
        return {"message": f"Deleted {filename}"}
    return api.create_response(request, {"message": "File not found"}, status=404)


# ─── Fyers options chain + trading YAML symbols ─────────────

def _fyers_client():
    try:
        from engine.data.fyers_provider import FyersData, is_available, normalize_options_chain

        if not is_available():
            return None, None
        return FyersData(), normalize_options_chain
    except Exception:  # noqa: BLE001
        return None, None


def _feed_defaults_from_trading_config() -> dict:
    """Load feed defaults from trading YAML."""
    cfg: dict = {}
    path = settings.TRADING_CONFIG_PATH
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}

    date_range = cfg.get("date_range") or {}
    backtest = cfg.get("backtest") or {}

    return {
        "start_date": date_range.get("start_date") or backtest.get("start_date"),
        "end_date": date_range.get("end_date") or backtest.get("end_date"),
        "resolution": cfg.get("resolution")
        or date_range.get("resolution")
        or backtest.get("resolution")
        or "1",
    }


@api.get("/fyers/options-chain/")
def fyers_options_chain(
    request,
    symbol: str,
    timestamp: Optional[str] = None,
    strikecount: Optional[int] = None,
):
    """
    Proxy Fyers ``/indus/data/v1/options-chain`` using engine ``FyersData`` auth.
    Returns normalized ``strikes`` rows for the option-chain UI.
    """
    client, normalize_fn = _fyers_client()
    if client is None or normalize_fn is None:
        return api.create_response(
            request,
            {"ok": False, "error": "Fyers is not configured (engine/config/fyers_config.yaml)."},
            status=503,
        )
    ts = (timestamp or "").strip() or None
    try:
        raw = client.fetch_options_chain_raw(symbol, timestamp=ts, strikecount=strikecount)
    except Exception as exc:  # noqa: BLE001
        return api.create_response(
            request,
            {"ok": False, "error": str(exc)},
            status=502,
        )
    normalized = normalize_fn(raw)
    normalized["raw_code"] = raw.get("code")
    return normalized


@api.get("/fyers/live-feed/next/", response=FyersFeedNextOut)
def fyers_live_feed_next(
    request,
    symbol: str,
    cursor: int = 0,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
):
    """
    Simulated live feed endpoint.
    Each call returns one bar at ``cursor`` and the next cursor value.
    """
    if cursor < 0:
        return api.create_response(request, {"message": "cursor must be >= 0"}, status=400)

    client, _normalize_fn = _fyers_client()
    if client is None:
        return api.create_response(
            request,
            {"message": "Fyers is not configured (engine/config/fyers_config.yaml)."},
            status=503,
        )

    defaults = _feed_defaults_from_trading_config()
    from_dt = (start_date or defaults["start_date"] or "").strip()
    to_dt = (end_date or defaults["end_date"] or "").strip()
    resolution = str(defaults["resolution"]).strip() or "1"

    if not from_dt or not to_dt:
        return api.create_response(
            request,
            {"message": "start_date/end_date missing. Provide query params or set date_range in trading_config.yaml."},
            status=400,
        )

    try:
        df = client.fetch(symbol=symbol, start_date=from_dt, end_date=to_dt, resolution=resolution)
    except Exception as exc:  # noqa: BLE001
        return api.create_response(request, {"message": str(exc)}, status=502)

    if df is None or df.empty:
        return {
            "ok": True,
            "symbol": symbol,
            "start_date": from_dt,
            "end_date": to_dt,
            "resolution": resolution,
            "cursor": cursor,
            "next_cursor": cursor,
            "total_bars": 0,
            "has_more": False,
            "bar": None,
        }

    ordered = df.sort_values("Time").reset_index(drop=True)
    total = int(len(ordered))

    if cursor >= total:
        return {
            "ok": True,
            "symbol": symbol,
            "start_date": from_dt,
            "end_date": to_dt,
            "resolution": resolution,
            "cursor": cursor,
            "next_cursor": cursor,
            "total_bars": total,
            "has_more": False,
            "bar": None,
        }

    row = ordered.iloc[cursor]
    bar = {
        "time": int(row["Time"]),
        "open": float(row["Open"]),
        "high": float(row["High"]),
        "low": float(row["Low"]),
        "close": float(row["Close"]),
        "volume": float(row.get("TradeVol", 0) or 0),
    }
    next_cursor = cursor + 1

    return {
        "ok": True,
        "symbol": symbol,
        "start_date": from_dt,
        "end_date": to_dt,
        "resolution": resolution,
        "cursor": cursor,
        "next_cursor": next_cursor,
        "total_bars": total,
        "has_more": next_cursor < total,
        "bar": bar,
    }


@api.post("/trading-config/symbols/", response=dict)
def persist_trading_symbols(request, payload: TradingSymbolsApplyIn):
    """Write selected put/call symbols into trading YAML (platform + ``trading_system`` when present)."""
    puts = [s.strip() for s in (payload.put_symbols or []) if (s or "").strip()]
    calls = [s.strip() for s in (payload.call_symbols or []) if (s or "").strip()]
    if payload.put_symbol.strip():
        puts.append(payload.put_symbol.strip())
    if payload.call_symbol.strip():
        calls.append(payload.call_symbol.strip())

    seen_puts: set[str] = set()
    unique_puts: List[str] = []
    for p in puts:
        if p not in seen_puts:
            seen_puts.add(p)
            unique_puts.append(p)
    seen_calls: set[str] = set()
    unique_calls: List[str] = []
    for c in calls:
        if c not in seen_calls:
            seen_calls.add(c)
            unique_calls.append(c)

    if not unique_puts and not unique_calls:
        return api.create_response(
            request,
            {"ok": False, "error": "Select at least one put or call symbol"},
            status=400,
        )

    for p in unique_puts:
        err = _validate_option_leg(p, "put")
        if err:
            return api.create_response(request, {"ok": False, "error": err}, status=400)
    for c in unique_calls:
        err = _validate_option_leg(c, "call")
        if err:
            return api.create_response(request, {"ok": False, "error": err}, status=400)

    targets = [p for p in _trading_yaml_write_targets() if p.exists()]
    if not targets:
        return api.create_response(
            request,
            {"ok": False, "error": f"Trading config not found: {settings.TRADING_CONFIG_PATH}"},
            status=404,
        )

    lot_put = int(payload.lot_put)
    lot_call = int(payload.lot_call)
    written: List[str] = []
    for path in targets:
        _write_symbols_to_trading_yaml(path, unique_puts, unique_calls, lot_put, lot_call)
        written.append(str(path))

    return {
        "ok": True,
        "symbols": unique_puts + unique_calls,
        "paths": written,
    }


# ─── Backtest Endpoints ────────────────────────────────────

@api.post("/backtest/run/", response=BacktestRunOut)
def start_backtest(request, payload: BacktestRunIn):
    config_snapshot = {}

    if payload.config_id:
        try:
            tc = TradingConfig.objects.get(pk=payload.config_id)
            config_snapshot = tc.config_json
        except TradingConfig.DoesNotExist:
            pass

    if payload.config_override:
        config_snapshot.update(payload.config_override)

    if not config_snapshot:
        trading_path = settings.TRADING_CONFIG_PATH
        if trading_path.exists():
            with open(trading_path, "r") as f:
                config_snapshot = yaml.safe_load(f)

    run = BacktestRun.objects.create(
        config_id=payload.config_id,
        config_snapshot=config_snapshot,
        symbols=payload.symbols,
        start_date=payload.start_date,
        end_date=payload.end_date,
        resolution=payload.resolution,
        status="pending",
        control="run",
    )

    from .tasks import run_backtest_task
    task = run_backtest_task.delay(run.id)
    if task and task.id:
        run.celery_task_id = task.id
        run.save(update_fields=["celery_task_id"])

    run.refresh_from_db()
    return run


@api.get("/backtest/runs/", response=List[BacktestRunOut])
def list_backtest_runs(request):
    return list(BacktestRun.objects.all())


@api.get("/backtest/runs/{run_id}/", response=BacktestDetailOut)
def get_backtest_detail(request, run_id: int):
    run = BacktestRun.objects.get(pk=run_id)
    trades = list(run.trades.all())
    return {"run": run, "trades": trades}


@api.get("/backtest/runs/{run_id}/status/")
def get_backtest_status(request, run_id: int):
    """Poll endpoint for backtest progress (fallback when WS unavailable)."""
    run = BacktestRun.objects.get(pk=run_id)
    result = {
        "id": run.id,
        "status": run.status,
        "processed_bars": run.processed_bars,
        "total_bars": run.total_bars,
        "progress_pct": run.progress_pct,
        "error_message": run.error_message,
    }
    if run.status == "completed":
        result["summary"] = run.summary_json
        result["metrics"] = run.metrics_json
        result["trade_count"] = run.trades.count()
    return result


@api.delete("/backtest/runs/{run_id}/", response=MessageOut)
def delete_backtest_run(request, run_id: int):
    BacktestRun.objects.filter(pk=run_id).delete()
    try:
        from .bar_store import delete_run as _delete_bars
        _delete_bars(run_id)
    except Exception:  # noqa: BLE001
        pass
    return {"message": "Deleted"}


@api.get("/backtest/runs/{run_id}/bars/")
def get_backtest_bars(request, run_id: int, symbol: str):
    """Return cached OHLC bars for a (run, symbol) - used to seed the chart on
    page reload. Returns ``{"bars": [{time, open, high, low, close, volume}]}``
    sorted by ascending time.
    """
    from .bar_store import read_bars
    BacktestRun.objects.only("pk").get(pk=run_id)
    return {"symbol": symbol, "bars": read_bars(run_id, symbol)}


def _set_backtest_control(run_id: int, control: str) -> BacktestRun:
    run = BacktestRun.objects.get(pk=run_id)
    run.control = control
    run.save(update_fields=["control"])
    return run


@api.post("/backtest/runs/{run_id}/pause/", response=BacktestRunOut)
def pause_backtest(request, run_id: int):
    return _set_backtest_control(run_id, "pause")


@api.post("/backtest/runs/{run_id}/resume/", response=BacktestRunOut)
def resume_backtest(request, run_id: int):
    return _set_backtest_control(run_id, "run")


@api.post("/backtest/runs/{run_id}/stop/", response=BacktestRunOut)
def stop_backtest(request, run_id: int):
    run = _set_backtest_control(run_id, "stop")
    if run.celery_task_id:
        # Soft stop via the control flag; ask Celery to revoke as a backstop if
        # the task is stuck in a blocking call.
        try:
            from web_platform.celery import app as celery_app
            celery_app.control.revoke(run.celery_task_id, terminate=False)
        except Exception:  # noqa: BLE001
            pass
    return run


# ─── Live Trading Endpoints ────────────────────────────────

@api.post("/live/start/", response=LiveSessionOut)
def start_live_session(request, payload: LiveSessionIn):
    config_snapshot = {}
    if payload.config_id:
        try:
            tc = TradingConfig.objects.get(pk=payload.config_id)
            config_snapshot = tc.config_json or {}
        except TradingConfig.DoesNotExist:
            pass

    if not config_snapshot:
        trading_path = settings.TRADING_CONFIG_PATH
        if trading_path.exists():
            with open(trading_path, "r") as f:
                config_snapshot = yaml.safe_load(f) or {}

    if not config_snapshot:
        return api.create_response(
            request,
            {"message": "No trading config available. Save a preset or provide trading_config.yaml."},
            status=400,
        )

    # Per-session toggle: when enabled, live task consumes the simulated
    # testing feed path instead of the direct live data fetch path.
    config_snapshot = dict(config_snapshot)
    live_testing = dict(config_snapshot.get("live_testing") or {})
    live_testing["enabled"] = bool(payload.testing_mode)
    config_snapshot["live_testing"] = live_testing

    # Per-session date window + resolution override from the UI. We mirror
    # the values into both ``date_range`` (used by the regular live feed)
    # and ``backtest`` (used by the testing feed path), so the live task
    # picks them up regardless of which feed mode is active.
    start_date = (payload.start_date or "").strip()
    end_date = (payload.end_date or "").strip()
    resolution = (payload.resolution or "").strip()
    if start_date or end_date or resolution:
        date_range = dict(config_snapshot.get("date_range") or {})
        backtest_cfg = dict(config_snapshot.get("backtest") or {})
        if start_date:
            date_range["start_date"] = start_date
            backtest_cfg["start_date"] = start_date
        if end_date:
            date_range["end_date"] = end_date
            backtest_cfg["end_date"] = end_date
        if resolution:
            date_range["resolution"] = resolution
            backtest_cfg["resolution"] = resolution
            config_snapshot["resolution"] = resolution
        config_snapshot["date_range"] = date_range
        config_snapshot["backtest"] = backtest_cfg

    session = LiveSession.objects.create(
        config_id=payload.config_id,
        config_snapshot=config_snapshot,
        symbols=payload.symbols,
        status="idle",
        control="run",
    )

    from .tasks import run_live_task
    task = run_live_task.delay(session.id)
    if task and task.id:
        session.celery_task_id = task.id
        session.save(update_fields=["celery_task_id"])

    session.refresh_from_db()
    return session


def _set_live_control(session_id: int, control: str) -> LiveSession:
    session = LiveSession.objects.get(pk=session_id)
    session.control = control
    session.save(update_fields=["control"])
    return session


@api.post("/live/pause/{session_id}/", response=LiveSessionOut)
def pause_live_session(request, session_id: int):
    return _set_live_control(session_id, "pause")


@api.post("/live/resume/{session_id}/", response=LiveSessionOut)
def resume_live_session(request, session_id: int):
    return _set_live_control(session_id, "run")


@api.post("/live/stop/{session_id}/", response=LiveSessionOut)
def stop_live_session(request, session_id: int):
    session = _set_live_control(session_id, "stop")
    if session.celery_task_id:
        try:
            from web_platform.celery import app as celery_app
            celery_app.control.revoke(session.celery_task_id, terminate=False)
        except Exception:  # noqa: BLE001
            pass
    return session


@api.get("/live/sessions/", response=List[LiveSessionOut])
def list_live_sessions(request):
    return list(LiveSession.objects.all())


@api.get("/live/sessions/{session_id}/", response=LiveSessionDetailOut)
def get_live_session(request, session_id: int):
    session = LiveSession.objects.get(pk=session_id)
    trades = list(session.trades.all().values(
        "id", "order_id", "symbol", "trade_type", "entry_price", "exit_price",
        "quantity", "pnl", "return_pct", "total_charges", "net_profit",
        "is_paper", "duration", "entry_reason", "exit_reason",
        "entry_time", "exit_time",
        "sl_recovery_resets", "sl_recovery_events",
    ))
    return {"session": session, "trades": trades}


@api.delete("/live/sessions/{session_id}/", response=MessageOut)
def delete_live_session(request, session_id: int):
    LiveSession.objects.filter(pk=session_id).delete()
    try:
        from .bar_store import delete_run as _delete_bars
        _delete_bars(session_id, kind="live")
    except Exception:  # noqa: BLE001
        pass
    return {"message": "Deleted"}


@api.get("/live/sessions/{session_id}/bars/")
def get_live_bars(request, session_id: int, symbol: str):
    """Return cached OHLC bars for a (session, symbol) - used to seed the chart
    on page reload."""
    from .bar_store import read_bars
    LiveSession.objects.only("pk").get(pk=session_id)
    return {"symbol": symbol, "bars": read_bars(session_id, symbol, kind="live")}


# ─── Optimization Endpoints ────────────────────────────────

class ParamRangeIn(Schema):
    path: str
    values: Optional[List[Any]] = None
    min: Optional[float] = None
    max: Optional[float] = None
    step: Optional[float] = None
    type: str = "float"


class OptimizationRunIn(Schema):
    symbols: List[str]
    start_date: str
    end_date: str
    resolution: str = "1"
    method: str = "grid"
    objective: str = "total_pnl"
    max_trials: int = 50
    min_trades: int = 0
    worker_count: int = 1
    parameter_space: List[ParamRangeIn]
    config_id: Optional[int] = None
    config_override: Optional[dict] = None
    name: Optional[str] = ""


class OptimizationRunOut(Schema):
    id: int
    name: str
    status: str
    method: str
    objective: str
    symbols: list
    start_date: str
    end_date: str
    resolution: str
    max_trials: int
    min_trades: int
    worker_count: int
    parameter_space: list
    total_trials: int
    completed_trials: int
    progress_pct: float
    best_trial_index: Optional[int] = None
    best_params_json: Optional[dict] = None
    best_metrics_json: Optional[dict] = None
    best_summary_json: Optional[dict] = None
    # Auto-enabled indicators (if any) lifted out of the run's
    # ``config_snapshot['__opt_meta__']`` so the UI can surface a notice
    # without having to ship the full snapshot.
    auto_enabled_indicators: Optional[List[str]] = None
    error_message: str = ""
    created_at: datetime
    completed_at: Optional[datetime] = None

    @staticmethod
    def resolve_auto_enabled_indicators(obj):
        try:
            meta = ((obj.config_snapshot or {}).get("__opt_meta__") or {})
            names = meta.get("auto_enabled_indicators") or []
            return list(names) if names else None
        except Exception:  # noqa: BLE001
            return None


class OptimizationTrialOut(Schema):
    id: int
    index: int
    params_json: dict
    summary_json: Optional[dict] = None
    metrics_json: Optional[dict] = None
    objective_value: Optional[float] = None
    total_trades: int
    total_pnl: float
    returns_pct: float
    win_rate: float
    profit_factor: float
    expectancy: float
    max_win: float
    max_loss: float
    status: str
    error_message: str
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None


class OptimizationDetailOut(Schema):
    run: OptimizationRunOut
    trials: List[OptimizationTrialOut]


class OptimizationApplyIn(Schema):
    name: Optional[str] = None
    write_yaml: bool = False
    activate: bool = False


def _load_yaml_config() -> Dict[str, Any]:
    trading_path = settings.TRADING_CONFIG_PATH
    if trading_path.exists():
        with open(trading_path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return {}


@api.get("/optimization/cpu-info/")
def optimization_cpu_info(request):
    """Available cores for the worker-count slider.

    ``recommended`` leaves one core free for the OS / Celery dispatcher so
    the host stays responsive during a long sweep; ``max`` allows
    oversubscription up to 2× cores for I/O-bound trials.
    """
    cpu = os.cpu_count() or 1
    return {
        "cpu_count": cpu,
        "recommended": max(1, cpu - 1),
        "max": max(1, cpu * 2),
    }


@api.get("/optimization/parameter-catalog/")
def optimization_parameter_catalog(request):
    """Curated list of common entry/exit parameters with sensible defaults.

    Indicator-scoped groups are tagged with ``group_enabled`` reflecting the
    current ``enabled`` flag in ``indicators_config.yaml`` so the UI can warn
    when a sweep targets a disabled indicator (it will be auto-enabled at run
    time, see ``_maybe_build_indicator_yaml`` in ``trading/tasks.py``).
    """
    groups = [
        {
            "group": "Signal Aggregation",
            "items": [
                {"path": "min_agreement", "label": "Min agreement", "type": "float",
                 "default_min": 0.5, "default_max": 0.9, "default_step": 0.1},
            ],
        },
        {
            "group": "Entry Cooldown",
            "items": [
                {"path": "risk_management.entry_cooldown.seconds", "label": "Cooldown (s)", "type": "int",
                 "default_min": 30, "default_max": 240, "default_step": 30},
            ],
        },
        {
            "group": "Stop Loss",
            "items": [
                {"path": "risk_management.stop_loss.max_loss_per_trade", "label": "Max loss / trade", "type": "float",
                 "default_min": 1000, "default_max": 3000, "default_step": 500},
                {"path": "risk_management.stop_loss.atr_multiplier", "label": "ATR multiplier", "type": "float",
                 "default_min": 1.0, "default_max": 2.5, "default_step": 0.25},
                {"path": "risk_management.stop_loss.min_stop_pct", "label": "Min stop %", "type": "float",
                 "default_min": 0.3, "default_max": 1.5, "default_step": 0.2},
                {"path": "risk_management.stop_loss.max_stop_pct", "label": "Max stop %", "type": "float",
                 "default_min": 1.5, "default_max": 4.0, "default_step": 0.5},
            ],
        },
        {
            "group": "Profit Targets",
            "items": [
                {"path": "risk_management.profit_targets.target_1.ratio", "label": "Target 1 R:R", "type": "float",
                 "default_min": 1.0, "default_max": 3.0, "default_step": 0.5},
                {"path": "risk_management.profit_targets.target_2.ratio", "label": "Target 2 R:R", "type": "float",
                 "default_min": 2.0, "default_max": 5.0, "default_step": 0.5},
                {"path": "risk_management.profit_targets.target_3.ratio", "label": "Target 3 R:R", "type": "float",
                 "default_min": 3.0, "default_max": 7.0, "default_step": 1.0},
                {"path": "risk_management.profit_targets.target_1.exit_pct", "label": "Target 1 exit %", "type": "float",
                 "default_min": 30, "default_max": 80, "default_step": 10},
            ],
        },
        {
            "group": "Trailing Stop",
            "items": [
                {"path": "risk_management.trailing_stop.activation_ratio", "label": "Activation R:R", "type": "float",
                 "default_min": 1.0, "default_max": 2.0, "default_step": 0.25},
                {"path": "risk_management.trailing_stop.trail_atr_multiplier", "label": "Trail ATR mult.", "type": "float",
                 "default_min": 0.5, "default_max": 2.5, "default_step": 0.5},
            ],
        },
        {
            "group": "Time Exit",
            "items": [
                {"path": "risk_management.time_exit.max_hold_minutes", "label": "Max hold (min)", "type": "int",
                 "default_min": 10, "default_max": 60, "default_step": 10},
            ],
        },
        {
            "group": "Profit Pullback Exit",
            "items": [
                {"path": "risk_management.profit_pullback_exit.activation_amount", "label": "Activation amount", "type": "float",
                 "default_min": 1000, "default_max": 5000, "default_step": 1000},
                {"path": "risk_management.profit_pullback_exit.pullback_percentage", "label": "Pullback %", "type": "float",
                 "default_min": 40, "default_max": 90, "default_step": 10},
                {"path": "risk_management.profit_pullback_exit.min_exit_profit", "label": "Min exit profit", "type": "float",
                 "default_min": 1000, "default_max": 4000, "default_step": 500},
            ],
        },
        {
            "group": "Profit Reversal Protection",
            "items": [
                {"path": "risk_management.profit_reversal_protection.min_profit", "label": "Min profit", "type": "float",
                 "default_min": 2000, "default_max": 8000, "default_step": 1000},
                {"path": "risk_management.profit_reversal_protection.reversal_threshold", "label": "Reversal %", "type": "float",
                 "default_min": 5, "default_max": 20, "default_step": 5},
                {"path": "risk_management.profit_reversal_protection.atr_multiplier", "label": "ATR multiplier", "type": "float",
                 "default_min": 0.5, "default_max": 2.0, "default_step": 0.5},
            ],
        },
        {
            "group": "Daily Limits",
            "items": [
                {"path": "risk_management.daily_limits.max_trades_per_day", "label": "Max trades / day", "type": "int",
                 "default_min": 5, "default_max": 30, "default_step": 5},
                {"path": "risk_management.daily_limits.max_loss_amount", "label": "Max loss / day", "type": "float",
                 "default_min": 2000, "default_max": 10000, "default_step": 2000},
            ],
        },
        # ── Indicators ───────────────────────────────────────────
        # Weights sweep covers the indicators that the engine consumes for
        # signal aggregation. Keep these in their own group so the user can
        # tune ensemble influence without having to dig through 8 collapsed
        # blocks below.
        {
            "group": "Indicator Weights",
            "items": [
                {"path": "indicators.statistical_mean_reversion.weight", "label": "Stat Mean Reversion weight", "type": "float",
                 "default_min": 0.5, "default_max": 2.5, "default_step": 0.5},
                {"path": "indicators.statistical_momentum.weight", "label": "Stat Momentum weight", "type": "float",
                 "default_min": 0.5, "default_max": 2.5, "default_step": 0.5},
                {"path": "indicators.arbitrage_statistical.weight", "label": "Stat Arbitrage weight", "type": "float",
                 "default_min": 0.5, "default_max": 2.5, "default_step": 0.5},
                {"path": "indicators.hft_order_flow.weight", "label": "HFT Order Flow weight", "type": "float",
                 "default_min": 0.5, "default_max": 2.5, "default_step": 0.5},
                {"path": "indicators.hft_momentum_breakout.weight", "label": "HFT Momentum Breakout weight", "type": "float",
                 "default_min": 0.5, "default_max": 2.5, "default_step": 0.5},
                {"path": "indicators.rsi.weight", "label": "RSI weight", "type": "float",
                 "default_min": 0.5, "default_max": 2.5, "default_step": 0.5},
                {"path": "indicators.ma_crossover.weight", "label": "MA Crossover weight", "type": "float",
                 "default_min": 0.5, "default_max": 2.5, "default_step": 0.5},
                {"path": "indicators.macd.weight", "label": "MACD weight", "type": "float",
                 "default_min": 0.5, "default_max": 2.5, "default_step": 0.5},
                {"path": "indicators.bollinger_bands.weight", "label": "Bollinger Bands weight", "type": "float",
                 "default_min": 0.5, "default_max": 2.5, "default_step": 0.5},
                {"path": "indicators.super_regression.weight", "label": "Super Regression weight", "type": "float",
                 "default_min": 0.5, "default_max": 2.5, "default_step": 0.5},
                {"path": "indicators.statistical_cointegration.weight", "label": "Stat Cointegration weight", "type": "float",
                 "default_min": 0.5, "default_max": 2.5, "default_step": 0.5},
                {"path": "indicators.hft_microstructure.weight", "label": "HFT Microstructure weight", "type": "float",
                 "default_min": 0.5, "default_max": 2.5, "default_step": 0.5},
            ],
        },
        # Indicator parameters live under `indicators.<name>.params.<key>`
        # because the engine's IndicatorLoader reads `indicators_config.yaml`
        # whose schema nests tunables under `params:`. The trial task writes
        # a per-trial copy of that YAML with these overrides applied before
        # passing the path to `load_indicators_from_config_paths`.
        {
            "group": "RSI",
            "items": [
                {"path": "indicators.rsi.params.period", "label": "Period", "type": "int",
                 "default_min": 7, "default_max": 21, "default_step": 2},
                {"path": "indicators.rsi.params.oversold", "label": "Oversold", "type": "int",
                 "default_min": 20, "default_max": 35, "default_step": 5},
                {"path": "indicators.rsi.params.overbought", "label": "Overbought", "type": "int",
                 "default_min": 65, "default_max": 80, "default_step": 5},
            ],
        },
        {
            "group": "MA Crossover",
            "items": [
                {"path": "indicators.ma_crossover.params.fast_period", "label": "Fast period", "type": "int",
                 "default_min": 10, "default_max": 60, "default_step": 10},
                {"path": "indicators.ma_crossover.params.slow_period", "label": "Slow period", "type": "int",
                 "default_min": 100, "default_max": 250, "default_step": 25},
            ],
        },
        {
            "group": "MACD",
            "items": [
                {"path": "indicators.macd.params.fast_period", "label": "Fast period", "type": "int",
                 "default_min": 8, "default_max": 16, "default_step": 2},
                {"path": "indicators.macd.params.slow_period", "label": "Slow period", "type": "int",
                 "default_min": 20, "default_max": 32, "default_step": 2},
                {"path": "indicators.macd.params.signal_period", "label": "Signal period", "type": "int",
                 "default_min": 7, "default_max": 12, "default_step": 1},
            ],
        },
        {
            "group": "Bollinger Bands",
            "items": [
                {"path": "indicators.bollinger_bands.params.period", "label": "Period", "type": "int",
                 "default_min": 14, "default_max": 30, "default_step": 2},
                {"path": "indicators.bollinger_bands.params.std_dev", "label": "Std dev", "type": "float",
                 "default_min": 1.5, "default_max": 3.0, "default_step": 0.5},
            ],
        },
        {
            "group": "Super Regression",
            "items": [
                {"path": "indicators.super_regression.params.len", "label": "Length", "type": "int",
                 "default_min": 10, "default_max": 40, "default_step": 5},
                {"path": "indicators.super_regression.params.mult", "label": "Multiplier", "type": "float",
                 "default_min": 1.0, "default_max": 3.0, "default_step": 0.5},
            ],
        },
        {
            "group": "Stat Mean Reversion",
            "items": [
                {"path": "indicators.statistical_mean_reversion.params.lookback_period", "label": "Lookback", "type": "int",
                 "default_min": 10, "default_max": 40, "default_step": 5},
                {"path": "indicators.statistical_mean_reversion.params.z_score_threshold", "label": "Z-score threshold", "type": "float",
                 "default_min": 1.5, "default_max": 3.0, "default_step": 0.5},
                {"path": "indicators.statistical_mean_reversion.params.bollinger_period", "label": "Bollinger period", "type": "int",
                 "default_min": 14, "default_max": 30, "default_step": 2},
                {"path": "indicators.statistical_mean_reversion.params.bollinger_std", "label": "Bollinger std", "type": "float",
                 "default_min": 1.5, "default_max": 3.0, "default_step": 0.5},
                {"path": "indicators.statistical_mean_reversion.params.squeeze_threshold", "label": "Squeeze threshold", "type": "float",
                 "default_min": 0.05, "default_max": 0.25, "default_step": 0.05},
            ],
        },
        {
            "group": "Stat Momentum",
            "items": [
                {"path": "indicators.statistical_momentum.params.roc_period", "label": "ROC period", "type": "int",
                 "default_min": 5, "default_max": 20, "default_step": 5},
                {"path": "indicators.statistical_momentum.params.velocity_period", "label": "Velocity period", "type": "int",
                 "default_min": 3, "default_max": 10, "default_step": 1},
                {"path": "indicators.statistical_momentum.params.acceleration_period", "label": "Acceleration period", "type": "int",
                 "default_min": 2, "default_max": 6, "default_step": 1},
                {"path": "indicators.statistical_momentum.params.momentum_threshold", "label": "Momentum threshold", "type": "float",
                 "default_min": 0.01, "default_max": 0.05, "default_step": 0.01},
                {"path": "indicators.statistical_momentum.params.divergence_lookback", "label": "Divergence lookback", "type": "int",
                 "default_min": 10, "default_max": 40, "default_step": 5},
            ],
        },
        {
            "group": "Stat Cointegration",
            "items": [
                {"path": "indicators.statistical_cointegration.params.lookback_period", "label": "Lookback", "type": "int",
                 "default_min": 30, "default_max": 120, "default_step": 30},
                {"path": "indicators.statistical_cointegration.params.z_score_threshold", "label": "Z-score threshold", "type": "float",
                 "default_min": 1.5, "default_max": 3.0, "default_step": 0.5},
                {"path": "indicators.statistical_cointegration.params.cointegration_window", "label": "Cointegration window", "type": "int",
                 "default_min": 60, "default_max": 200, "default_step": 40},
                {"path": "indicators.statistical_cointegration.params.hedge_ratio_period", "label": "Hedge ratio period", "type": "int",
                 "default_min": 30, "default_max": 120, "default_step": 30},
                {"path": "indicators.statistical_cointegration.params.min_cointegration_pvalue", "label": "Min p-value", "type": "float",
                 "default_min": 0.01, "default_max": 0.1, "default_step": 0.02},
            ],
        },
        {
            "group": "Stat Arbitrage",
            "items": [
                {"path": "indicators.arbitrage_statistical.params.lookback_period", "label": "Lookback", "type": "int",
                 "default_min": 30, "default_max": 120, "default_step": 30},
                {"path": "indicators.arbitrage_statistical.params.std_threshold", "label": "Std threshold", "type": "float",
                 "default_min": 1.5, "default_max": 3.0, "default_step": 0.5},
                {"path": "indicators.arbitrage_statistical.params.confidence_level", "label": "Confidence level", "type": "float",
                 "default_min": 0.9, "default_max": 0.99, "default_step": 0.03},
                {"path": "indicators.arbitrage_statistical.params.half_life_period", "label": "Half-life period", "type": "int",
                 "default_min": 10, "default_max": 40, "default_step": 5},
                {"path": "indicators.arbitrage_statistical.params.min_spread_change", "label": "Min spread change", "type": "float",
                 "default_min": 0.005, "default_max": 0.05, "default_step": 0.005},
            ],
        },
        {
            "group": "HFT Order Flow",
            "items": [
                {"path": "indicators.hft_order_flow.params.ofi_threshold", "label": "OFI threshold", "type": "float",
                 "default_min": 0.2, "default_max": 0.5, "default_step": 0.05},
                {"path": "indicators.hft_order_flow.params.lookback_period", "label": "Lookback", "type": "int",
                 "default_min": 10, "default_max": 40, "default_step": 5},
                {"path": "indicators.hft_order_flow.params.cumulative_delta_period", "label": "Cum. delta period", "type": "int",
                 "default_min": 10, "default_max": 40, "default_step": 5},
                {"path": "indicators.hft_order_flow.params.volume_confirmation_multiplier", "label": "Vol. confirmation mult.", "type": "float",
                 "default_min": 1.0, "default_max": 2.5, "default_step": 0.25},
            ],
        },
        {
            "group": "HFT Microstructure",
            "items": [
                {"path": "indicators.hft_microstructure.params.lookback_period", "label": "Lookback", "type": "int",
                 "default_min": 10, "default_max": 40, "default_step": 5},
                {"path": "indicators.hft_microstructure.params.liquidity_threshold", "label": "Liquidity threshold", "type": "float",
                 "default_min": 0.1, "default_max": 0.4, "default_step": 0.05},
                {"path": "indicators.hft_microstructure.params.price_impact_period", "label": "Price impact period", "type": "int",
                 "default_min": 5, "default_max": 20, "default_step": 5},
                {"path": "indicators.hft_microstructure.params.reversal_threshold", "label": "Reversal threshold", "type": "float",
                 "default_min": 0.01, "default_max": 0.05, "default_step": 0.01},
                {"path": "indicators.hft_microstructure.params.min_price_drop", "label": "Min price drop", "type": "float",
                 "default_min": 0.01, "default_max": 0.05, "default_step": 0.01},
                {"path": "indicators.hft_microstructure.params.min_price_spike", "label": "Min price spike", "type": "float",
                 "default_min": 0.01, "default_max": 0.05, "default_step": 0.01},
            ],
        },
        {
            "group": "HFT Momentum Breakout",
            "items": [
                {"path": "indicators.hft_momentum_breakout.params.volume_spike_multiplier", "label": "Vol. spike mult.", "type": "float",
                 "default_min": 1.5, "default_max": 3.5, "default_step": 0.5},
                {"path": "indicators.hft_momentum_breakout.params.lookback_period", "label": "Lookback", "type": "int",
                 "default_min": 10, "default_max": 40, "default_step": 5},
                {"path": "indicators.hft_momentum_breakout.params.acceleration_period", "label": "Acceleration period", "type": "int",
                 "default_min": 3, "default_max": 10, "default_step": 1},
                {"path": "indicators.hft_momentum_breakout.params.min_acceleration", "label": "Min acceleration", "type": "float",
                 "default_min": 0.0005, "default_max": 0.003, "default_step": 0.0005},
            ],
        },
    ]

    # Load current enabled flags from indicators_config.yaml once, then tag
    # any group whose items target a single indicator with that flag.
    enabled_map: dict = {}
    try:
        indicators_path = settings.INDICATORS_CONFIG_PATH
        if indicators_path.exists():
            with open(indicators_path, "r", encoding="utf-8") as f:
                ind_cfg = yaml.safe_load(f) or {}
            for name, data in (ind_cfg.get("indicators") or {}).items():
                enabled_map[name] = bool((data or {}).get("enabled", False))
    except Exception:  # noqa: BLE001
        enabled_map = {}

    for group in groups:
        names_in_group = set()
        for item in group.get("items", []):
            p = item.get("path", "") or ""
            if p.startswith("indicators."):
                parts = p.split(".")
                if len(parts) >= 2 and parts[1]:
                    names_in_group.add(parts[1])
        # Per-indicator group: a single indicator's tunables. Mark with the
        # YAML flag so the UI can render an "enabled / disabled" badge.
        if len(names_in_group) == 1:
            name = next(iter(names_in_group))
            group["indicator_name"] = name
            group["group_enabled"] = enabled_map.get(name, False)
        # Multi-indicator group (e.g. "Indicator Weights"): no single flag
        # applies. Surface a per-item enabled flag so the UI can colour each
        # row individually.
        elif len(names_in_group) > 1:
            group["indicator_group"] = True
            for item in group.get("items", []):
                p = item.get("path", "") or ""
                if p.startswith("indicators."):
                    parts = p.split(".")
                    if len(parts) >= 2 and parts[1]:
                        item["indicator_name"] = parts[1]
                        item["indicator_enabled"] = enabled_map.get(parts[1], False)

    return groups


@api.post("/optimization/runs/", response=OptimizationRunOut)
def start_optimization(request, payload: OptimizationRunIn):
    config_snapshot: Dict[str, Any] = {}
    if payload.config_id:
        try:
            tc = TradingConfig.objects.get(pk=payload.config_id)
            config_snapshot = dict(tc.config_json or {})
        except TradingConfig.DoesNotExist:
            pass
    if not config_snapshot:
        config_snapshot = _load_yaml_config()
    if payload.config_override:
        config_snapshot.update(payload.config_override)

    if not config_snapshot:
        return api.create_response(
            request,
            {"message": "No trading config available to seed the optimization."},
            status=400,
        )

    param_space = [p.dict() for p in (payload.parameter_space or [])]
    if not param_space:
        return api.create_response(
            request, {"message": "parameter_space cannot be empty"}, status=400,
        )

    cpu_max = max(1, (os.cpu_count() or 1) * 2)
    worker_count = max(1, min(int(payload.worker_count or 1), cpu_max))

    run = OptimizationRun.objects.create(
        name=(payload.name or "").strip(),
        config_id=payload.config_id,
        config_snapshot=config_snapshot,
        symbols=payload.symbols,
        start_date=payload.start_date,
        end_date=payload.end_date,
        resolution=payload.resolution,
        method=payload.method,
        objective=payload.objective,
        max_trials=int(payload.max_trials or 50),
        min_trades=int(payload.min_trades or 0),
        worker_count=worker_count,
        parameter_space=param_space,
        status="pending",
        control="run",
    )

    from .tasks import run_optimization_task
    task = run_optimization_task.delay(run.id)
    if task and task.id:
        run.celery_task_id = task.id
        run.save(update_fields=["celery_task_id"])

    run.refresh_from_db()
    return run


@api.get("/optimization/runs/", response=List[OptimizationRunOut])
def list_optimization_runs(request):
    return list(OptimizationRun.objects.all())


@api.get("/optimization/runs/{run_id}/", response=OptimizationDetailOut)
def get_optimization_detail(request, run_id: int):
    run = OptimizationRun.objects.get(pk=run_id)
    trials = list(run.trials.all())
    return {"run": run, "trials": trials}


@api.get("/optimization/runs/{run_id}/status/")
def get_optimization_status(request, run_id: int):
    """Polling fallback: returns enough state for the UI without trials."""
    run = OptimizationRun.objects.get(pk=run_id)
    return {
        "id": run.id,
        "status": run.status,
        "completed_trials": run.completed_trials,
        "total_trials": run.total_trials,
        "progress_pct": run.progress_pct,
        "best_trial_index": run.best_trial_index,
        "best_params": run.best_params_json,
        "best_metrics": run.best_metrics_json,
        "best_summary": run.best_summary_json,
        "error_message": run.error_message,
    }


def _set_optimization_control(run_id: int, control: str) -> OptimizationRun:
    run = OptimizationRun.objects.get(pk=run_id)
    run.control = control
    run.save(update_fields=["control"])
    return run


@api.post("/optimization/runs/{run_id}/pause/", response=OptimizationRunOut)
def pause_optimization(request, run_id: int):
    return _set_optimization_control(run_id, "pause")


@api.post("/optimization/runs/{run_id}/resume/", response=OptimizationRunOut)
def resume_optimization(request, run_id: int):
    return _set_optimization_control(run_id, "run")


@api.post("/optimization/runs/{run_id}/stop/", response=OptimizationRunOut)
def stop_optimization(request, run_id: int):
    run = _set_optimization_control(run_id, "stop")
    if run.celery_task_id:
        try:
            from web_platform.celery import app as celery_app
            celery_app.control.revoke(run.celery_task_id, terminate=False)
        except Exception:  # noqa: BLE001
            pass
    return run


@api.delete("/optimization/runs/{run_id}/", response=MessageOut)
def delete_optimization_run(request, run_id: int):
    OptimizationRun.objects.filter(pk=run_id).delete()
    return {"message": "Deleted"}


@api.post("/optimization/runs/{run_id}/apply/", response=ConfigOut)
def apply_optimization_best(request, run_id: int, payload: OptimizationApplyIn):
    """Materialize the best-trial parameters as a new ``TradingConfig`` row.

    Optionally writes the same overrides back into ``trading_config.yaml`` so
    that subsequent backtests / live sessions started from "default (YAML)"
    pick up the tuned values automatically.
    """
    run = OptimizationRun.objects.get(pk=run_id)
    if not run.best_params_json:
        return api.create_response(
            request, {"message": "No best trial yet; cannot apply."}, status=400,
        )

    from .tasks import _build_trial_config
    base = dict(run.config_snapshot or {}) or _load_yaml_config()
    merged = _build_trial_config(base, run.best_params_json)
    merged.setdefault("backtest", {})["enabled"] = False

    name = (payload.name or "").strip() or f"Optimized #{run.pk}"
    if payload.activate:
        TradingConfig.objects.filter(is_active=True).update(is_active=False)
    cfg = TradingConfig.objects.create(
        name=name, config_json=merged, is_active=bool(payload.activate),
    )

    if payload.write_yaml:
        trading_path = settings.TRADING_CONFIG_PATH
        if trading_path.exists():
            with open(trading_path, "r", encoding="utf-8") as f:
                current = yaml.safe_load(f) or {}
            merged_yaml = _build_trial_config(current, run.best_params_json)
            merged_yaml.setdefault("backtest", {})["enabled"] = False
            with open(trading_path, "w", encoding="utf-8") as f:
                yaml.dump(
                    merged_yaml, f, default_flow_style=False, sort_keys=False,
                    allow_unicode=True, width=120,
                )

    return cfg


# ─── Indicators Endpoint ───────────────────────────────────

@api.get("/indicators/", response=List[IndicatorOut])
def list_indicators(request):
    indicators_path = settings.INDICATORS_CONFIG_PATH
    if not indicators_path.exists():
        return []

    with open(indicators_path, "r") as f:
        conf = yaml.safe_load(f)

    result = []
    for name, data in conf.get("indicators", {}).items():
        result.append({
            "name": name,
            "enabled": data.get("enabled", False),
            "weight": data.get("weight", 1.0),
            "module": data.get("module", ""),
            "params": data.get("params", {}),
        })
    return result
