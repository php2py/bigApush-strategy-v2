"""09:40 弱转强回收旁路影子实验单元测试"""
import json
import scalp_confirm_shadow as scs
from scalp_decision_engine import get_stage_pushed_stocks


def _make_bars(closes_and_vols):
    """构造 09:31 ~ 09:39 连续 1 分钟 K 线 (hm, close, vol_hands, amount_yuan)"""
    bars = []
    for idx, (close, vol) in enumerate(closes_and_vols, start=31):
        hm = f"09:{idx:02d}"
        amount = close * vol * 100.0
        bars.append((hm, close, vol, amount))
    return bars


def test_evaluate_recovery_passes_volume_reclaim():
    """开盘回踩后在 09:38 放量(>=1.3x中位数)收复开盘价与分时均价，并在 09:39 站稳"""
    opening = 10.00
    bars = _make_bars([
        (9.95, 100),  # 09:31 weak
        (9.90, 100),  # 09:32 weak
        (9.92, 110),  # 09:33 weak
        (9.94, 100),  # 09:34 weak
        (9.96, 100),  # 09:35 weak
        (9.95, 100),  # 09:36 weak
        (9.98, 100),  # 09:37 weak (last_weak)
        (10.12, 150), # 09:38 reclaim (>= 1.3 * 100)
        (10.18, 120), # 09:39 held
    ])
    assert scs.evaluate_recovery(bars, opening) is True


def test_evaluate_recovery_rejects_low_volume_or_failed_hold():
    """缩量收复或最后两根未站稳均应返回 False；缺失 09:39 返回 None"""
    opening = 10.00
    # 缩量收复 (110 < 1.3 * 100)
    low_vol = _make_bars([
        (9.95, 100), (9.90, 100), (9.92, 100), (9.94, 100),
        (9.96, 100), (9.95, 100), (9.98, 100),
        (10.12, 110), (10.18, 120),
    ])
    assert scs.evaluate_recovery(low_vol, opening) is False

    # 最后一根跌破开盘价
    failed_hold = _make_bars([
        (9.95, 100), (9.90, 100), (9.92, 100), (9.94, 100),
        (9.96, 100), (9.95, 100), (9.98, 100),
        (10.12, 150), (9.95, 120),
    ])
    assert scs.evaluate_recovery(failed_hold, opening) is False

    # 缺少 09:39
    assert scs.evaluate_recovery(low_vol[:-1], opening) is None


