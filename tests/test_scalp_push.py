"""
推送脚本时段调度与模拟账户买入测试
"""
import pytest
from datetime import datetime
from scalp_push import run_scalp_push
from scalp_account_manager import execute_stage_buys, load_account


def test_scalp_push_afternoon_demo(tmp_path, monkeypatch):
    """测试下午 14:30 尾盘阶段在 demo 模式下能够顺利执行（使用临时目录隔离数据）"""
    import scalp_account_manager
    import scalp_daily_review
    import scalp_trade_db
    from utils.feishu_notifier import FeishuNotifier

    monkeypatch.setattr(scalp_account_manager, "ACCOUNT_FILE", str(tmp_path / "scalp_account.json"))
    monkeypatch.setattr(scalp_daily_review, "REVIEW_CACHE_DIR", str(tmp_path / "scalp_records"))
    monkeypatch.setattr(scalp_trade_db, "DB_PATH", str(tmp_path / "scalp_trading.db"))
    monkeypatch.setattr(FeishuNotifier, "send_card", lambda self, card: True)

    from scalp_push import STAGE_TIME_WINDOWS, STAGE_NAME_MAP
    assert "afternoon" in STAGE_NAME_MAP
    assert "afternoon" in STAGE_TIME_WINDOWS
    assert STAGE_TIME_WINDOWS["afternoon"] == ("14:15", "14:55")

    success = run_scalp_push(stage="afternoon", is_demo=True, force=True)
    assert success is True


def test_scalp_account_manager_instant_allocation():
    """测试 09:31 开盘极速秒板模拟账户买入配额与选股"""
    account = {
        "total_assets": 100000.0,
        "cash": 100000.0,
        "positions": [],
        "closed_trades": []
    }
    pushed_stocks = [
        {
            "code": "000001",
            "name": "平安银行",
            "price": 10.50,
            "open_price": 10.30,
            "change": 1.9,
            "score": 85.0,
            "net_flow": 15000000,
            "vol_ratio": 1.8,
            "strategy_id": "S1",
            "strategy_tag": "⚡ S1 极速秒板",
            "support_price": 10.00,
            "stop_loss": 9.80,
            "is_zt": False
        },
        {
            "code": "000002",
            "name": "万科A",
            "price": 8.50,
            "open_price": 8.40,
            "change": 1.2,
            "score": 82.0,
            "net_flow": 15000000,
            "vol_ratio": 1.8,
            "strategy_id": "S2",
            "strategy_tag": "👑 S2 连板接力",
            "support_price": 8.30,
            "stop_loss": 8.10,
            "is_zt": False
        }
    ]

    buys = execute_stage_buys(
        account=account,
        pushed_stocks=pushed_stocks,
        stage="instant",
        today_str="2026-09-17",
        regime="中性"
    )
    assert len(buys) == 2
    assert account["cash"] < 100000.0
    assert len(account["positions"]) == 2
    assert buys[0]["code"] == "000001"
    assert buys[1]["code"] == "000002"


