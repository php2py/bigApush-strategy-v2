"""09:40 shadow comparison using only completed one-minute bars."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import median

import requests

RECORDS = Path("data/scalp_records")
SHADOW = RECORDS / "confirm_shadow"


def evaluate_recovery(bars, opening):
    if opening <= 0 or len(bars) < 5 or bars[0][0] not in ("09:30", "09:31") or bars[-1][0] != "09:39":
        return None
    if len({row[0] for row in bars}) != len(bars) or any(
        int(right[0][-2:]) - int(left[0][-2:]) != 1 for left, right in zip(bars, bars[1:])
    ):
        return None
    if any(close <= 0 or vol <= 0 or amount <= 0 for _, close, vol, amount in bars):
        return None

    held = []
    volume = turnover = 0.0
    for _, close, vol, amount in bars:
        volume += vol
        turnover += amount
        held.append(close >= max(opening, turnover / (volume * 100)))
    if not all(held[-2:]):
        return False

    # Find the first reclaim in the final uninterrupted run above both anchors.
    last_weak = max((i for i, above in enumerate(held) if not above), default=-1)
    reclaim = last_weak + 1
    if last_weak < 0 or reclaim < 3:
        return False
    baseline_volume = median(row[2] for row in bars[reclaim - 3:reclaim])
    return bars[reclaim][2] >= 1.3 * baseline_volume


def _fetch_bars(code, day):
    secid = f"{1 if code.startswith('6') else 0}.{code}"
    params = {
        "secid": secid, "klt": 1, "fqt": 0, "lmt": 240,
        "end": day.replace("-", ""), "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57",
    }
    try:
        rsp = requests.get("https://push2his.eastmoney.com/api/qt/stock/kline/get", params=params, timeout=5)
        rsp.raise_for_status()
        bars = []
        for row in (rsp.json().get("data") or {}).get("klines", []):
            value = row.split(",")
            date, hm = value[0].split()
            if date == day and "09:30" <= hm < "09:40":
                bars.append((hm, float(value[2]), float(value[5]), float(value[6])))
        return sorted(bars)
    except (requests.RequestException, ValueError, TypeError, IndexError):
        return []


def _write(path, payload):
    from tempfile import NamedTemporaryFile

    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump(payload, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def _signal(stock):
    return {"code": stock["code"], "name": stock["name"],
            "push_price": float(stock.get("push_price") or stock.get("price") or 0)}


def record_shadow(day, official_picks, eligible):
    path = SHADOW / f"signal_{day}.json"
    if path.exists() or len(list(SHADOW.glob("signal_*.json"))) >= 15:
        return
    archive = json.loads((RECORDS / f"push_{day}_confirm.json").read_text(encoding="utf-8"))
    official = [_signal(stock) for stock in official_picks]
    if official != [_signal(stock) for stock in archive["stocks"]]:
        return
    # Compare trade-eligible names only. Include every eligible name in the official top 3.
    baseline = [_signal(stock) for stock in official_picks if not stock.get("watch_only")]
    batch = eligible[:9]
    by_code = {stock["code"]: stock for stock in batch}
    for stock in official_picks:
        if not stock.get("watch_only"):
            by_code.setdefault(stock["code"], stock)
    batch = list(by_code.values())

    with ThreadPoolExecutor(max_workers=4) as executor:
        bars_by_stock = list(executor.map(lambda stock: _fetch_bars(stock["code"], day), batch))
    checked = []
    shadow = []
    sectors = set()
    for stock, bars in zip(batch, bars_by_stock):
        signal = _signal(stock)
        verdict = evaluate_recovery(bars, float(stock.get("open_price") or 0))
        checked.append({**signal, "passed": verdict})
        sector = stock.get("sector")
        known_sector = sector and sector not in ("其他", "--", "综合")
        if verdict is True and len(shadow) < 3 and (not known_sector or sector not in sectors):
            shadow.append(signal)
            if known_sector:
                sectors.add(sector)

    _write(path, {
        "date": day, "snapshot_time": archive["time"], "minute_cutoff": "09:40",
        "official_push": official, "baseline": baseline, "shadow": shadow, "checked": checked,
        "removed": [x["code"] for x in baseline if x["code"] not in {y["code"] for y in shadow}],
        "added": [x["code"] for x in shadow if x["code"] not in {y["code"] for y in baseline}],
        "missing_minute_data": [x["code"] for x in checked if x["passed"] is None],
    })


def settle_shadow(day, quotes):
    from scalp_decision_engine import n
    from utils.trade_date_utils import get_trading_days

    paths = sorted(SHADOW.glob("signal_*.json"))
    if not paths or not quotes:
        return
    sessions = sorted(set(get_trading_days(paths[0].stem[7:], day)))
    previous = sessions[-2] if len(sessions) >= 2 and sessions[-1] == day else None
    for signal_day, horizons in [(day, {"same_close": "f2"}), (previous, {"next_open": "f17", "next_close": "f2"})]:
        if not signal_day:
            continue
        path = SHADOW / f"signal_{signal_day}.json"
        if not path.exists():
            continue
        record = json.loads(path.read_text(encoding="utf-8"))
        outcome_path = SHADOW / f"outcome_{signal_day}.json"
        result = json.loads(outcome_path.read_text(encoding="utf-8")) if outcome_path.exists() else {"signal_date": signal_day}
        for horizon, field in horizons.items():
            groups = {}
            for group in ("baseline", "shadow"):
                rows = []
                for item in record[group]:
                    quote = quotes.get(item["code"], {})
                    price = n(quote.get(field))
                    if price > 0 and n(quote.get("f5")) > 0 and item["push_price"] > 0:
                        change = round((price / item["push_price"] - 1) * 100, 4)
                    else:
                        change = None
                    rows.append({**item, "return_pct": change})
                returns = [row["return_pct"] for row in rows if row["return_pct"] is not None]
                groups[group] = {
                    "signals": len(rows), "observed": len(returns),
                    "win_rate_pct": round(100 * sum(ret > 0 for ret in returns) / len(returns), 2) if returns else None,
                    "average_return_pct": round(sum(returns) / len(returns), 4) if returns else None,
                    "stocks": rows,
                }
            result[horizon] = {"date": day, **groups}
        _write(outcome_path, result)