def test_record_and_settle_shadow_end_to_end(tmp_path, monkeypatch):
    """验证 record_shadow 与 settle_shadow 完整写入、行业排他与收益结算"""
    records_dir = tmp_path / "scalp_records"
    shadow_dir = records_dir / "confirm_shadow"
    records_dir.mkdir(parents=True)
    monkeypatch.setattr(scs, "RECORDS", records_dir)
    monkeypatch.setattr(scs, "SHADOW", shadow_dir)

    day = "2026-12-03"
    next_day = "2026-12-04"
    official_picks = [
        {"code": "600001", "name": "龙头A", "push_price": 10.20, "open_price": 10.00, "sector": "半导体", "watch_only": False},
        {"code": "000002", "name": "观察B", "push_price": 8.50, "open_price": 8.50, "sector": "军工", "watch_only": True},
    ]
    eligible = [
        {"code": "600001", "name": "龙头A", "push_price": 10.20, "open_price": 10.00, "sector": "半导体"},
        {"code": "600003", "name": "同板C", "push_price": 12.00, "open_price": 11.80, "sector": "半导体"},
        {"code": "000004", "name": "反转D", "push_price": 20.00, "open_price": 19.60, "sector": "低空经济"},
    ]
    (records_dir / f"push_{day}_confirm.json").write_text(
        json.dumps({"date": day, "time": "09:40:05", "stocks": official_picks}, ensure_ascii=False),
        encoding="utf-8",
    )

    good_bars = _make_bars([
        (9.95, 100), (9.90, 100), (9.92, 100), (9.94, 100),
        (9.96, 100), (9.95, 100), (9.98, 100), (10.12, 160), (10.20, 120),
    ])
    good_bars_d = _make_bars([
        (19.50, 100), (19.40, 100), (19.45, 100), (19.50, 100),
        (19.52, 100), (19.55, 100), (19.58, 100), (19.85, 150), (20.00, 120),
    ])
    bad_bars = _make_bars([
        (11.90, 100), (11.95, 100), (11.92, 100), (11.85, 100),
        (11.82, 100), (11.78, 100), (11.75, 100), (11.70, 100), (11.68, 100),
    ])

    bar_map = {"600001": good_bars, "600003": bad_bars, "000004": good_bars_d}
    monkeypatch.setattr(scs, "_fetch_bars", lambda code, d: bar_map.get(code, []))

    scs.record_shadow(day, official_picks, eligible)
    sig_file = shadow_dir / f"signal_{day}.json"
    assert sig_file.exists()
    sig = json.loads(sig_file.read_text(encoding="utf-8"))
    assert [x["code"] for x in sig["baseline"]] == ["600001"]
    assert [x["code"] for x in sig["shadow"]] == ["600001", "000004"]
    assert sig["added"] == ["000004"]
    assert sig["removed"] == []

    # 同日 15:30 收盘结算 same_close
    import utils.trade_date_utils as tdu
    monkeypatch.setattr(tdu, "get_trading_days", lambda start, end: [day] if end == day else [day, next_day])

    quotes_day1 = {
        "600001": {"f2": 10.71, "f5": 50000, "f17": 10.00},  # +5.0%
        "000004": {"f2": 21.00, "f5": 60000, "f17": 19.60},  # +5.0%
    }
    scs.settle_shadow(day, quotes_day1)
    outcome_file = shadow_dir / f"outcome_{day}.json"
    assert outcome_file.exists()
    out1 = json.loads(outcome_file.read_text(encoding="utf-8"))
    assert out1["same_close"]["shadow"]["average_return_pct"] == 5.0
    assert out1["same_close"]["shadow"]["win_rate_pct"] == 100.0

    # 次日 15:30 收盘结算 next_open / next_close
    quotes_day2 = {
        "600001": {"f2": 11.22, "f5": 80000, "f17": 10.71},  # open +5%, close +10%
        "000004": {"f2": 19.60, "f5": 40000, "f17": 20.20},  # open +1%, close -2%
    }
    scs.settle_shadow(next_day, quotes_day2)
    out2 = json.loads(outcome_file.read_text(encoding="utf-8"))
    assert out2["next_open"]["baseline"]["average_return_pct"] == 5.0
    assert out2["next_close"]["shadow"]["average_return_pct"] == 4.0
    assert out2["next_close"]["shadow"]["win_rate_pct"] == 50.0


def test_get_stage_pushed_stocks_exports_eligible_for_shadow():
    """验证 confirm 阶段能向 eligible_for_shadow 导出非 watch_only 的可交易候选池"""
    fake_res = {
        "regime": "进攻",
        "stocks": [
            {
                "code": "600001", "name": "龙一", "sector": "半导体",
                "score": 88, "qualified": True, "is_zt": False,
                "price": 10.50, "open_price": 10.20, "high": 10.55, "traded_vwap": 10.35,
                "change": 5.0, "vwap_diff": 1.2, "vol_ratio": 2.5, "net_flow": 25_000_000,
                "s2_signal": {"status": "CONFIRMED"},
            },
            {
                "code": "600002", "name": "同板龙二", "sector": "半导体",
                "score": 84, "qualified": True, "is_zt": False,
                "price": 15.60, "open_price": 15.20, "high": 15.65, "traded_vwap": 15.35,
                "change": 4.0, "vwap_diff": 0.9, "vol_ratio": 2.2, "net_flow": 18_000_000,
                "s2_signal": {"status": "CONFIRMED"},
            },
        ],
    }
    eligible = []
    pushed = get_stage_pushed_stocks(fake_res, stage="confirm", eligible_for_shadow=eligible)
    assert len(pushed) == 1  # 同板块排他后官方只推 1 只
    assert [x["code"] for x in eligible] == ["600001", "600002"]  # 影子池保留全部可交易候选