def test_oct9_replay_selects_winner_and_blocks_pullback_loser():
    """
    复盘 2026-10-09 真实场景测试：
    1. 09:26 竞价阶段：即便旧仓有 2 只标记了 pre_market_stop=True，也应预释放名额买入排名第1的 002805 丰元股份
    2. 09:31:30 秒板阶段：防守模式下 72.7 分且有放量和资金承接的标的可开仓
    3. 09:38 承接阶段：冲高至 22.80 后回落到 22.25 (回撤 > 1.8%) 的 603906 龙蟠科技应被冲高回落过滤器拦截
    """
    # 场景 A: 09:26 竞价阶段，2只旧仓均已标记 pre_market_stop=True，现金充足
    account_auction = {
        "total_assets": 90346.06,
        "cash": 43961.06,
        "positions": [
            {"code": "002361", "name": "神剑股份", "buy_date": "2026-10-08", "buy_price": 9.95, "shares": 2300, "pre_market_stop": True},
            {"code": "601091", "name": "沈鼓集团", "buy_date": "2026-10-08", "buy_price": 24.34, "shares": 1000, "pre_market_stop": True},
        ],
        "closed_trades": []
    }
    auction_pushed = [
        {"code": "002805", "name": "丰元股份", "push_price": 18.56, "open_price": 18.56, "pre_close": 17.67, "score": 64.5, "strategy_tag": "S1 竞价首板 (竞价入选)", "is_zt": False},
        {"code": "603906", "name": "龙蟠科技", "push_price": 21.60, "open_price": 21.60, "pre_close": 20.94, "score": 61.3, "strategy_tag": "S1 竞价首板 (竞价入选)", "is_zt": False},
    ]
    buys_auction = execute_stage_buys(
        account=account_auction,
        pushed_stocks=auction_pushed,
        stage="auction",
        today_str="2026-10-09",
        regime="防守"
    )
    assert len(buys_auction) == 1
    assert buys_auction[0]["code"] == "002805"

    # 场景 B: 09:31:30 秒板阶段，旧仓已清仓，防守模式下买入 72.7 分强势拉升的 002805 丰元股份
    account_instant = {
        "total_assets": 90499.66,
        "cash": 90499.66,
        "positions": [],
        "closed_trades": []
    }
    instant_pushed = [
        {"code": "002805", "name": "丰元股份", "push_price": 19.23, "open_price": 18.56, "pre_close": 17.67, "high": 19.30, "score": 72.7, "vol_ratio": 2.2, "net_flow": 16000000, "strategy_tag": "S1 竞价首板 (竞价入选)", "is_zt": False},
        {"code": "603906", "name": "龙蟠科技", "push_price": 22.34, "open_price": 21.60, "pre_close": 20.94, "high": 22.80, "score": 70.1, "strategy_tag": "S1 竞价首板 (竞价入选)", "is_zt": False},
    ]
    buys_instant = execute_stage_buys(
        account=account_instant,
        pushed_stocks=instant_pushed,
        stage="instant",
        today_str="2026-10-09",
        regime="防守"
    )
    assert len(buys_instant) == 1
    assert buys_instant[0]["code"] == "002805"

    # 场景 C: 09:38 承接阶段，603906 龙蟠科技从高点 22.80 回落至 22.25 (回撤 2.41% > 1.8%)，应被拦截不买
    account_confirm = {
        "total_assets": 90499.66,
        "cash": 65000.0,
        "positions": [],
        "closed_trades": []
    }
    confirm_pushed = [
        {"code": "603906", "name": "龙蟠科技", "push_price": 22.25, "open_price": 21.60, "pre_close": 20.94, "high": 22.80, "score": 72.0, "strategy_tag": "S1 竞价首板 (开盘确认)", "is_zt": False}
    ]
    buys_confirm = execute_stage_buys(
        account=account_confirm,
        pushed_stocks=confirm_pushed,
        stage="confirm",
        today_str="2026-10-09",
        regime="防守"
    )
    assert len(buys_confirm) == 0


def test_same_day_sold_stock_cooldown_and_holiday_check():
    """验证同日卖出标的禁止回买，以及国庆节假日非交易日识别"""
    from utils.trade_date_utils import is_trading_day

    # 1. 同日已卖出的股票 (如 300585 奥联电子) 禁止当天再次买回
    account = {
        "total_assets": 95000.0,
        "cash": 95000.0,
        "positions": [],
        "closed_trades": [
            {"code": "300585", "name": "奥联电子", "buy_date": "2026-09-24", "sell_date": "2026-09-25", "realized_profit": -315.59}
        ]
    }
    pushed = [
        {"code": "300585", "name": "奥联电子", "push_price": 16.86, "open_price": 16.50, "high": 16.90, "score": 78.0, "is_zt": False}
    ]
    buys = execute_stage_buys(account, pushed, stage="confirm", today_str="2026-09-25", regime="中性")
    assert len(buys) == 0

    # 2. 国庆法定节假日 (10-01 ~ 10-07) 应识别为非交易日
    assert is_trading_day("2026-10-01") is False
    assert is_trading_day("2026-10-05") is False
    assert is_trading_day("2026-10-07") is False
    assert is_trading_day("2026-10-08") is True
    assert is_trading_day("2026-10-09") is True


