"""Quiet Tide, a long-only predicted.gg paper FX entry. All times are UTC."""

import argparse
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import http.client
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Callable
from urllib.parse import urlsplit


HOST = "api.predicted.gg"
PAIRS = tuple(pair + ".MASSIVE_FX" for pair in ("EUR-USD", "GBP-USD", "AUD-USD", "EUR-GBP"))
LOT = Decimal("1000")
MIN_FRACTION = Decimal("0.70")
TOPUP_WINDOW = timedelta(hours=6)
MAX_TOPUPS = 2
BRAKE = Decimal("99500")


def utc(iso):
    return datetime.fromisoformat(iso + "+00:00")


def now():
    return datetime.now(timezone.utc)


BATCHES = {
    "batch1": utc("2026-12-30T04:00:00"),
    "batch2": utc("2026-12-31T14:00:00"),
    "batch3": utc("2027-01-04T15:00:00"),
}
CLOSED = utc("2026-12-31T22:00:00")
REOPEN = utc("2027-01-03T22:00:00")
NO_BUYS = utc("2027-01-04T18:00:00")
FLATTEN = utc("2027-01-04T20:00:00")
STOP_SELLS = utc("2027-01-04T21:45:00")
EXIT = utc("2027-01-04T22:20:00")


def market_open(at):
    minute = at.hour * 60 + at.minute
    return not (CLOSED <= at < REOPEN or 21 * 60 + 55 <= minute < 22 * 60 + 15)


def can_send(side, at, deadline=None):
    cutoff = NO_BUYS if side == "buy" else STOP_SELLS
    return market_open(at) and at < cutoff and (deadline is None or at < deadline)


def fresh_state():
    return {
        "seq": int(time.time()), "completed_batches": [], "attempted": {},
        "braked": False, "us_bought": False, "sold_flat": False,
        "cooldowns": {}, "topups": {}, "refused": {}, "uncertain": {},
    }


def load_state(path):
    try:
        with path.open(encoding="utf-8") as stream:
            return json.load(stream)
    except FileNotFoundError:
        return fresh_state()


def save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    )
    try:
        with temporary:
            json.dump(state, temporary, sort_keys=True)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary.name, path)
    finally:
        Path(temporary.name).unlink(missing_ok=True)


class PaperAPI:
    def __init__(self, key):
        url = urlsplit(os.environ.get("PREDICTED_API_URL", "https://" + HOST))
        if (url.scheme != "https" or url.hostname != HOST or url.username is not None
                or url.path not in ("", "/") or url.query or url.fragment):
            raise ValueError("Invalid paper endpoint")
        self.port = url.port or 443
        self.headers = {
            "User-Agent": "quiet-tide-paper-bot/1.0 (python)",
            "Accept": "application/json",
            "Authorization": "Bearer " + key,
        }

    def request(self, method, path, order=None):
        body = None if order is None else json.dumps(order)
        headers = self.headers.copy()
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection = http.client.HTTPSConnection(HOST, self.port, timeout=20)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            if not 200 <= response.status < 300:
                # A refusal is definitive even if its error body is truncated.
                return response.status, None
            return response.status, response.read()
        finally:
            connection.close()

    def get(self, path):
        for retry in range(5):
            try:
                status, data = self.request("GET", path)
            except (OSError, http.client.HTTPException):
                if retry == 4:
                    raise
                time.sleep(2 ** retry)
                continue
            if not 200 <= status < 300:
                raise RuntimeError(f"GET {path} HTTP {status}")
            return json.loads(data)

    def post_order(self, order):
        status, data = self.request("POST", "/v1/orders", order)
        if not 200 <= status < 300:
            return f"HTTP {status}"
        if data:
            reply = json.loads(data)
            if isinstance(reply, dict) and reply.get("status") in ("rejected", "refused"):
                return "rejected"
        return None


