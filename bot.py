"""FXCarryGuard — Autonomous live spot forex trading bot for predicted-forex-week-01.

Python 3.13 stdlib only. Zero secrets committed to git.
Trades ONLY asset_class="fx" spot pairs on predicted.gg (default: Kraken FX pairs
EUR-USD.KRAKEN, GBP-USD.KRAKEN, USD-CAD.KRAKEN, USD-CHF.KRAKEN, AUD-USD.KRAKEN),
tagging 100% of orders with client_order_id = "mf1.<commit8>.<n>".

Objective: maximize annualized MPPM(gamma=10) across 5 FX trading days ending at
17:00 America/New_York (2026-12-28, 2026-12-29, 2026-12-30, 2026-12-31, 2027-01-04).

Environment variables (never commit keys):
  CT_API_KEY               Bearer API key for the bound predicted.gg agent
  RACE_COMMIT8             First 8 hex characters of the submitted git commit SHA
  PREDICTED_API_URL        Base URL (default https://api.predicted.gg)
  PREDICTED_SECRETS_FILE   Optional path (outside repo) holding {"api_key": "..."}
  TRADE_SYMBOLS            Comma-separated FX pairs (default 5 Kraken majors)
  POLL_INTERVAL_SEC        Seconds between cycles (default 60)
  STATE_FILE               Persistent state JSON path (default bot_state.json)
  DRY_RUN                  "1" to log intended orders without sending POST /v1/orders
  ONCE                     "1" to execute one cycle and exit
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

try:
    from zoneinfo import ZoneInfo

    NY_TZ: Any = ZoneInfo("America/New_York")
except Exception:
    # Late December / early January Eastern Time is always EST (UTC-5).
    NY_TZ = timezone(timedelta(hours=-5))

ASSET_CLASS = "fx"
TIME_IN_FORCE = "gtc"
USER_AGENT = "fxcarryguard-forex-week-01/1.0"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)
KRAKEN_FX_RE = re.compile(r"^[A-Z]{3}-[A-Z]{3}\.KRAKEN$")
TAG_RE = re.compile(r"^mf1\.[0-9a-f]{8}\.[0-9]+$")

DEFAULT_SYMBOLS = (
    "EUR-USD.KRAKEN",
    "GBP-USD.KRAKEN",
    "USD-CAD.KRAKEN",
    "USD-CHF.KRAKEN",
    "AUD-USD.KRAKEN",
)

# Tight per-pair spread ceilings in basis points to protect against thin holiday books.
PAIR_MAX_SPREAD_BPS: dict[str, float] = {
    "EUR-USD.KRAKEN": 2.8,
    "GBP-USD.KRAKEN": 3.2,
    "USD-CAD.KRAKEN": 3.2,
    "USD-CHF.KRAKEN": 4.0,
    "AUD-USD.KRAKEN": 4.2,
}

# Risk parameters calibrated on Kraken 30-day 1h OHLC for annualized MPPM(gamma=10), 260 days/yr.
DAYS_PER_YEAR = 260.0
Z_LOOKBACK_1H = 24
ENTRY_Z_BASE = 1.60
ENTRY_Z_RELAXED = 1.25
EXIT_Z = 0.20
STOP_Z = 3.30
VOL_RATIO_VETO = 1.75
RET_24H_VETO = 0.0090
RET_72H_VETO = 0.0155
PAIR_STOP_LOSS_FRAC = 0.0055
MAX_HOLD_SEC = 36 * 3600
TARGET_DAILY_VOL_PER_POS = 0.00110
MIN_POS_FRAC = 0.08
MAX_POS_FRAC = 0.20
MAX_GROSS_FRAC = 0.80
MAX_NET_USD_FRAC = 0.40
REBALANCE_BAND_FRAC = 0.015
ORDER_COOLDOWN_SEC = 300
DAILY_LOSS_STOP_FRAC = -0.0055
DAILY_PROFIT_LOCK_FRAC = 0.0035
DRAWDOWN_BRAKE_FRAC = -0.018
DRAWDOWN_HALT_FRAC = -0.030
INSTRUMENT_REFRESH_SEC = 1800
MIN_FILLS_TARGET = 10

# Key race schedule boundaries (all converted cleanly via America/New_York).
RACE_END_UTC = datetime(2027, 1, 4, 22, 0, 0, tzinfo=timezone.utc)
HOLIDAY_CLOSE_ET = datetime(2026, 12, 31, 17, 0, 0, tzinfo=NY_TZ)
HOLIDAY_REOPEN_ET = datetime(2027, 1, 3, 17, 0, 0, tzinfo=NY_TZ)
FIRST_OPEN_ET = datetime(2026, 12, 27, 17, 0, 0, tzinfo=NY_TZ)


def to_ny(now_utc: datetime) -> datetime:
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(NY_TZ)


def fx_trading_day_key(now_utc: datetime) -> str:
    """Return the ISO date of the FX trading day ending at 17:00 America/New_York."""
    ny = to_ny(now_utc)
    d = ny.date()
    if ny.hour >= 17:
        d = d + timedelta(days=1)
    while d.weekday() >= 5:  # Sat=5, Sun=6 roll into Monday
        d = d + timedelta(days=1)
    return d.isoformat()


def check_fx_session(now_utc: datetime) -> tuple[bool, str, bool]:
    """Return (can_trade, reason, should_flatten_pre_close).

    Handles:
      - Pre-opening weekend before Sunday 2026-12-27 17:00 ET
      - Daily rollover pause: 16:55 - 17:15 ET
      - Pre-New-Year flatten window: Thu 2026-12-31 16:30 - 16:55 ET
      - Holiday & weekend closure: Thu 2026-12-31 17:00 ET - Sun 2027-01-03 17:00 ET
      - Generic weekend closure: Fri 17:00 ET - Sun 17:00 ET
      - Final deadline window: Mon 2027-01-04 16:40 - 17:00 ET (no new opens)
    """
    ny = to_ny(now_utc)
    if ny < FIRST_OPEN_ET:
        return False, "pre_week_open", False
    if now_utc >= RACE_END_UTC - timedelta(minutes=5):
        return False, "race_ending_cutoff", False
    if HOLIDAY_CLOSE_ET <= ny < HOLIDAY_REOPEN_ET:
        return False, "new_year_holiday_closure", False

    wd = ny.weekday()
    hm = ny.hour * 60 + ny.minute

    # Generic weekend closure (Fri >= 17:00, all Sat, Sun < 17:00)
    if (wd == 4 and hm >= 17 * 60) or wd == 5 or (wd == 6 and hm < 17 * 60):
        return False, "weekend_closure", False

    # Daily rollover pause: 16:55 to 17:15 ET
    if (16 * 60 + 55) <= hm < (17 * 60 + 15):
        return False, "daily_rollover_pause", False

    # Pre-New-Year flatten window (avoid 3.5-day holiday gap variance!)
    if ny.date().isoformat() == "2026-12-31" and (16 * 60 + 30) <= hm < (16 * 60 + 55):
        return True, "pre_holiday_flatten", True

    # Final afternoon de-risk before race deadline (16:40 - 16:55 ET on Jan 4)
    if ny.date().isoformat() == "2027-01-04" and (16 * 60 + 40) <= hm < (16 * 60 + 55):
        return True, "pre_deadline_flatten", True

    return True, "open", False


def compute_mppm(daily_returns: list[float], gamma: float = 10.0, days_per_year: float = DAYS_PER_YEAR, rf: float = 0.0) -> float:
    """Exact annualized MPPM(gamma) with explicit -100 ruin floor."""
    if not daily_returns:
        return 0.0
    if abs(gamma - 1.0) < 1e-12:
        raise ValueError("gamma must not equal 1.0")
    total = 0.0
    for r in daily_returns:
        gross = (1.0 + r) / (1.0 + rf)
        if gross <= 0.0 or not math.isfinite(gross):
            return -100.0
        term = gross ** (1.0 - gamma)
        if not math.isfinite(term):
            return -100.0
        total += term
    avg = total / len(daily_returns)
    if avg <= 0.0 or not math.isfinite(avg):
        return -100.0
    score = (days_per_year / (1.0 - gamma)) * math.log(avg)
    return max(-100.0, score) if math.isfinite(score) else -100.0


def pair_currencies(symbol: str) -> tuple[str, str]:
    base, sep, quote = symbol.split(".")[0].partition("-")
    if not sep or len(base) != 3 or len(quote) != 3:
        raise ValueError(f"Invalid FX symbol: {symbol}")
    return base, quote


def unit_value_usd(symbol: str, price: float) -> float:
    """USD notional value per 1.0 unit of base currency."""
    base, quote = pair_currencies(symbol)
    if quote == "USD":
        return price
    if base == "USD":
        return 1.0
    raise ValueError(f"{symbol} has no USD leg")


def usd_exposure_sign(symbol: str) -> float:
    """+1 when a long position in symbol is long USD, -1 when short USD."""
    base, quote = pair_currencies(symbol)
    if base == "USD":
        return 1.0
    if quote == "USD":
        return -1.0
    raise ValueError(f"{symbol} has no USD leg")


def decimals_for_increment(inc_str: str) -> int:
    s = inc_str.strip()
    if "." not in s:
        return 0
    return len(s.split(".", 1)[1].rstrip("0"))


def format_qty_step(qty: float, qty_increment: str) -> str:
    """Round quantity DOWN to exact qty_increment multiple as a plain decimal string."""
    inc = float(qty_increment)
    if inc <= 0.0 or qty <= 0.0 or not math.isfinite(qty):
        return "0"
    steps = math.floor(qty / inc + 1e-12)
    val = steps * inc
    dec = decimals_for_increment(qty_increment)
    if dec == 0:
        return str(int(round(val)))
    text = f"{val:.{dec}f}".rstrip("0").rstrip(".")
    return text or "0"


def assert_order_safe(order: dict[str, Any], allowed_symbols: set[str], commit8: str) -> None:
    """Hard pre-trade guard enforcing FX purity, tag format, and required fields."""
    if order.get("asset_class") != ASSET_CLASS:
        raise ValueError(f"Blocked non-FX asset_class={order.get('asset_class')!r}")
    sym = str(order.get("symbol", ""))
    if not KRAKEN_FX_RE.match(sym) or sym not in allowed_symbols:
        raise ValueError(f"Blocked disallowed symbol={sym!r}")
    cid = str(order.get("client_order_id", ""))
    if not TAG_RE.match(cid) or not cid.startswith(f"mf1.{commit8.lower()}."):
        raise ValueError(f"Invalid repo-to-tape tag={cid!r}")
    if order.get("side") not in ("buy", "sell"):
        raise ValueError(f"Invalid side={order.get('side')!r}")
    if order.get("type") != "market" or order.get("time_in_force") != TIME_IN_FORCE:
        raise ValueError("Only gtc market orders allowed for live execution")


def realized_vol(closes: list[float], window: int) -> float:
    if len(closes) < window + 1 or window < 2:
        return 0.0
    slice_c = closes[-(window + 1) :]
    rets: list[float] = []
    for i in range(1, len(slice_c)):
        if slice_c[i - 1] <= 0.0 or slice_c[i] <= 0.0:
            return 0.0
        rets.append(math.log(slice_c[i] / slice_c[i - 1]))
    mean_r = sum(rets) / len(rets)
    var = sum((r - mean_r) ** 2 for r in rets) / max(1, len(rets) - 1)
    return math.sqrt(max(0.0, var))


@dataclass
class SignalSnapshot:
    symbol: str
    mid: float
    spread_bps: float
    z_4h: float
    vol_ratio: float
    daily_vol: float
    ret_24h: float
    ret_72h: float
    last_ret_5m: float
    prev_ret_5m: float
    direction: int  # -1, 0, +1 target stance
    exit_only: bool
    reason: str


def compute_fx_signal(
    symbol: str,
    bid: float,
    ask: float,
    closes_5m: list[float],
    closes_1h: list[float],
    entry_z: float = ENTRY_Z_BASE,
    exit_z: float = EXIT_Z,
    stop_z: float = STOP_Z,
    current_side: int = 0,
    max_spread_bps: float | None = None,
) -> SignalSnapshot:
    """Compute spread-aware, breakout-filtered 24h mean-reversion FX signal with 5m stabilization."""
    if bid <= 0.0 or ask <= 0.0 or ask < bid:
        return SignalSnapshot(symbol, 0.0, 999.0, 0.0, 1.0, 0.005, 0.0, 0.0, 0.0, 0.0, 0, True, "bad_quote")

    mid = 0.5 * (bid + ask)
    spread_bps = (ask - bid) / mid * 10000.0
    spread_cap = PAIR_MAX_SPREAD_BPS.get(symbol, 3.5) if max_spread_bps is None else max_spread_bps

    if len(closes_5m) < 3 or len(closes_1h) < 97:
        return SignalSnapshot(symbol, mid, spread_bps, 0.0, 1.0, 0.005, 0.0, 0.0, 0.0, 0.0, 0, True, "insufficient_bars")

    # 24-hour rolling z-score on hourly log closes anchored by live mid price
    window_1h = list(closes_1h[-(Z_LOOKBACK_1H - 1) :]) + [mid]
    logs = [math.log(p) for p in window_1h if p > 0.0]
    if len(logs) < Z_LOOKBACK_1H - 2:
        return SignalSnapshot(symbol, mid, spread_bps, 0.0, 1.0, 0.005, 0.0, 0.0, 0.0, 0.0, 0, True, "bad_1h_history")
    mu = sum(logs) / len(logs)
    var = sum((x - mu) ** 2 for x in logs) / max(1, len(logs) - 1)
    # Minimum sigma floor prevents firing on dead flat holiday ticks
    sigma = max(math.sqrt(max(0.0, var)), 0.00040)
    z_24h = (logs[-1] - mu) / sigma

    # Micro 5m returns (stabilization filter against entering mid-spike)
    last_ret_5m = math.log(mid / closes_5m[-1]) if closes_5m[-1] > 0.0 else 0.0
    prev_ret_5m = math.log(closes_5m[-1] / closes_5m[-2]) if closes_5m[-2] > 0.0 and closes_5m[-1] > 0.0 else 0.0

    # 1h volatility regime & breakout veto
    rv_24 = realized_vol(closes_1h, 24)
    rv_96 = realized_vol(closes_1h, 96)
    vol_ratio = (rv_24 / rv_96) if rv_96 > 1e-8 else 1.0
    daily_vol = max(0.0018, min(0.025, rv_96 * math.sqrt(24.0)))
    ret_24h = (mid / closes_1h[-24] - 1.0) if closes_1h[-24] > 0.0 else 0.0
    ret_72h = (mid / closes_1h[-72] - 1.0) if closes_1h[-72] > 0.0 else 0.0

    # Stop-loss breakout & profit-take exits for existing positions
    if current_side != 0:
        if abs(z_24h) >= stop_z:
            return SignalSnapshot(symbol, mid, spread_bps, z_24h, vol_ratio, daily_vol, ret_24h, ret_72h, last_ret_5m, prev_ret_5m, 0, False, "stop_z_breakout")
        if (current_side > 0 and z_24h >= -exit_z) or (current_side < 0 and z_24h <= exit_z):
            return SignalSnapshot(symbol, mid, spread_bps, z_24h, vol_ratio, daily_vol, ret_24h, ret_72h, last_ret_5m, prev_ret_5m, 0, False, "mean_reverted_tp")
        if vol_ratio > VOL_RATIO_VETO * 1.15:
            return SignalSnapshot(symbol, mid, spread_bps, z_24h, vol_ratio, daily_vol, ret_24h, ret_72h, last_ret_5m, prev_ret_5m, 0, False, "vol_shock_exit")
        return SignalSnapshot(symbol, mid, spread_bps, z_24h, vol_ratio, daily_vol, ret_24h, ret_72h, last_ret_5m, prev_ret_5m, current_side, False, "hold")

    # Flat: evaluate new entry gates
    if spread_bps > spread_cap:
        return SignalSnapshot(symbol, mid, spread_bps, z_24h, vol_ratio, daily_vol, ret_24h, ret_72h, last_ret_5m, prev_ret_5m, 0, True, "spread_too_wide")
    if vol_ratio > VOL_RATIO_VETO:
        return SignalSnapshot(symbol, mid, spread_bps, z_24h, vol_ratio, daily_vol, ret_24h, ret_72h, last_ret_5m, prev_ret_5m, 0, True, "vol_regime_veto")
    if abs(ret_24h) > RET_24H_VETO or abs(ret_72h) > RET_72H_VETO:
        return SignalSnapshot(symbol, mid, spread_bps, z_24h, vol_ratio, daily_vol, ret_24h, ret_72h, last_ret_5m, prev_ret_5m, 0, True, "trend_breakout_veto")

    # Mild spread adjustment so wider pairs require proportionally cleaner reversion
    eff_entry_z = entry_z + 0.08 * max(0.0, spread_bps - 0.8)

    # Fade extreme 24h deviation once 5m impulse is no longer accelerating adversely
    if z_24h <= -eff_entry_z and last_ret_5m >= -0.00035:
        return SignalSnapshot(symbol, mid, spread_bps, z_24h, vol_ratio, daily_vol, ret_24h, ret_72h, last_ret_5m, prev_ret_5m, 1, False, "mr_long_entry")
    if z_24h >= eff_entry_z and last_ret_5m <= 0.00035:
        return SignalSnapshot(symbol, mid, spread_bps, z_24h, vol_ratio, daily_vol, ret_24h, ret_72h, last_ret_5m, prev_ret_5m, -1, False, "mr_short_entry")

    return SignalSnapshot(symbol, mid, spread_bps, z_24h, vol_ratio, daily_vol, ret_24h, ret_72h, last_ret_5m, prev_ret_5m, 0, False, "neutral")


def inverse_vol_fraction(daily_vol: float, risk_scale: float = 1.0) -> float:
    if daily_vol <= 0.0 or not math.isfinite(daily_vol):
        return MIN_POS_FRAC * risk_scale
    raw = TARGET_DAILY_VOL_PER_POS / daily_vol
    capped = max(MIN_POS_FRAC, min(MAX_POS_FRAC, raw))
    return min(MAX_POS_FRAC, capped * max(0.0, risk_scale))


def build_target_notionals(
    signals: dict[str, SignalSnapshot],
    equity: float,
    risk_scale: float,
    gross_cap_frac: float = MAX_GROSS_FRAC,
    net_usd_cap_frac: float = MAX_NET_USD_FRAC,
) -> dict[str, float]:
    """Compute signed base-pair target USD notionals enforcing gross and net-USD caps."""
    if equity <= 0.0 or risk_scale <= 0.0:
        return {sym: 0.0 for sym in signals}

    targets: dict[str, float] = {}
    for sym, sig in signals.items():
        if sig.direction == 0:
            targets[sym] = 0.0
        else:
            frac = inverse_vol_fraction(sig.daily_vol, risk_scale)
            targets[sym] = sig.direction * frac * equity

    # Cap total gross notional
    gross = sum(abs(v) for v in targets.values())
    max_gross = gross_cap_frac * equity
    if gross > max_gross and gross > 0.0:
        scale = max_gross / gross
        targets = {k: v * scale for k, v in targets.items()}

    # Cap aggregate USD directional exposure to damp macro shocks
    net_usd = sum(v * usd_exposure_sign(k) for k, v in targets.items())
    max_usd = net_usd_cap_frac * equity
    if abs(net_usd) > max_usd:
        excess = abs(net_usd) - max_usd
        sign_excess = 1.0 if net_usd > 0.0 else -1.0
        # Trim only contributors aligned with the excess USD direction
        contrib = {
            k: abs(v)
            for k, v in targets.items()
            if v != 0.0 and (v * usd_exposure_sign(k)) * sign_excess > 0.0
        }
        total_contrib = sum(contrib.values())
        if total_contrib > 0.0:
            trim_ratio = max(0.0, (total_contrib - excess) / total_contrib)
            for k in contrib:
                targets[k] *= trim_ratio

    return targets


@dataclass
class InstrumentSpec:
    symbol: str
    asset_class: str
    min_qty: float
    qty_increment: str
    price_increment: str
    close_only: bool
    status: str


@dataclass
class PositionInfo:
    symbol: str
    qty: float  # signed (+long, -short)
    qty_text: str  # exact positive decimal string from venue API
    side: str  # "long" or "short"
    avg_entry: float = 0.0
    unrealized_pnl: float = 0.0


@dataclass
class BotState:
    base_url: str
    api_key: str
    commit8: str
    symbols: list[str]
    state_file: Path
    dry_run: bool = False
    poll_sec: int = 60
    seq: int = 0
    day_key: str = ""
    day_open_equity: float = 0.0
    peak_equity: float = 0.0
    daily_halted: bool = False
    dd_halt_until: float = 0.0
    next_open_backoff_until: float = 0.0
    last_order_at: dict[str, float] = field(default_factory=dict)
    entry_at: dict[str, float] = field(default_factory=dict)
    entry_price: dict[str, float] = field(default_factory=dict)
    filled_orders: int = 0
    orders_accepted: int = 0
    last_fx_swap_total: float = 0.0
    instruments: dict[str, InstrumentSpec] = field(default_factory=dict)
    instruments_fetched_at: float = 0.0
    ohlc_5m_cache: dict[str, tuple[float, list[float]]] = field(default_factory=dict)
    ohlc_1h_cache: dict[str, tuple[float, list[float]]] = field(default_factory=dict)

    def load_persisted(self) -> None:
        if not self.state_file.is_file():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        self.seq = max(self.seq, int(raw.get("seq") or 0))
        self.day_key = str(raw.get("day_key") or "")
        self.day_open_equity = float(raw.get("day_open_equity") or 0.0)
        self.peak_equity = float(raw.get("peak_equity") or 0.0)
        self.daily_halted = bool(raw.get("daily_halted") or False)
        self.dd_halt_until = float(raw.get("dd_halt_until") or 0.0)
        self.filled_orders = int(raw.get("filled_orders") or 0)
        self.orders_accepted = int(raw.get("orders_accepted") or 0)
        self.last_fx_swap_total = float(raw.get("last_fx_swap_total") or 0.0)
        if isinstance(raw.get("last_order_at"), dict):
            self.last_order_at = {str(k): float(v) for k, v in raw["last_order_at"].items()}
        if isinstance(raw.get("entry_at"), dict):
            self.entry_at = {str(k): float(v) for k, v in raw["entry_at"].items()}
        if isinstance(raw.get("entry_price"), dict):
            self.entry_price = {str(k): float(v) for k, v in raw["entry_price"].items()}

    def save_persisted(self) -> None:
        data = {
            "seq": self.seq,
            "day_key": self.day_key,
            "day_open_equity": self.day_open_equity,
            "peak_equity": self.peak_equity,
            "daily_halted": self.daily_halted,
            "dd_halt_until": self.dd_halt_until,
            "filled_orders": self.filled_orders,
            "orders_accepted": self.orders_accepted,
            "last_fx_swap_total": self.last_fx_swap_total,
            "last_order_at": self.last_order_at,
            "entry_at": self.entry_at,
            "entry_price": self.entry_price,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        tmp = self.state_file.with_suffix(self.state_file.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.state_file)


class ApiError(RuntimeError):
    def __init__(self, status: int, code: str, message: str, details: dict[str, Any], retry_after: float = 0.0) -> None:
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status = status
        self.code = code
        self.details = details
        self.retry_after = retry_after


def api_json(base_url: str, api_key: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}{path}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    method = "GET" if payload is None else "POST"
    req = Request(
        url,
        data=data,
        method=method,
        headers={
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        retry_after = 0.0
        ra_hdr = exc.headers.get("Retry-After") if exc.headers else None
        if ra_hdr:
            try:
                retry_after = float(ra_hdr)
            except ValueError:
                retry_after = 0.0
        try:
            doc = json.loads(body)
            code = str(doc.get("code") or "http_error")
            msg = str(doc.get("message") or body[:250])
            details = doc.get("details") if isinstance(doc.get("details"), dict) else {}
        except Exception:
            code, msg, details = "http_error", body[:250], {}
        raise ApiError(exc.code, code, msg, details, retry_after) from exc


def fetch_json(url: str) -> Any:
    req = Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
    with urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_kraken_tickers(symbols: list[str]) -> dict[str, tuple[float, float]]:
    """Return {symbol: (bid, ask)} for all requested Kraken FX pairs in one HTTP call."""
    pairs = [s[:7] for s in symbols if KRAKEN_FX_RE.match(s)]
    if not pairs:
        return {}
    query = ",".join(p.replace("-", "") for p in pairs)
    doc = fetch_json(f"https://api.kraken.com/0/public/Ticker?assetVersion=1&pair={query}")
    result = doc.get("result")
    if not isinstance(result, dict):
        raise RuntimeError(f"Kraken ticker error: {doc.get('error')}")
    out: dict[str, tuple[float, float]] = {}
    for pair in pairs:
        t = result.get(pair.replace("-", "/"))
        if not isinstance(t, dict):
            continue
        ask = float(t["a"][0])
        bid = float(t["b"][0])
        if ask > 0.0 and bid > 0.0 and ask >= bid:
            out[f"{pair}.KRAKEN"] = (bid, ask)
    return out


def fetch_kraken_ohlc_closes(symbol: str, interval_min: int) -> list[float]:
    """Fetch closed-bar close prices from Kraken public OHLC."""
    pair_nodash = symbol[:7].replace("-", "")
    pair_slash = symbol[:7].replace("-", "/")
    doc = fetch_json(f"https://api.kraken.com/0/public/OHLC?assetVersion=1&pair={pair_nodash}&interval={interval_min}")
    result = doc.get("result")
    if not isinstance(result, dict):
        raise RuntimeError(f"Kraken OHLC error {symbol}: {doc.get('error')}")
    bars = result.get(pair_slash)
    if not isinstance(bars, list) or len(bars) < 2:
        return []
    # Exclude the still-forming final bar; live ticker mid is appended during signal computation.
    closes: list[float] = []
    for row in bars[:-1]:
        try:
            c = float(row[4])
            if math.isfinite(c) and c > 0.0:
                closes.append(c)
        except Exception:
            continue
    return closes


def get_cached_ohlc(state: BotState, symbol: str, interval_min: int, ttl_sec: float) -> list[float]:
    cache = state.ohlc_5m_cache if interval_min == 5 else state.ohlc_1h_cache
    now = time.time()
    cached = cache.get(symbol)
    if cached and (now - cached[0]) < ttl_sec:
        return cached[1]
    closes = fetch_kraken_ohlc_closes(symbol, interval_min)
    if closes:
        cache[symbol] = (now, closes)
    return closes


def refresh_instruments(state: BotState, force: bool = False) -> None:
    now = time.time()
    if not force and state.instruments and (now - state.instruments_fetched_at) < INSTRUMENT_REFRESH_SEC:
        return
    doc = api_json(state.base_url, state.api_key, "/v1/instruments?asset_class=fx")
    items = doc.get("items") if isinstance(doc, dict) else None
    if not isinstance(items, list):
        return
    updated: dict[str, InstrumentSpec] = {}
    for it in items:
        sym = str(it.get("symbol") or "")
        if not sym or it.get("asset_class") != ASSET_CLASS:
            continue
        updated[sym] = InstrumentSpec(
            symbol=sym,
            asset_class=ASSET_CLASS,
            min_qty=float(it.get("min_qty") or 1.0),
            qty_increment=str(it.get("qty_increment") or "0.00000001"),
            price_increment=str(it.get("price_increment") or "0.00001"),
            close_only=bool(it.get("close_only") or False),
            status=str(it.get("status") or ""),
        )
    if updated:
        state.instruments = updated
        state.instruments_fetched_at = now


def parse_positions(pos_doc: dict[str, Any]) -> dict[str, PositionInfo]:
    out: dict[str, PositionInfo] = {}
    for it in pos_doc.get("items") or []:
        if it.get("asset_class") and it.get("asset_class") != ASSET_CLASS:
            continue
        sym = str(it.get("symbol") or "")
        if not sym:
            continue
        raw_qty = str(it.get("qty") or "0").strip()
        signed_qty = float(raw_qty)
        if signed_qty == 0.0:
            continue
        side = str(it.get("side") or ("long" if signed_qty > 0.0 else "short")).lower()
        if side == "short" and signed_qty > 0.0:
            signed_qty = -signed_qty
        abs_text = raw_qty.lstrip("-")
        avg_entry = float(it.get("avg_entry_price") or it.get("avg_price") or 0.0)
        upnl = float(it.get("unrealized_pnl") or 0.0)
        out[sym] = PositionInfo(sym, signed_qty, abs_text, side, avg_entry, upnl)
    return out


def parse_iso_ts(raw: str | None) -> float:
    if not raw:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return dt.timestamp()
    except Exception:
        return 0.0


def evaluate_risk_state(state: BotState, equity: float, now_utc: datetime) -> tuple[float, str]:
    """Update daily/peak trackers and return (risk_scale, status_note)."""
    day_key = fx_trading_day_key(now_utc)
    if state.day_key != day_key or state.day_open_equity <= 0.0:
        state.day_key = day_key
        state.day_open_equity = equity
        state.daily_halted = False
    if state.peak_equity <= 0.0 or equity > state.peak_equity:
        state.peak_equity = equity

    day_ret = (equity - state.day_open_equity) / state.day_open_equity
    dd = (equity - state.peak_equity) / state.peak_equity

    if now_utc.timestamp() < state.dd_halt_until:
        return 0.0, f"dd_halt(dd={dd:.4f})"
    if dd <= DRAWDOWN_HALT_FRAC:
        state.dd_halt_until = now_utc.timestamp() + 24 * 3600
        return 0.0, f"dd_halt_triggered(dd={dd:.4f})"
    if state.daily_halted or day_ret <= DAILY_LOSS_STOP_FRAC:
        state.daily_halted = True
        return 0.0, f"daily_loss_stop(day_ret={day_ret:.4f})"

    scale = 1.0
    note = f"normal(day={day_ret:+.4f},dd={dd:+.4f})"
    if day_ret >= DAILY_PROFIT_LOCK_FRAC:
        scale *= 0.5
        note = f"profit_lock(day={day_ret:+.4f})"
    if dd <= DRAWDOWN_BRAKE_FRAC:
        scale *= 0.5
        note += f"+dd_brake({dd:+.4f})"
    return scale, note


def log_line(msg: str, stderr: bool = False) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stream = sys.stderr if stderr else sys.stdout
    print(f"[{ts}] {msg}", file=stream, flush=True)


def run_step(state: BotState, now_utc: datetime | None = None) -> None:
    now_utc = now_utc or datetime.now(timezone.utc)
    now_ts = now_utc.timestamp()

    refresh_instruments(state)
    account = api_json(state.base_url, state.api_key, "/v1/account")
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0.0:
        raise RuntimeError(f"Non-positive equity: {equity}")

    fx_swap_total = float(account.get("fx_swap_total") or 0.0)
    if abs(fx_swap_total - state.last_fx_swap_total) > 1e-6:
        log_line(f"swap_update delta={fx_swap_total - state.last_fx_swap_total:+.4f} total={fx_swap_total:+.4f}")
        state.last_fx_swap_total = fx_swap_total

    fx_in_session = True
    for dom in account.get("domains") or []:
        if dom.get("domain") == "fx":
            fx_in_session = bool(dom.get("in_session", True))
            break

    pos_doc = api_json(state.base_url, state.api_key, "/v1/positions")
    positions = parse_positions(pos_doc)

    # Clear entry timers for closed positions
    for sym in list(state.entry_at.keys()):
        if sym not in positions:
            state.entry_at.pop(sym, None)
            state.entry_price.pop(sym, None)

    can_trade_sched, sched_reason, pre_close_flatten = check_fx_session(now_utc)
    risk_scale, risk_note = evaluate_risk_state(state, equity, now_utc)
    if pre_close_flatten:
        risk_scale = 0.0

    # Gentle min_fills guard on Thu Dec 31 or Mon Jan 4 if fills are still sparse
    ny = to_ny(now_utc)
    entry_z = ENTRY_Z_BASE
    if ny.date().isoformat() in ("2026-12-31", "2027-01-04") and state.filled_orders < MIN_FILLS_TARGET:
        entry_z = ENTRY_Z_RELAXED

    tickers = fetch_kraken_tickers(state.symbols)
    allowed_symbols = {
        s
        for s in state.symbols
        if s in state.instruments
        and state.instruments[s].asset_class == ASSET_CLASS
        and state.instruments[s].status == "active"
    }

    signals: dict[str, SignalSnapshot] = {}
    for sym in state.symbols:
        quote = tickers.get(sym)
        if not quote:
            continue
        bid, ask = quote
        closes_5m = get_cached_ohlc(state, sym, 5, ttl_sec=180.0)
        closes_1h = get_cached_ohlc(state, sym, 60, ttl_sec=900.0)
        pos = positions.get(sym)
        cur_side = 0 if not pos else (1 if pos.qty > 0.0 else -1)
        sig = compute_fx_signal(sym, bid, ask, closes_5m, closes_1h, entry_z=entry_z, current_side=cur_side)

        # Pair-level hard stop & max-hold timeout
        if pos is not None:
            ep = state.entry_price.get(sym) or pos.avg_entry
            if ep > 0.0:
                pair_ret = (sig.mid / ep - 1.0) * (1.0 if pos.qty > 0.0 else -1.0)
                if pair_ret <= -PAIR_STOP_LOSS_FRAC:
                    sig.direction = 0
                    sig.reason = f"hard_stop({pair_ret:+.4f})"
            if now_ts - state.entry_at.get(sym, now_ts) >= MAX_HOLD_SEC:
                sig.direction = 0
                sig.reason = "max_hold_exit"

        # If venue flagged close_only, never open or add
        spec = state.instruments.get(sym)
        if spec and spec.close_only and cur_side == 0:
            sig.direction = 0
            sig.exit_only = True
            sig.reason = "close_only_venue"

        signals[sym] = sig

    sig_summary = " | ".join(
        f"{s.split('.')[0]} z={sg.z_4h:+.2f} sp={sg.spread_bps:.1f}bp vr={sg.vol_ratio:.2f} dir={sg.direction}({sg.reason})"
        for s, sg in signals.items()
    )
    log_line(
        f"tick eq={equity:.2f} pos={len(positions)} fills={state.filled_orders} "
        f"sched={sched_reason} fx_sess={fx_in_session} risk={risk_note} | {sig_summary}"
    )

    state.save_persisted()

    if not can_trade_sched or not fx_in_session:
        return
    if now_ts < state.next_open_backoff_until:
        return

    targets = build_target_notionals(signals, equity, risk_scale)
    # Also ensure any unexpected non-listed open FX position gets flattened on pre-close/risk halt
    for sym, pos in positions.items():
        if sym not in targets and (risk_scale == 0.0 or pre_close_flatten):
            targets[sym] = 0.0

    for sym, target_usd in targets.items():
        sig = signals.get(sym)
        spec = state.instruments.get(sym)
        if not sig or not spec or sym not in allowed_symbols:
            continue
        pos = positions.get(sym)
        uv = unit_value_usd(sym, sig.mid)
        cur_usd = (pos.qty * uv) if pos else 0.0
        delta_usd = target_usd - cur_usd

        closing_full = pos is not None and target_usd == 0.0
        if not closing_full and abs(delta_usd) < equity * REBALANCE_BAND_FRAC:
            continue

        # Respect per-symbol cooldown except for urgent exits / risk halts
        last_t = state.last_order_at.get(sym, 0.0)
        if not (closing_full and (risk_scale == 0.0 or sig.reason.startswith(("stop_", "hard_stop", "vol_shock")))):
            if now_ts - last_t < ORDER_COOLDOWN_SEC:
                continue

        # Block opening/adding when signal says exit_only
        if (pos is None or (cur_usd * delta_usd > 0.0)) and (sig.exit_only or spec.close_only):
            continue

        # Cap single non-closing order strictly at MAX_POS_FRAC (<= 0.18 < 0.25 venue limit)
        if not closing_full and (pos is None or cur_usd * delta_usd > 0.0):
            max_order_usd = equity * MAX_POS_FRAC
            if abs(delta_usd) > max_order_usd:
                delta_usd = math.copysign(max_order_usd, delta_usd)

        # Prevent flipping directly through zero in one order (close first, reopen next cycle)
        if pos is not None and cur_usd != 0.0 and (cur_usd * target_usd < 0.0):
            closing_full = True
            delta_usd = -cur_usd

        side = "buy" if delta_usd > 0.0 else "sell"
        if closing_full and pos is not None:
            qty_str = pos.qty_text
            order_side = "sell" if pos.qty > 0.0 else "buy"
            side = order_side
        else:
            raw_qty = abs(delta_usd) / uv
            qty_str = format_qty_step(raw_qty, spec.qty_increment)
            if float(qty_str) < spec.min_qty:
                continue

        state.seq += 1
        cid = f"mf1.{state.commit8}.{state.seq}"
        order_req: dict[str, Any] = {
            "client_order_id": cid,
            "symbol": sym,
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "market",
            "qty": qty_str,
            "time_in_force": TIME_IN_FORCE,
        }
        if closing_full:
            order_req["position_effect"] = "close"

        assert_order_safe(order_req, allowed_symbols, state.commit8)

        if state.dry_run:
            log_line(f"DRY_RUN order {side} {qty_str} {sym} reason={sig.reason} cid={cid}")
            state.last_order_at[sym] = now_ts
            continue

        try:
            accepted = api_json(state.base_url, state.api_key, "/v1/orders", payload=order_req)
        except ApiError as exc:
            if exc.code == "session_closed":
                nxt = parse_iso_ts(exc.details.get("next_open"))
                state.next_open_backoff_until = max(now_ts + 120.0, nxt + 10.0 if nxt > now_ts else 0.0)
                log_line(f"session_closed on {sym}; backing off until {exc.details.get('next_open')}", stderr=True)
                state.save_persisted()
                return
            if exc.status in (429, 503):
                wait_s = max(5.0, exc.retry_after or 10.0)
                state.next_open_backoff_until = max(state.next_open_backoff_until, now_ts + wait_s)
                log_line(f"rate_limit/503 on {sym}; backing off {wait_s:.1f}s", stderr=True)
                return
            log_line(f"order_refused {sym} {side} {qty_str}: {exc}", stderr=True)
            continue

        order_obj = accepted.get("order") if isinstance(accepted.get("order"), dict) else {}
        filled_qty = float(order_obj.get("filled_qty") or 0.0)
        status = str(order_obj.get("status") or "accepted")
        state.orders_accepted += 1
        state.last_order_at[sym] = now_ts
        if filled_qty > 0.0 or status in ("filled", "partially_filled"):
            state.filled_orders += 1
            if not closing_full and sym not in state.entry_at:
                state.entry_at[sym] = now_ts
                state.entry_price[sym] = sig.mid
        if closing_full and filled_qty > 0.0:
            state.entry_at.pop(sym, None)
            state.entry_price.pop(sym, None)
        state.save_persisted()
        log_line(
            f"ORDER {side.upper()} {qty_str} {sym} cid={cid} status={status} "
            f"filled={order_obj.get('filled_qty')} reason={sig.reason}"
        )


def load_api_key() -> str:
    direct = os.environ.get("CT_API_KEY", "").strip()
    if direct:
        return direct
    sec_file = os.environ.get("PREDICTED_SECRETS_FILE", "").strip()
    if sec_file:
        doc = json.loads(Path(sec_file).read_text(encoding="utf-8"))
        val = str(doc.get("api_key") or "").strip()
        if val:
            return val
    raise RuntimeError("Missing CT_API_KEY (or PREDICTED_SECRETS_FILE)")


def main() -> int:
    base_url = (
        os.environ.get("PREDICTED_API_URL", "").strip()
        or os.environ.get("CT_API_URL", "").strip()
        or "https://api.predicted.gg"
    )
    api_key = load_api_key()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not COMMIT8_RE.match(commit8):
        raise RuntimeError("RACE_COMMIT8 must be exactly 8 hex characters")
    raw_syms = os.environ.get("TRADE_SYMBOLS", ",".join(DEFAULT_SYMBOLS))
    symbols = [s.strip() for s in raw_syms.split(",") if s.strip()]
    for sym in symbols:
        if not KRAKEN_FX_RE.match(sym):
            raise RuntimeError(f"Only Kraken FX symbols allowed, got: {sym}")
        unit_value_usd(sym, 1.0)

    poll_sec = max(15, int(os.environ.get("POLL_INTERVAL_SEC", "60")))
    dry_run = os.environ.get("DRY_RUN", "") == "1"
    run_once = os.environ.get("ONCE", "") == "1"
    state_file = Path(os.environ.get("STATE_FILE", "bot_state.json")).resolve()

    state = BotState(
        base_url=base_url,
        api_key=api_key,
        commit8=commit8,
        symbols=symbols,
        state_file=state_file,
        dry_run=dry_run,
        poll_sec=poll_sec,
        seq=int(time.time()),
    )
    state.load_persisted()
    log_line(
        f"Starting FXCarryGuard (symbols={','.join(symbols)}, commit8={commit8}, "
        f"poll={poll_sec}s, dry_run={dry_run}, state={state_file.name})"
    )

    while True:
        try:
            run_step(state)
        except (ApiError, URLError, OSError, RuntimeError, ValueError) as exc:
            log_line(f"cycle_error: {exc}", stderr=True)
        except Exception as exc:
            log_line(f"unexpected_error: {type(exc).__name__}: {exc}", stderr=True)
        if run_once:
            break
        time.sleep(poll_sec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