def test_tiered_auction_stop_loss_rebound_rescue_and_attribution():
    """验证策略 2 分级竞价止损、开盘反抽撤回抢跑、以及平仓买入归因字段透传"""
    from scalp_account_manager import check_and_execute_sells

    # 场景 1：浅低开(-3.5%) 不判竞价死刑 -> 09:31 缓冲不割肉 -> 09:40 反抽站稳继续持股
    acc_shallow = {
        "cash": 50000.0,
        "positions": [{
            "code": "600715", "name": "文投控股", "buy_date": "2026-12-01",
            "buy_time": "09:31:15", "buy_stage": "instant", "strategy_id": "S1",
            "strategy_tag": "⚡ S1 极速秒板", "sector": "传媒", "regime": "进攻",
            "buy_price": 10.00, "open_price": 10.00, "stop_loss": 9.75,
            "shares": 2000, "cost_amount": 20010.0
        }],
        "closed_trades": []
    }
    # 09:25 竞价浅低开 -3.5% (9.65)
    check_and_execute_sells(acc_shallow, {"600715": {"f2": 9.65, "f3": -3.5, "f15": 9.65, "f16": 9.65, "f17": 9.65}}, set(), stage="auction", today_str="2026-12-02")
    assert acc_shallow["positions"][0]["pre_market_stop"] is False
    assert acc_shallow["positions"][0]["observe_rebound"] is True

    # 09:31 仍微跌至 9.70 (-3.0%)：处于缓冲观察期，不应在第一分钟割肉
    sells_inst = check_and_execute_sells(acc_shallow, {"600715": {"f2": 9.70, "f3": -3.0, "f15": 9.72, "f16": 9.65, "f17": 9.65}}, set(), stage="instant", today_str="2026-12-02")
    assert sells_inst[0]["is_executed"] is False
    assert len(acc_shallow["positions"]) == 1

    # 09:40 成功反抽至 10.08 (+0.8%，站稳开盘价和止损线)：解除观察继续持有
    sells_conf = check_and_execute_sells(acc_shallow, {"600715": {"f2": 10.08, "f3": 0.8, "f15": 10.10, "f16": 9.65, "f17": 9.65}}, set(), stage="confirm", today_str="2026-12-02")
    assert sells_conf[0]["is_executed"] is False
    assert acc_shallow["positions"][0]["observe_rebound"] is False

    # 场景 2：重度核按钮(-6.0%) 标记 pre_market_stop=True，若 09:31 暴力反抽翻红(+1.0%)则自动撤回死刑
    acc_rescue = {
        "cash": 50000.0,
        "positions": [{
            "code": "002148", "name": "北纬科技", "buy_date": "2026-12-01",
            "buy_time": "09:25:35", "buy_stage": "auction", "strategy_id": "S1",
            "strategy_tag": "🔥 S1 竞价首板", "sector": "通信", "regime": "中性",
            "buy_price": 10.00, "open_price": 9.40, "stop_loss": 9.75,
            "shares": 2000, "cost_amount": 20010.0
        }],
        "closed_trades": []
    }
    check_and_execute_sells(acc_rescue, {"002148": {"f2": 9.40, "f3": -6.0, "f15": 9.40, "f16": 9.40, "f17": 9.40}}, set(), stage="auction", today_str="2026-12-02")
    assert acc_rescue["positions"][0]["pre_market_stop"] is True

    sells_rescue = check_and_execute_sells(acc_rescue, {"002148": {"f2": 10.10, "f3": 1.0, "f15": 10.12, "f16": 9.40, "f17": 9.40}}, set(), stage="instant", today_str="2026-12-02")
    assert sells_rescue[0]["is_executed"] is False
    assert acc_rescue["positions"][0]["pre_market_stop"] is False
    assert "撤回" in sells_rescue[0]["action"]

    # 场景 3：重度核按钮(-6.0%) 开盘无反抽 -> 09:31 果断抢跑止损，且平仓记录完整透传买入归因字段
    acc_cut = {
        "cash": 50000.0,
        "positions": [{
            "code": "603703", "name": "盛洋科技", "buy_date": "2026-12-01",
            "buy_time": "09:40:05", "buy_stage": "confirm", "strategy_id": "S2",
            "strategy_tag": "👑 S2 主线龙头", "sector": "通信设备", "regime": "中性",
            "buy_price": 10.00, "open_price": 9.40, "stop_loss": 9.75,
            "shares": 2000, "cost_amount": 20010.0
        }],
        "closed_trades": []
    }
    check_and_execute_sells(acc_cut, {"603703": {"f2": 9.40, "f3": -6.0, "f15": 9.40, "f16": 9.40, "f17": 9.40}}, set(), stage="auction", today_str="2026-12-02")
    sells_cut = check_and_execute_sells(acc_cut, {"603703": {"f2": 9.35, "f3": -6.5, "f15": 9.45, "f16": 9.30, "f17": 9.40}}, set(), stage="instant", today_str="2026-12-02")
    assert sells_cut[0]["is_executed"] is True
    assert len(acc_cut["closed_trades"]) == 1
    closed = acc_cut["closed_trades"][0]
    assert closed["buy_stage"] == "confirm"
    assert closed["buy_time"] == "09:40:05"
    assert closed["strategy_id"] == "S2"
    assert closed["strategy_tag"] == "👑 S2 主线龙头"
    assert closed["sector"] == "通信设备"
    assert closed["buy_regime"] == "中性"