def read_positions(api):
    rows = api.get("/v1/positions")
    if isinstance(rows, dict):
        rows = rows["items"]
    positions = {}
    for row in rows:
        symbol = row["symbol"]
        if not (re.fullmatch(r"[A-Z]{3}-[A-Z]{3}\.MASSIVE_FX", symbol)
                and row.get("asset_class", "fx") == "fx"):
            raise ValueError("Unexpected asset in paper FX account")
        qty = row["qty"]
        if not isinstance(qty, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", qty):
            raise ValueError("Invalid long position quantity")
        if Decimal(qty) > 0:
            if symbol in positions:
                raise ValueError("Duplicate position")
            positions[symbol] = row
    return positions


@dataclass
class Execution:
    """Track attempts separately from decisions. A preview has no writer or sender."""

    commit: str | None
    poll: int
    actions: list
    save: Callable
    post: Callable | None
    clock: Callable

    def submit(self, state, symbol, amount, batch=None, topup=False):
        side = "buy" if batch else "sell"
        deadline = BATCHES[batch] + TOPUP_WINDOW if topup else None
        stamp = self.clock()
        if not can_send(side, stamp, deadline):
            self.actions.append("market or order window closed")
            return False

        before = deepcopy(state)
        label = batch or ("brake" if state["braked"] else "flatten")
        if topup:
            label += "-topup"
            counts = state["topups"].setdefault(batch, {})
            counts[symbol] = counts.get(symbol, 0) + 1
        elif batch:
            state["attempted"].setdefault(batch, []).append(symbol)
        if batch:
            until = stamp + timedelta(seconds=self.poll)
            state["cooldowns"][symbol] = until.isoformat()
        description = f"{label} {side} {symbol} {amount}"
        if self.post is None:
            self.actions.append("would " + description)
            return True

        order_id = f"mf1.{self.commit}.{state['seq']}"
        state["seq"] += 1
        order = {
            "client_order_id": order_id, "symbol": symbol, "asset_class": "fx",
            "side": side, "type": "market", "time_in_force": "gtc",
            "notional" if batch else "qty": amount,
        }
        # If interrupted, never reuse the ID or repeat the base order.
        state["uncertain"][order_id] = description
        self.save(state)
        # A slow disk write can cross a cutoff. Keep the sequence consumed,
        # but let an unsent symbol catch up after a temporary pause.
        if not can_send(side, self.clock(), deadline):
            before["seq"] = state["seq"]
            state.update(before)
            self.save(state)
            self.actions.append(f"{order_id} window closed before send")
            return False
        try:
            refusal = self.post(order)
        except (OSError, http.client.HTTPException, ValueError):
            self.actions.append(f"{order_id} {description} outcome unknown")
            return True

        del state["uncertain"][order_id]
        result = "accepted"
        if refusal:
            state["refused"][order_id] = {"order": description, "reason": refusal}
            result = f"refused {refusal}"
        self.actions.append(f"{order_id} {description} {result}")
        self.save(state)
        return True


def trade(execution, state, at, equity, positions):
    actions = execution.actions
    if not market_open(at):
        actions.append("market closed")
        return
    if equity < BRAKE and positions and not state["braked"]:
        state["braked"] = True
        actions.append("brake triggered")
        execution.save(state)
    if state["braked"] or at >= FLATTEN:
        state["sold_flat"] = not positions
        if at >= STOP_SELLS:
            actions.append("order window ended")
            return
        for symbol, row in positions.items():
            if not execution.submit(state, symbol, row["qty"]):
                break
        if not positions:
            actions.append("flat")
        return
    if at >= NO_BUYS:
        actions.append("buy cutoff")
        return

    due = [name for name, start in BATCHES.items() if start <= at]
    pending = [name for name in due if name not in state["completed_batches"]]
    for batch in pending:
        attempted = state["attempted"].setdefault(batch, [])
        for symbol in PAIRS:
            if symbol not in attempted and not execution.submit(state, symbol, str(LOT), batch):
                return
        state["completed_batches"].append(batch)
        execution.save(state)

    # Do not calculate shortfalls against the snapshot preceding a batch.
    if pending or not due:
        return
    batch = due[-1]
    if at >= BATCHES[batch] + TOPUP_WINDOW:
        return
    target = LOT * len(due)
    counts = state["topups"].get(batch, {})
    for symbol in PAIRS:
        until = state["cooldowns"].get(symbol)
        if until and at < datetime.fromisoformat(until):
            continue
        value = Decimal(positions.get(symbol, {}).get("market_value", "0"))
        if not value.is_finite() or value < 0:
            raise ValueError("Invalid long market value")
        if counts.get(symbol, 0) < MAX_TOPUPS and value < target * MIN_FRACTION:
            if not execution.submit(state, symbol, format(target - value, "f"), batch, topup=True):
                break


def cycle(api, path, commit, poll):
    actions = []
    equity = count = "?"
    try:
        state = load_state(path)
        equity = Decimal(api.get("/v1/account")["equity"])
        if not equity.is_finite():
            raise ValueError("Invalid equity")
        positions = read_positions(api)
        count = len(positions)
        at = now()
        if commit is None:
            execution = Execution(None, poll, actions, lambda _: None, None, lambda: at)
        else:
            execution = Execution(commit, poll, actions, lambda s: save_state(path, s),
                                  api.post_order, now)
        trade(execution, state, at, equity, positions)
        execution.save(state)
        return True
    except Exception as exc:
        # Never echo request headers, exception messages or raw API responses.
        actions.append(f"cycle error {type(exc).__name__}")
        return False
    finally:
        mode = "dry-run" if commit is None else "paper"
        print(f"{now():%Y-%m-%dT%H:%M:%SZ} {mode} equity={equity} positions={count} "
              f"actions={' | '.join(actions) or 'hold'}", flush=True)


def check_scenarios():
    """Exercise the order and restart paths with an in-memory journal and clock."""
    journal = {}
    orders = []
    start, second, third = BATCHES.values()
    tick = timedelta(minutes=10)
    held = {s: {"qty": "10.001200", "market_value": "1000"} for s in PAIRS}

    def checkpoint(state):
        journal.update(deepcopy(state))

    def record(order):
        tag = order["client_order_id"]
        assert tag == f"mf1.abcdef12.{journal['seq'] - 1}"
        assert tag in journal["uncertain"]
        assert order["asset_class"] == "fx" and order["symbol"] in PAIRS
        assert order["type"] == "market" and order["time_in_force"] == "gtc"
        orders.append(order)

    def simulate(state, at, positions, equity=100000, post=record):
        execution = Execution("abcdef12", 600, [], checkpoint, post, lambda: at)
        trade(execution, state, at, Decimal(equity), positions)

    state = fresh_state()
    simulate(state, start - tick, {})
    assert not orders
    for at in BATCHES.values():
        simulate(state, at, {})
    assert len(orders) == 12 and state["completed_batches"] == list(BATCHES)
    assert all(o["side"] == "buy" and o["notional"] == "1000" for o in orders)
    simulate(state, FLATTEN, held)
    assert len(orders) == 16 and len({o["client_order_id"] for o in orders}) == 16
    assert all(o["side"] == "sell" and o["qty"] == "10.001200" for o in orders[12:])
    simulate(state, FLATTEN + tick, {PAIRS[0]: held[PAIRS[0]]})
    simulate(state, FLATTEN + tick * 2, {})
    assert state["sold_flat"]
    simulate(state, STOP_SELLS, held)
    assert len(orders) == 17 and not state["sold_flat"]

    # Partial fills use the cumulative target and strict threshold, once per poll.
    orders.clear()
    state = fresh_state()
    simulate(state, second, held, equity=99500)
    assert len(orders) == 8
    partial = {s: {"qty": "5", "market_value": "1400"} for s in PAIRS}
    partial[PAIRS[0]]["market_value"] = "1399.75"
    for offset in (0, 1, 1, 2, 3):
        simulate(state, second + tick * offset, partial)
    assert [o["notional"] for o in orders[8:]] == ["600.25", "600.25"]
    assert state["topups"]["batch2"] == {PAIRS[0]: 2}
    simulate(state, second + TOPUP_WINDOW, {})
    assert len(orders) == 10

    # The holiday ends inside rollover. Missed batches remain eligible afterward.
    orders.clear()
    state = fresh_state()
    for at in (CLOSED, CLOSED + tick, REOPEN, REOPEN + tick):
        simulate(state, at, {})
    assert not orders
    simulate(state, REOPEN + timedelta(minutes=15), {})
    simulate(state, NO_BUYS, {})
    assert len(orders) == 8 and "batch3" not in state["completed_batches"]

    # Interrupt a batch, then resume from the last pre-send checkpoint.
    orders.clear()

    class SimulatedCrash(Exception):
        pass

    def interrupted(order):
        record(order)
        if len(orders) == 1:
            return "HTTP 422"
        if len(orders) == 2:
            raise TimeoutError
        raise SimulatedCrash

    try:
        simulate(fresh_state(), start, {}, post=interrupted)
    except SimulatedCrash:
        pass
    state = deepcopy(journal)
    assert not state["completed_batches"] and len(state["refused"]) == 1
    assert len(state["uncertain"]) == 2
    simulate(state, start + tick, {})
    assert [o["symbol"] for o in orders] == list(PAIRS)
    assert state["completed_batches"] == ["batch1"]

    orders.clear()
    simulate(state, second, held, equity=99499)
    assert journal["braked"] and all(o["side"] == "sell" for o in orders)
    simulate(state, second + tick, {})
    simulate(state, third, {})
    assert len(orders) == 4 and state["sold_flat"] and state["braked"]

    # A pause beginning during persistence must leave the pair eligible.
    orders.clear()
    state = fresh_state()
    pause = utc("2026-12-30T21:55:00")
    stamps = iter([pause - timedelta(seconds=1), pause])
    execution = Execution("abcdef12", 600, [], checkpoint, record, stamps.__next__)
    trade(execution, state, pause - tick, Decimal("100000"), {})
    assert not orders and not state["completed_batches"]
    simulate(state, pause + timedelta(minutes=20), {})
    assert len(orders) == 4


def self_test():
    buys = len(BATCHES) * len(PAIRS)
    planned = buys + len(PAIRS)
    assert len(set(PAIRS)) == 4 and all(s.endswith(".MASSIVE_FX") for s in PAIRS)
    assert tuple(BATCHES.values()) == (
        utc("2026-12-30T04:00:00"), utc("2026-12-31T14:00:00"), utc("2027-01-04T15:00:00")
    )
    assert TOPUP_WINDOW == timedelta(hours=6)
    assert (planned * 80 + 99) // 100 == 13
    assert all(can_send("buy", start) for start in BATCHES.values())
    assert NO_BUYS < FLATTEN < STOP_SELLS < EXIT
    assert not market_open(CLOSED) and not market_open(REOPEN)
    assert market_open(REOPEN + timedelta(minutes=15))
    assert not can_send("buy", NO_BUYS) and not can_send("sell", STOP_SELLS)
    assert buys == 12 and LOT * buys == 12000 and planned == 16 and planned >= 10
    assert MAX_TOPUPS == 2 and LOT * MIN_FRACTION == 700 and BRAKE == 99500
    check_scenarios()
    print("Paper FX only, long market buys, UTC", ", ".join(PAIRS))
    for name, start in BATCHES.items():
        print(f"{name} {start.isoformat()} USD {LOT} per pair")
    print("Top up below 70% of cumulative target for 6h, at most twice per pair per batch.")
    print(f"Daily pause 21:55-22:15 UTC, holiday {CLOSED} to {REOPEN}.")
    print(f"Brake below {BRAKE}. Stop buys {NO_BUYS}. Sell {FLATTEN} to {STOP_SELLS}. Exit {EXIT}.")
    print(f"USD {LOT * buys} planned. {buys} buys + {len(PAIRS)} sells = {planned} planned fills "
          "(minimum 10), 100% orders tagged (minimum 80%), 0 non-FX. Bind excluded.")
    print("Self-test passed, including restart, cutoff, top-up, refusal and brake scenarios.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--self-test", action="store_true")
    modes.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    key = os.environ.get("CT_API_KEY")
    if not key:
        parser.error("CT_API_KEY required for account access")
    commit = None if args.dry_run else os.environ.get("RACE_COMMIT8", "")
    if commit is not None and not re.fullmatch(r"[0-9a-fA-F]{8}", commit):
        parser.error("RACE_COMMIT8 must be eight hex digits")
    try:
        api = PaperAPI(key)
        poll = max(60, int(os.environ.get("POLL_SEC", "600")))
    except ValueError:
        parser.error("Check the HTTPS paper endpoint and integer POLL_SEC")
    path = Path(os.environ.get("STATE_FILE", "bot-state.json"))
    if args.dry_run:
        return 0 if cycle(api, path, None, poll) else 1
    while now() < EXIT:
        cycle(api, path, commit, poll)
        remaining = (EXIT - now()).total_seconds()
        if remaining > 0:
            time.sleep(min(poll, remaining))
    return 0


if __name__ == "__main__":
    sys.exit(main())
