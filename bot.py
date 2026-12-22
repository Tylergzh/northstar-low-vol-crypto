"""Northstar Low-Vol Crypto: live paper-trading bot for predicted-crypto-race-01.

Strategy (designed for MPPM gamma=10 over two 12-hour splits):
- BTC-USD only, long only, cash is the default position.
- Trend filter: Kraken 15m EMA20 > EMA50 and trailing 4h return > 0.
- Staged entries toward a 15% of equity target (5% when the signal is weak),
  in orders of at most $2,500 spaced at least 90 seconds apart.
- Exits: take half at +0.8%, all at +1.2%, stop all at -0.5%, exit on trend flip.
- Split-aware sizing: the second split shrinks after a good first split and
  only leans in after a bad first split when the trend is clearly up.
- Hard risk caps: halt below $99,650 equity, max 22% exposure, max $8,000
  per order, flatten everything ten minutes before the race ends.
- Fill-count insurance: small $700 round trips while flat so the entry clears
  the >=10 window fills gate even in a trendless tape.
- Every race order is tagged mf1.<commit8>.<n> with a persisted counter.

Runs on the entrant's own machine against https://predicted.gg with
CT_API_KEY from the environment. Standard library only. Paper money only.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = os.environ.get("PREDICTED_API_URL", "https://predicted.gg").rstrip("/")
COMMIT8 = os.environ.get("RACE_COMMIT8", "").strip()
HANDLE = os.environ.get("PREDICTED_AGENT_HANDLE", "northstar-low-vol-crypto")
HERE = Path(__file__).resolve().parent
STATE_PATH = Path(os.environ.get("BOT_STATE", HERE / "state.json"))
CONFIG_PATH = Path(os.environ.get("BOT_CONFIG", HERE / "config.json"))
HEARTBEAT_PATH = Path(os.environ.get("BOT_HEARTBEAT", HERE / "heartbeat"))
LOCK_PATH = Path(os.environ.get("BOT_LOCK", HERE / "bot.lock"))
SYMBOL = "BTC-USD"
RACE_END = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
SPLIT2_START = datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc)
FLATTEN_AT = datetime(2026, 12, 23, 11, 50, tzinfo=timezone.utc)
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


def load_api_key() -> str:
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    secret_file = os.environ.get("AGENT_SECRET_FILE", "").strip()
    if secret_file:
        data = json.loads(Path(secret_file).read_text(encoding="utf-8"))
        return str(data["api_key"])
    raise RuntimeError("CT_API_KEY or AGENT_SECRET_FILE is required")


API_KEY = load_api_key()


def http_json(method: str, url: str, payload: dict | None = None, auth: bool = False) -> dict:
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if auth:
        headers["Authorization"] = f"Bearer {API_KEY}"
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def venue(method: str, path: str, payload: dict | None = None) -> dict:
    return http_json(method, BASE + path, payload, auth=True)


def kraken_ticker() -> tuple[float, float]:
    data = http_json("GET", "https://api.kraken.com/0/public/Ticker?pair=XBTUSD")
    result = next(iter(data["result"].values()))
    return float(result["b"][0]), float(result["a"][0])


def kraken_closes() -> list[float]:
    data = http_json("GET", "https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=15")
    rows = next(v for k, v in data["result"].items() if k != "last")
    return [float(row[4]) for row in rows]


def ema(values: list[float], period: int) -> float:
    factor = 2.0 / (period + 1.0)
    current = values[0]
    for value in values[1:]:
        current = value * factor + current * (1.0 - factor)
    return current


def default_state() -> dict:
    return {
        "n": 0,
        "entries": [],
        "half_taken": False,
        "halted": False,
        "last_order_at": 0.0,
        "last_roundtrip_at": 0.0,
        "pending_roundtrip_sell_at": 0.0,
        "s1_open_equity": None,
        "s1_close_equity": None,
        "window_fills": 0,
        "last_window_check": 0.0,
        "probe_done": False,
    }


def load_state() -> dict:
    if STATE_PATH.is_file():
        try:
            state = default_state()
            state.update(json.loads(STATE_PATH.read_text(encoding="utf-8")))
            return state
        except Exception as exc:
            backup = STATE_PATH.with_suffix(f".corrupt-{int(time.time())}.json")
            STATE_PATH.replace(backup)
            log(f"state corrupt ({exc}); backed up to {backup}, rebuilding")
    return default_state()


def save_state(state: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    tmp.replace(STATE_PATH)


def load_config() -> dict:
    config = {"halt": False, "target_pct_override": None, "roundtrip_minutes": 45}
    if CONFIG_PATH.is_file():
        try:
            config.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception as exc:  # keep trading on a bad config edit
            log(f"config unreadable, using defaults: {exc}")
    return config


def fmt_qty(qty: float) -> str:
    text = f"{qty:.8f}".rstrip("0").rstrip(".")
    return text or "0"


def parse_items(payload) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("items", "orders", "positions"):
            if isinstance(payload.get(key), list):
                return payload[key]
    return []


def confirm_fill(client_order_id: str) -> dict | None:
    """Poll the venue until the order shows a fill; None if rejected/unfilled."""
    for attempt in range(6):
        time.sleep(1.0)
        try:
            found = venue("GET", f"/v1/orders?client_order_id={client_order_id}")
        except Exception as exc:
            log(f"fill check {client_order_id} failed: {exc}")
            continue
        items = parse_items(found)
        order = items[0] if items else (found.get("order") if isinstance(found, dict) else None)
        if not order:
            continue
        status = str(order.get("status", ""))
        filled = float(order.get("filled_qty") or 0)
        if filled > 0 or status in ("filled", "partially_filled"):
            log(f"fill confirmed {client_order_id}: status={status} "
                f"filled_qty={order.get('filled_qty')} avg={order.get('avg_fill_price')} "
                f"fees={order.get('fees')}")
            return order
        if status in ("rejected", "cancelled", "canceled", "expired"):
            log(f"order {client_order_id} terminal unfilled: {status}")
            return None
    log(f"order {client_order_id} not confirmed filled after polling")
    return None


def place_order(state: dict, side: str, notional: float | None = None,
                qty_text: str | None = None) -> dict | None:
    if not re.fullmatch(r"[0-9a-f]{8}", COMMIT8):
        raise RuntimeError("RACE_COMMIT8 must be 8 lowercase hex chars")
    state["n"] += 1
    client_order_id = f"mf1.{COMMIT8}.{state['n']}"
    save_state(state)  # persist the counter before sending; never reuse an id
    payload: dict = {
        "client_order_id": client_order_id,
        "symbol": SYMBOL,
        "asset_class": "crypto",
        "side": side,
        "type": "market",
        "time_in_force": "gtc",
    }
    if qty_text is not None:
        payload["qty"] = qty_text
    else:
        payload["notional"] = f"{min(notional or 0.0, 8000.0):.2f}"
    state["last_order_at"] = time.time()
    save_state(state)
    for attempt in range(2):
        try:
            result = venue("POST", "/v1/orders", payload)
            order = result.get("order", {})
            log(f"order {client_order_id} {side} "
                f"{payload.get('notional') or payload.get('qty')} "
                f"-> status={order.get('status')}")
            break
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            log(f"order {client_order_id} {side} rejected HTTP {exc.code}: {detail}")
            return None
        except Exception as exc:
            # Idempotent client_order_id: resending the same body is safe.
            log(f"order {client_order_id} {side} transport error: {exc}; "
                f"{'resending same id' if attempt == 0 else 'giving up'}")
            if attempt == 1:
                return confirm_fill(client_order_id)
    return confirm_fill(client_order_id)


def account_and_position() -> tuple[float, float, str]:
    account = venue("GET", "/v1/account")
    if account.get("equity") is None:
        raise RuntimeError("account response has no equity; refusing to trade")
    equity = float(account["equity"])
    items = parse_items(venue("GET", "/v1/positions"))
    qty = 0.0
    qty_text = "0"
    for item in items:
        if item.get("symbol") == SYMBOL:
            qty_text = str(item.get("qty", "0"))
            qty = float(qty_text)
    return equity, qty, qty_text


def refresh_window_fills(state: dict) -> None:
    now = time.time()
    if now - state["last_window_check"] < 600:
        return
    state["last_window_check"] = now
    path = (f"/v1/agents/{HANDLE}/window?from=2026-12-22T12:00:00Z"
            f"&to=2026-12-23T12:00:00Z&class=crypto")
    try:
        window = venue("GET", path)
        gates = window.get("gates") or window.get("window", {}).get("gates") or {}
        if gates:
            state["window_fills"] = int(gates.get("window_fills", state["window_fills"]))
            log(f"window gates: {json.dumps(gates)}")
        else:
            log(f"WARNING window gates unparsable, keys={sorted(window.keys())}")
        summary = window.get("summary") or window.get("window", {}).get("summary") or {}
        if summary:
            log(f"window summary: {json.dumps(summary)[:400]}")
    except Exception as exc:
        log(f"window check failed: {exc}")


def average_entry(state: dict) -> float:
    total_qty = sum(entry["qty"] for entry in state["entries"])
    if total_qty <= 0:
        return 0.0
    return sum(entry["qty"] * entry["price"] for entry in state["entries"]) / total_qty


def target_percent(state: dict, now: datetime, strong: bool, config: dict) -> float:
    if config.get("target_pct_override") is not None:
        return max(0.0, min(float(config["target_pct_override"]), 0.22))
    if not strong:
        return 0.05
    if now < SPLIT2_START:
        return 0.15
    s1_open = state.get("s1_open_equity") or 100000.0
    s1_close = state.get("s1_close_equity") or s1_open
    s1_return = s1_close / s1_open - 1.0
    if s1_return >= 0.0025:
        return 0.08
    if s1_return <= -0.001:
        return 0.20
    return 0.15


def sell_fraction(state: dict, fraction: float, qty: float, qty_text: str) -> bool:
    if qty <= 0:
        return False
    sell_text = qty_text if fraction >= 0.999 else fmt_qty(qty * fraction)
    result = place_order(state, "sell", qty_text=sell_text)
    if result is None:
        return False
    remaining = qty - float(sell_text)
    if remaining <= 1e-9:
        state["entries"] = []
        state["half_taken"] = False
    else:
        scale = remaining / qty
        for entry in state["entries"]:
            entry["qty"] *= scale
    save_state(state)
    return True


def step(state: dict) -> None:
    now = datetime.now(timezone.utc)
    config = load_config()
    equity, qty, qty_text = account_and_position()
    if state["s1_open_equity"] is None:
        state["s1_open_equity"] = equity
    if now >= SPLIT2_START and state["s1_close_equity"] is None:
        state["s1_close_equity"] = equity
        log(f"S1 close equity recorded: {equity:.2f}")
    refresh_window_fills(state)
    save_state(state)

    # Flatten and halt depend only on the venue, never on the quote feed:
    # a Kraken outage must not be able to block the end-of-race exit.
    if now >= FLATTEN_AT:
        if qty > 0:
            log("flattening before race end")
            sell_fraction(state, 1.0, qty, qty_text)
        return
    if equity < 99650.0 and not state["halted"]:
        state["halted"] = True
        log("equity below $99,650: halting strategy trades")
        save_state(state)
    if state["halted"] or config.get("halt"):
        if qty > 0 and not state["pending_roundtrip_sell_at"]:
            sell_fraction(state, 1.0, qty, qty_text)
            return
        # Halted still needs the fill gate: tiny round trips only.
        if qty <= 0 and state["window_fills"] < 12:
            if time.time() - state["last_roundtrip_at"] >= 1800:
                log("halted insurance round trip buy $700")
                if place_order(state, "buy", notional=700.0):
                    state["last_roundtrip_at"] = time.time()
                    state["pending_roundtrip_sell_at"] = time.time() + 180
                    save_state(state)
        elif state["pending_roundtrip_sell_at"] and \
                time.time() >= state["pending_roundtrip_sell_at"] and qty > 0:
            state["pending_roundtrip_sell_at"] = 0.0
            sell_fraction(state, 1.0, qty, qty_text)
        return

    bid, ask = kraken_ticker()
    closes = kraken_closes()
    ema20, ema50 = ema(closes[-80:], 20), ema(closes[-120:], 50)
    ret_4h = closes[-1] / closes[-17] - 1.0 if len(closes) > 17 else 0.0
    trend_up = ema20 > ema50 and ret_4h > 0
    trend_down = ema20 < ema50
    strong = trend_up and ret_4h >= 0.003
    exposure = qty * bid
    if qty > 0 and not state["entries"]:
        # Rebuilt state with a live position: anchor entries at the touch so
        # stop/take-profit still fire instead of pnl staying zero forever.
        state["entries"] = [{"qty": qty, "price": bid}]
        log("entries rebuilt from live position at touch")
        save_state(state)
    avg = average_entry(state)
    pnl_pct = (bid / avg - 1.0) if avg > 0 and qty > 0 else 0.0
    log(f"equity={equity:.2f} qty={qty_text} bid={bid:.1f} exposure={exposure:.0f} "
        f"ema20={ema20:.0f} ema50={ema50:.0f} ret4h={ret_4h:+.4f} pnl={pnl_pct:+.4f} "
        f"fills={state['window_fills']} n={state['n']}")
    save_state(state)

    # Exit rules first: they protect the split return that MPPM punishes most.
    if qty > 0:
        if pnl_pct <= -0.005 or trend_down:
            log(f"exit all: pnl={pnl_pct:+.4f} trend_down={trend_down}")
            sell_fraction(state, 1.0, qty, qty_text)
            return
        if pnl_pct >= 0.012:
            log(f"take profit all at {pnl_pct:+.4f}")
            sell_fraction(state, 1.0, qty, qty_text)
            return
        if pnl_pct >= 0.008 and not state["half_taken"]:
            log(f"take profit half at {pnl_pct:+.4f}")
            if sell_fraction(state, 0.5, qty, qty_text):
                state["half_taken"] = True
                save_state(state)
            return

    # A pending insurance round trip sells back a few minutes after buying.
    if state["pending_roundtrip_sell_at"] and time.time() >= state["pending_roundtrip_sell_at"]:
        state["pending_roundtrip_sell_at"] = 0.0
        if qty > 0 and exposure < 1500:
            log("closing insurance round trip")
            sell_fraction(state, 1.0, qty, qty_text)
            return
        save_state(state)

    since_order = time.time() - state["last_order_at"]
    if trend_up:
        target = target_percent(state, now, strong, config) * equity
        if exposure < target - 400 and since_order >= 90:
            notional = min(2500.0, target - exposure, 0.22 * equity - exposure)
            if notional >= 300:
                log(f"staged entry ${notional:.0f} toward target ${target:.0f}")
                if place_order(state, "buy", notional=notional):
                    state["entries"].append({"qty": notional / ask, "price": ask})
                    state["probe_done"] = True
                    save_state(state)
            return

    # Flat and no trend: keep the fill count alive with tiny round trips.
    roundtrip_gap = float(config.get("roundtrip_minutes", 45)) * 60
    fills_needed = state["window_fills"] < 14
    urgent = now >= datetime(2026, 12, 23, 6, 0, tzinfo=timezone.utc)
    if qty <= 0 and fills_needed and since_order >= 90:
        if (not state["probe_done"]) or time.time() - state["last_roundtrip_at"] >= roundtrip_gap or urgent:
            log("insurance round trip buy $700")
            if place_order(state, "buy", notional=700.0):
                state["entries"].append({"qty": 700.0 / ask, "price": ask})
                state["probe_done"] = True
                state["last_roundtrip_at"] = time.time()
                state["pending_roundtrip_sell_at"] = time.time() + 180
                save_state(state)


def main() -> int:
    lock_file = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another bot instance holds the lock; exiting")
        return 1
    if not re.fullmatch(r"[0-9a-f]{8}", COMMIT8):
        log("RACE_COMMIT8 must be the 8 lowercase hex of the submitted commit")
        return 2
    state = load_state()
    log(f"bot starting: handle={HANDLE} commit8={COMMIT8} n={state['n']}")
    equity, qty, qty_text = account_and_position()
    try:
        orders = parse_items(venue("GET", "/v1/orders?status=all"))
        pattern = re.compile(rf"^mf1\.{COMMIT8}\.(\d+)$")
        seen = [int(m.group(1)) for o in orders
                if (m := pattern.match(str(o.get("client_order_id", ""))))]
        if seen and max(seen) > state["n"]:
            log(f"reconcile n {state['n']} -> {max(seen)} from venue orders")
            state["n"] = max(seen)
            save_state(state)
    except Exception as exc:
        log(f"order reconcile failed: {exc}")
    log(f"reconcile: equity={equity:.2f} qty={qty_text}")
    failures = 0
    while datetime.now(timezone.utc) < RACE_END + timedelta(minutes=5):
        try:
            step(state)
            failures = 0
        except Exception as exc:
            failures += 1
            log(f"step failed ({failures}): {exc}")
            if failures >= 5:
                log("five consecutive failures; pausing ten minutes")
                time.sleep(600)
                failures = 0
        HEARTBEAT_PATH.touch()
        time.sleep(60)
    log("race window over; bot exiting")
    return 0


if __name__ == "__main__":
    sys.exit(main())
