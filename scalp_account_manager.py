"""
短线决策台 10 万元模拟交易账户与 T+1 生命周期管理器
(Scalp Account Manager with T+1 Execution Engine)

核心规则：
1. 初始本金：100,000.00 元
2. 仓位管理：单只标的分配 20%~25% 仓位（约 20,000~25,000 元），每只买入股数严格为 100 股（1手）的整数倍
3. T+1 交易制度：
   - 当天（T日）买入不可卖出，记录 buy_date
   - 次日（T+1日）在 09:26、09:35、09:55 监测行情：
     * 09:26 竞价预警：若大幅低开 <= -2.5%，提示竞价抢跑止损；若大幅高开，提示冲高观察
     * 09:35/09:55 实盘处置：
       - 涨停封死 ➔ 🏆 连板持有
       - 冲高盈利 >= +3.5% 且未板 ➔ 🎯 冲高止盈卖出（回收现金）
       - 跌破成本 -2.5% 或跌破昨开防守线 ➔ 🚨 破位止损卖出（回收现金）
       - 持股满期/走弱 ➔ ⏱️ 调仓清仓
4. 交易费用全真扣除：
   - 买入：佣金万2.5（最低5元）+ 过户费十万分之1
   - 卖出：佣金万2.5（最低5元）+ 印花税千分之0.5 + 过户费十万分之1
5. 资金复用与资产曲线：卖出资金即时释放回可用现金，可用于买入当天新标的
"""
import os
import json
from datetime import datetime
from scalp_decision_engine import n, clamp, intraday_entry_block

ACCOUNT_FILE = "data/scalp_account.json"
INITIAL_CAPITAL = 100000.00
COMMISSION_RATE = 0.00025    # 佣金万2.5
MIN_COMMISSION = 5.00        # 最低佣金5元
STAMP_DUTY_RATE = 0.0005     # 卖出印花税千0.5
TRANSFER_FEE_RATE = 0.00001  # 过户费十万分之1


def ensure_account_exists():
    """确保账户数据文件存在，若不存在则初始化 10 万元账户"""
    os.makedirs(os.path.dirname(ACCOUNT_FILE), exist_ok=True)
    if not os.path.exists(ACCOUNT_FILE):
        init_account = {
            "initial_capital": INITIAL_CAPITAL,
            "total_assets": INITIAL_CAPITAL,
            "cash": INITIAL_CAPITAL,
            "positions": [],
            "closed_trades": [],
            "daily_history": [],
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        }
        save_account(init_account)
        return init_account
    try:
        with open(ACCOUNT_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        init_account = {
            "initial_capital": INITIAL_CAPITAL,
            "total_assets": INITIAL_CAPITAL,
            "cash": INITIAL_CAPITAL,
            "positions": [],
            "closed_trades": [],
            "daily_history": [],
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        }
        save_account(init_account)
        return init_account


def load_account():
    return ensure_account_exists()


def save_account(account_data):
    os.makedirs(os.path.dirname(ACCOUNT_FILE), exist_ok=True)
    account_data["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(ACCOUNT_FILE, "w", encoding="utf-8") as f:
        json.dump(account_data, f, ensure_ascii=False, indent=2)

    # 自动同步至 SQLite 数据库
    try:
        from scalp_trade_db import sync_active_positions, record_closed_trade
        sync_active_positions(account_data.get("positions", []))
        for trade in account_data.get("closed_trades", []):
            record_closed_trade(trade)
    except Exception as e:
        pass



def calc_buy_fee(gross_amount):
    """计算买入手续费 (佣金 + 过户费)"""
    comm = max(gross_amount * COMMISSION_RATE, MIN_COMMISSION)
    trans = gross_amount * TRANSFER_FEE_RATE
    return round(comm + trans, 2)


def calc_sell_fee(gross_amount):
    """计算卖出手续费 (佣金 + 印花税 + 过户费)"""
    comm = max(gross_amount * COMMISSION_RATE, MIN_COMMISSION)
    stamp = gross_amount * STAMP_DUTY_RATE
    trans = gross_amount * TRANSFER_FEE_RATE
    return round(comm + stamp + trans, 2)


def check_and_execute_sells(account, live_price_map, zt_set, stage="auction", today_str=None):
    """
    检查并执行 T+1 持仓处置决策
    - 只能卖出 buy_date < today_str 的持仓 (T+1 规则)
    - 阶段判断：
      * 09:26 竞价阶段：输出建议与预警；若竞价低开 <= -3.0% 或破位，标记开盘抢跑止损指令
      * 09:31/09:35/09:55 开盘后阶段：若满足止盈/止损/保本防守/调仓条件，自动执行卖出成交并回收现金
    """
    if not today_str:
        today_str = datetime.now().strftime("%Y-%m-%d")

    positions = account.get("positions", [])
    remaining_positions = []
    sell_actions = []

    for pos in positions:
        code = str(pos.get("code") or "")
        name = pos.get("name") or ""
        buy_date = pos.get("buy_date", "")
        buy_price = n(pos.get("buy_price"))
        shares = int(pos.get("shares", 0))
        stop_loss = n(pos.get("stop_loss") or (buy_price * 0.975))
        cost_amount = n(pos.get("cost_amount"))

        # 判断是否为 T+1 可卖状态
        is_t_plus_1 = (buy_date < today_str)

        # 获取实时行情 (兼容东财原始字段与分析引擎标准化字段)
        live_info = live_price_map.get(code, {})
        cur_price = n(live_info.get("f2") or live_info.get("price") or pos.get("current_price") or buy_price)
        cur_chg = n(live_info.get("f3") if "f3" in live_info else (live_info.get("change") if "change" in live_info else 0.0))
        high_price = n(live_info.get("f15") or live_info.get("high") or cur_price)
        low_price = n(live_info.get("f16") or live_info.get("low") or cur_price)
        open_price = n(live_info.get("f17") or live_info.get("open_price") or cur_price)

        is_zt = bool((code in zt_set) or live_info.get("is_zt") or (cur_chg >= 9.85 and cur_price >= high_price))
        unrealized_profit_pct = ((cur_price / buy_price) - 1) * 100 if buy_price > 0 else 0.0
        unrealized_profit_amount = (cur_price - buy_price) * shares

        # 动态追踪历史最高价与最大浮盈
        highest_price = max(n(pos.get("highest_price")), high_price, cur_price)
        pos["highest_price"] = round(highest_price, 2)
        max_profit_pct = max(n(pos.get("max_profit_pct")), unrealized_profit_pct)
        pos["max_profit_pct"] = round(max_profit_pct, 2)

        # ── 移动防守规则 1：保本锁盈机制 ──
        # 若曾浮盈 >= +3.5%，自动将止损位上移至成本价上方 (+0.5%)，确保不亏手续费
        if max_profit_pct >= 3.5:
            breakeven_stop = round(buy_price * 1.005, 2)
            if breakeven_stop > stop_loss:
                stop_loss = breakeven_stop
                pos["stop_loss"] = stop_loss
                pos["is_breakeven_locked"] = True

        action_desc = "🛡️ 正常持股"
        reason = "处于正常波动区间，继续持有观察"
        should_sell = False

        if not is_t_plus_1:
            # T 日持仓：当天买入，锁定不可卖出
            action_desc = "🔒 T日持仓锁定"
            reason = f"今日建仓({pos.get('buy_stage', '早盘')})，严格按T+1规则锁定，次日方可处置"
            pos["current_price"] = cur_price
            pos["unrealized_profit_pct"] = round(unrealized_profit_pct, 2)
            pos["unrealized_profit_amount"] = round(unrealized_profit_amount, 2)
            remaining_positions.append(pos)
            sell_actions.append({
                "code": code,
                "name": name,
                "is_t_plus_1": False,
                "action": action_desc,
                "reason": reason,
                "shares": shares,
                "buy_price": buy_price,
                "cur_price": cur_price,
                "profit_pct": unrealized_profit_pct,
                "profit_amount": unrealized_profit_amount,
                "is_executed": False
            })
            continue

        # ── T+1 可卖持仓处置策略 ──
        # 次日一字/秒板锁仓格局机制（开盘秒板或一字涨停严禁过早减仓）
        is_sealing_or_limit = is_zt or (cur_chg >= 8.8 and cur_price >= high_price * 0.995)
        if is_sealing_or_limit:
            action_desc = "⚡ 秒板/一字连板锁仓"
            reason = f"早盘强势秒板/一字连板格局({cur_chg:+.2f}%)，锁定筹码博弈主升溢价，严禁过早减仓"
            should_sell = False

        elif stage == "auction":
            # 09:25:30 竞价阶段：分级风控预警与开盘抢跑指令（严防浅低开/保本线误杀反抽股）
            auction_chg = ((cur_price / buy_price) - 1) * 100 if buy_price > 0 else 0
            if auction_chg >= 8.5:
                action_desc = "⚡ 竞价一字涨停锁仓"
                reason = f"竞价一字涨停预期({auction_chg:+.2f}%)，全天坚决持股锁仓，杜绝过早抢跑"
                pos["pre_market_stop"] = False
                pos["observe_rebound"] = False
            elif auction_chg <= -5.0:
                # 强势龙头豁免机制：若此前最高浮盈>=6%且非一字跌停(-8.5%以内)，给予09:40反抽观察期
                if max_profit_pct >= 6.0 and auction_chg > -8.5:
                    action_desc = "⚠️ 龙头低开·反抽观察"
                    reason = f"前日强势涨停(最高+{max_profit_pct:.1f}%)，竞价深低开({auction_chg:+.2f}%)，给予09:40反抽观察期，暂不抢跑"
                    pos["pre_market_stop"] = False
                    pos["observe_rebound"] = True
                else:
                    action_desc = "🚨 竞价核按钮·开盘抢跑"
                    reason = f"竞价大幅低开({auction_chg:+.2f}%)触发重度核按钮风控，指令：开盘市价抢跑止损，杜绝深套"
                    pos["pre_market_stop"] = True
                    pos["observe_rebound"] = False
            elif cur_price <= stop_loss or auction_chg <= -2.5:
                # 中轻度低开(-5.0% ~ -2.5%)或轻触防守/保本线：不再竞价一刀切判死刑，给 09:31~09:40 观察反抽承接
                action_desc = "⚠️ 竞价浅低开·反抽观察"
                reason = f"竞价浅低开/触及防守线({auction_chg:+.2f}%)，暂不竞价盲目抢跑，延后至09:40确认分时反抽承接"
                pos["pre_market_stop"] = False
                pos["observe_rebound"] = True
            elif auction_chg <= -1.5:
                action_desc = "⚠️ 竞价偏弱·盯盘预警"
                reason = f"竞价微幅低开({auction_chg:+.2f}%)，建议开盘观察反抽分时均线力度，若不回抽择机减仓"
                pos["pre_market_stop"] = False
            elif auction_chg >= 3.0:
                action_desc = "🎯 竞价高开超预期"
                reason = f"竞价强势高开({auction_chg:+.2f}%)，9:30开盘观察冲高力度，若不板可在 9:35 冲高止盈"
                pos["pre_market_stop"] = False
                pos["observe_rebound"] = False
            else:
                action_desc = "👀 竞价平开盯盘"
                reason = f"竞价平稳，开盘观察分时承接与量能"
                pos["pre_market_stop"] = False
            should_sell = False  # 竞价不直接扣减成交，等待 09:30 开盘后执行

        else:
            # 09:31 / 09:40 / 09:50 开盘实盘操作阶段
            # 0. 龙头量化风控铁律：破今开-5%坚决弃龙止损
            open_p_val = float(pos.get("open_price") or open_price or cur_price)
            chg_from_open = ((cur_price / open_p_val) - 1) * 100 if open_p_val > 0 else 0
            # 反抽修复判定：开盘后资金强力拉起站稳开盘价+1.5%且回到防守线上方、接近/翻红成本价
            rebound_rescued = (
                open_p_val > 0
                and cur_price >= open_p_val * 1.015
                and cur_price > stop_loss
                and unrealized_profit_pct >= -1.0
            )
            if chg_from_open <= -5.0 and not is_zt:
                action_desc = "🪓 破今开-5%坚决弃龙"
                reason = f"日内跌破开盘价-5%({chg_from_open:.1f}%)主力弃守，坚决斩仓止损杜绝深套"
                should_sell = True

            # 1. 竞价已标记开盘抢跑止损（若开盘资金已强力反抽修复，自动撤回死刑避免倒在黎明前）
            elif pos.get("pre_market_stop") and not is_zt:
                if rebound_rescued:
                    pos["pre_market_stop"] = False
                    pos["observe_rebound"] = True
                    action_desc = "🔄 竞价抢跑撤回·反抽观察"
                    reason = f"开盘强力拉升修复({unrealized_profit_pct:+.2f}%，较开盘{chg_from_open:+.2f}%)，自动撤回竞价抢跑指令，转入反抽观察"
                    should_sell = False
                else:
                    action_desc = "🚨 竞价破位抢跑成交"
                    reason = f"执行开盘竞价低开抢跑纪律({unrealized_profit_pct:+.2f}%)，市价止损出局避免深亏"
                    should_sell = True

            # 1.1 浅低开/龙头低开观察期：09:31 给予反抽缓冲（仅极端深跌 -5.5% 兜底急停）；09:40 及以后验收反抽结果
            elif pos.get("observe_rebound") and stage == "instant" and not is_zt:
                if unrealized_profit_pct <= -5.5:
                    action_desc = "🚨 观察期深跌急止损"
                    reason = f"09:31 开盘继续下杀({unrealized_profit_pct:+.2f}% <= -5.5%)，放弃反抽等待，坚决止损"
                    should_sell = True
                elif rebound_rescued:
                    pos["observe_rebound"] = False
                    action_desc = "🔄 开盘反抽转强持股"
                    reason = f"09:31 分时强力反抽修复({unrealized_profit_pct:+.2f}%)，解除低开观察恢复持股"
                    should_sell = False
                else:
                    action_desc = "⏳ 浅低开反抽缓冲观察"
                    reason = f"处于09:31~09:40反抽观察期({unrealized_profit_pct:+.2f}%)，暂不在开盘第一分钟恐慌割肉，待09:40确认"
                    should_sell = False

            elif pos.get("observe_rebound") and stage in ["confirm", "settle", "afternoon"] and not is_zt:
                if cur_price <= stop_loss or unrealized_profit_pct <= -2.5 or (cur_price < open_p_val and unrealized_profit_pct < 0):
                    action_desc = "🚨 反抽无力止损"
                    reason = f"观察期({stage})反抽未果({unrealized_profit_pct:+.2f}%)，跌破防守线/开盘价，按纪律止损离场"
                    should_sell = True
                else:
                    pos["observe_rebound"] = False
                    action_desc = "🔄 反抽确认站稳持股"
                    reason = f"观察期({stage})成功反抽站稳开盘价与防守线上方({unrealized_profit_pct:+.2f}%)，解除观察继续持有"
                    should_sell = False

            # 2. 触发保本防守线（此前大肉回落）
            elif pos.get("is_breakeven_locked") and cur_price <= stop_loss:
                action_desc = "🛡️ 触发保本锁盈止损"
                reason = f"曾浮盈+{max_profit_pct:.1f}%，回落跌破保本防守线({unrealized_profit_pct:+.2f}%)，锁定本金出局"
                should_sell = True

            # 3. 移动止盈（浮盈>=6%且较最高点回撤>=2%且未涨停）
            elif max_profit_pct >= 6.0 and cur_price <= highest_price * 0.98 and not is_zt:
                action_desc = "🎯 冲高回落动态止盈"
                reason = f"盘中最高浮盈+{max_profit_pct:.1f}%，较盘中高点(￥{highest_price:.2f})回撤达2%且未封板，落袋为安"
                should_sell = True

            # 4. 触发初始止损防守线
            elif cur_price <= stop_loss or unrealized_profit_pct <= -2.5:
                action_desc = "🚨 触发止损卖出"
                reason = f"跌破防守线({unrealized_profit_pct:+.2f}%)，无条件止损控制风险"
                should_sell = True

            # 5. 冲高未板分批止盈 (保护秒板/冲板标的：若 cur_chg >= 7.5% 且逼近日内最高价，视为冲板中，锁仓观察)
            elif unrealized_profit_pct >= 3.5 and not is_zt:
                if cur_chg >= 7.5 and cur_price >= high_price * 0.99:
                    action_desc = "⚡ 强攻冲板锁仓"
                    reason = f"分时逼近涨停({cur_chg:+.2f}%)，多头强攻封板中，锁定筹码博弈封板，暂不卖出"
                    should_sell = False
                else:
                    action_desc = "🎯 冲高止盈卖出"
                    reason = f"早盘冲高获利({unrealized_profit_pct:+.2f}%)，未封涨停，分批落袋为安"
                    should_sell = True

            elif unrealized_profit_pct < 0 and low_price <= stop_loss:
                action_desc = "🚨 盘中破位止损"
                reason = f"盘中触及止损价 ￥{stop_loss:.2f}，按纪律清仓"
                should_sell = True

            elif stage == "settle" and not is_zt:
                # 09:55 定势阶段：若走弱、跌破开盘价或处于浮亏状态，果断调仓卖出
                is_weak = (unrealized_profit_pct <= 0) or (cur_price < open_price)
                if is_weak:
                    action_desc = "⏱️ 超短调仓卖出"
                    reason = f"早盘半小时定势未走强({unrealized_profit_pct:+.2f}%)，清仓腾出资金"
                    should_sell = True
                else:
                    action_desc = "🛡️ 均线上方蓄势持股"
                    reason = f"稳居买入价与开盘价上方({unrealized_profit_pct:+.2f}%)，持有观察午后冲高"
                    should_sell = False
            elif stage == "afternoon" and not is_zt:
                # 14:30 尾盘阶段：若跌破保本线、走弱或处于浮亏状态，清仓防范次日低开风险
                is_weak = (unrealized_profit_pct <= 0) or (cur_price < open_price) or (cur_price <= stop_loss)
                if is_weak:
                    action_desc = "⏱️ 尾盘走弱清仓"
                    reason = f"尾盘走弱({unrealized_profit_pct:+.2f}%)，清仓防范次日低开风险"
                    should_sell = True
                else:
                    action_desc = "🛡️ 尾盘强势持有"
                    reason = f"尾盘稳居分时均线上方(+{unrealized_profit_pct:.2f}%)，持有享受次日溢价"
                    should_sell = False
            else:
                action_desc = "🛡️ VWAP上方持股"
                reason = f"稳居买入价上方({unrealized_profit_pct:+.2f}%)，继续观察"
                should_sell = False

        if should_sell and stage in ["instant", "confirm", "settle", "afternoon"]:
            # 执行卖出结算
            gross_sell_amount = shares * cur_price
            sell_fee = calc_sell_fee(gross_sell_amount)
            net_sell_amount = gross_sell_amount - sell_fee
            realized_profit = net_sell_amount - cost_amount
            realized_profit_pct = (realized_profit / cost_amount * 100) if cost_amount > 0 else 0.0

            account["cash"] = round(account["cash"] + net_sell_amount, 2)
            closed_record = {
                "code": code,
                "name": name,
                "buy_date": buy_date,
                "buy_time": pos.get("buy_time") or "",
                "buy_stage": pos.get("buy_stage") or "",
                "strategy_id": pos.get("strategy_id") or "",
                "strategy_tag": pos.get("strategy_tag") or "",
                "sector": pos.get("sector") or "",
                "buy_regime": pos.get("regime") or "",
                "buy_price": buy_price,
                "sell_date": today_str,
                "sell_time": datetime.now().strftime("%H:%M:%S"),
                "sell_stage": stage,
                "sell_price": cur_price,
                "shares": shares,
                "gross_sell_amount": round(gross_sell_amount, 2),
                "fee": sell_fee,
                "realized_profit": round(realized_profit, 2),
                "realized_profit_pct": round(realized_profit_pct, 2),
                "action": action_desc,
                "reason": reason
            }
            account["closed_trades"].append(closed_record)
            sell_actions.append({
                "code": code,
                "name": name,
                "is_t_plus_1": True,
                "action": action_desc,
                "reason": reason,
                "shares": shares,
                "buy_price": buy_price,
                "cur_price": cur_price,
                "profit_pct": realized_profit_pct,
                "profit_amount": realized_profit,
                "is_executed": True
            })
            print(f"  💸 [模拟卖出] {code} {name} {shares}股 @ ￥{cur_price:.2f} | 盈亏: {realized_profit:+.2f}元 ({realized_profit_pct:+.2f}%) | 释放现金: {net_sell_amount:.2f}元")
        else:
            pos["current_price"] = cur_price
            pos["unrealized_profit_pct"] = round(unrealized_profit_pct, 2)
            pos["unrealized_profit_amount"] = round(unrealized_profit_amount, 2)
            remaining_positions.append(pos)
            sell_actions.append({
                "code": code,
                "name": name,
                "is_t_plus_1": True,
                "action": action_desc,
                "reason": reason,
                "shares": shares,
                "buy_price": buy_price,
                "cur_price": cur_price,
                "profit_pct": unrealized_profit_pct,
                "profit_amount": unrealized_profit_amount,
                "is_executed": False
            })

    account["positions"] = remaining_positions
    return sell_actions


STAGE_MAX_BUYS = {
    "auction": 1,   # 09:25:30 竞价阶段：严格限购 1 只（探针试错，仓位上限 25%，防大额诱多）
    "instant": 2,   # 09:31:00 极速秒板：主力进攻打板时段（限购 1~2 只）
    "confirm": 1,   # 09:40:00 弱转强反包：分歧转一致冲板，限购 1 只
    "settle": 1,    # 09:50:00 换手大龙回封：换手真龙确认收官，限购 1 只
    "afternoon": 0  # 尾盘超短彻底关闭，仅盯盘不买
}


def execute_stage_buys(account, pushed_stocks, stage="auction", today_str=None, max_positions=4, target_pos_ratio=0.25, max_stock_price=80.0, regime="中性"):
    """
    执行早盘新推荐标的的模拟买入建仓
    - P1: 大盘状态机与动态仓位管控 (Option B 温和平衡防守)
      * 进攻: 上限 4 只 (100% 满仓博弈)
      * 中性: 上限 3 只 (75% 仓位，保留 25% 现金防御)
      * 防守: 上限 2 只 (50% 仓位，强制保留 50% 现金避险)
    - P2: 时段配额与买入门槛再平衡
      * 09:31 按开盘承接、量比及分档净流入检查，09:40 检查开盘价与真实成交均价承接
      * 观察候选不参与开仓，09:40 防守期配额 1 只
    - target_pos_ratio: 单只标的分配总资产的 25%（约 2.5 万元）
    - max_stock_price: 10万小资金单价过滤门槛 (默认 80 元)，避免单手过大造成资金闲置
    """
    if not today_str:
        today_str = datetime.now().strftime("%Y-%m-%d")

    # 1. 大盘状态机动态持仓上限 (P1)
    if regime == "进攻":
        effective_max_positions = min(max_positions, 4)
    elif regime == "退潮防守":
        effective_max_positions = 0
    elif regime == "防守":
        effective_max_positions = min(max_positions, 2)
    else:  # 中性
        effective_max_positions = min(max_positions, 3)

    if regime == "退潮防守":
        print("  🛑 [退潮期强制刹车] 当前全市场处于退潮防守期(跌停扩大/冰点)，系统强制空仓，暂停一切新开仓。")
        return []

    # 2. 时段配额动态调整 (P2)
    stage_limit = STAGE_MAX_BUYS.get(stage, 2)
    if regime == "防守" and stage == "confirm":
        stage_limit = 1  # 防守期开盘承接降为 1 只

    # 3. 阶段质量门槛校准 (适配未封板标的真实得分分布，避免 86 分虚高门槛误杀冲板真龙)
    min_confirm_score = 68.0 if regime == "防守" else 65.0 if regime == "中性" else 60.0

    existing_codes = {p["code"] for p in account.get("positions", [])}
    # 同日已卖出标的冷却池：禁止当天卖出后又在后续时段买回同一只弱势票
    sold_today_codes = {
        str(c.get("code") or "")
        for c in account.get("closed_trades", [])
        if c.get("sell_date") == today_str
    }
    buy_records = []

    def count_active_positions(acc):
        """计算有效占用名额的持仓数（09:26 竞价阶段已标记开盘必卖抢跑的旧仓不占用新开仓名额）"""
        return sum(1 for p in acc.get("positions", []) if not p.get("pre_market_stop"))

    cur_pos_count = count_active_positions(account)
    if cur_pos_count >= effective_max_positions:
        if regime == "防守":
            print(f"  🛡️ [防守模式控仓] 当前有效持仓已达上限 {effective_max_positions}只 (50%仓位)，防守期强制保留半仓现金避险，跳过买入。")
        elif regime == "中性":
            print(f"  ⚖️ [中性模式控仓] 当前有效持仓已达上限 {effective_max_positions}只 (75%仓位)，中性期保持现金防御，跳过买入。")
        return buy_records

    for stock in pushed_stocks:
        if len(buy_records) >= stage_limit:
            break
        if count_active_positions(account) >= effective_max_positions:
            break

        code = str(stock.get("code") or "")
        name = stock.get("name") or ""
        push_price = n(stock.get("push_price") or stock.get("price") or stock.get("open_price"))
        open_price = n(stock.get("open_price") or push_price)
        high_price = n(stock.get("high") or stock.get("highest_price") or push_price)
        stop_loss = n(stock.get("stop_loss") or (open_price * 0.98))
        strategy_tag = stock.get("strategy_tag", "🎯 综合短线")
        score = n(stock.get("score") or 0.0)

        if code in existing_codes:
            continue
        if code in sold_today_codes:
            print(f"  🚫 [同日回买拦截] {code} {name} 今日已执行卖出平仓，禁止同日二次回买")
            continue
        if push_price <= 0:
            continue
        if (stock.get("is_zt") or stock.get("watch_only") or stock.get("hard_veto")
                or stock.get("signal_stage") == "INVALIDATED"):
            continue

        # 【防核按钮风控】：超短系统全面剔除 300/301(创业板) 与 688(科创板) 20cm 个股，仅做 60/00 主板
        if code.startswith(("300", "301", "688", "8", "4")):
            print(f"  🛡️ [20cm风控拦截] {code} {name} 为创业板/科创板/北交所标的，超短系统强制禁买以规避次日核按钮风险。")
            continue

        # 盘中冲高回落过滤器 (防止 09:38/09:55 买进冲板失败掉队的回落股，如 2026-10-09 龙蟠科技)
        if stage in ["instant", "confirm", "settle"] and high_price > push_price:
            pullback_ratio = (high_price - push_price) / high_price
            if pullback_ratio > 0.018:
                print(f"  🛡️ [冲高回落拦截] {code} {name} 现价￥{push_price:.2f} 较盘中高点￥{high_price:.2f} 回撤 {pullback_ratio*100:.2f}% (>1.8%)，冲高受阻放弃买入")
                continue

        block = intraday_entry_block(stock, stage, regime)
        if block:
            print(f"  🛡️ [{regime}行情·入场拦截] {code} {name}，{block}")
            continue
        if stage == "settle" and score < min_confirm_score:
            print(f"  🛡️ [{regime}行情·承接拦截] {code} {name} (评分 {score:.1f} < 门槛 {min_confirm_score:.1f})")
            continue

        # 10万小资金高价股过滤：若单价过高，买1手占资不均，买2手超额，跳过以避免大量闲置资金
        if max_stock_price and push_price > max_stock_price:
            print(f"  ⏭️ [跳过高价股] {code} {name} (￥{push_price:.2f} > 门槛￥{max_stock_price:.2f})，规避10万资金分仓失衡与闲置现金")
            continue

        # 计算拟分配买入资金
        target_buy_amount = min(account.get("total_assets", INITIAL_CAPITAL) * target_pos_ratio, account["cash"])
        if target_buy_amount < 5000:  # 可用现金不足 5000 元不再建仓
            break

        # 计算买入股数 (向下取 100 股整数倍)
        raw_shares = int(target_buy_amount / (push_price * 100)) * 100

        # 高价股自适应弹性微调：若现金充足且允许微幅弹性浮动（10%容忍度），优先买足仓位避免大量闲置资金
        candidate_shares = raw_shares + 100
        candidate_gross = candidate_shares * push_price
        candidate_cost = candidate_gross + calc_buy_fee(candidate_gross)
        if candidate_cost <= account["cash"] and candidate_cost <= target_buy_amount * 1.10:
            raw_shares = candidate_shares

        if raw_shares < 100:
            continue

        gross_buy_amount = raw_shares * push_price
        buy_fee = calc_buy_fee(gross_buy_amount)
        total_cost = gross_buy_amount + buy_fee

        if total_cost > account["cash"]:
            raw_shares -= 100
            if raw_shares < 100:
                continue
            gross_buy_amount = raw_shares * push_price
            buy_fee = calc_buy_fee(gross_buy_amount)
            total_cost = gross_buy_amount + buy_fee

        # 扣除现金并建仓
        account["cash"] = round(account["cash"] - total_cost, 2)
        pos_entry = {
            "code": code,
            "name": name,
            "sector": str(stock.get("sector") or "其他"),
            "buy_date": today_str,
            "buy_time": datetime.now().strftime("%H:%M:%S"),
            "buy_stage": stage,
            "strategy_id": stock.get("strategy_id") or "",
            "strategy_tag": strategy_tag,
            "buy_price": push_price,
            "current_price": push_price,
            "open_price": open_price,
            "stop_loss": stop_loss,
            "shares": raw_shares,
            "cost_amount": round(total_cost, 2),
            "fee": buy_fee,
            "unrealized_profit_pct": 0.0,
            "unrealized_profit_amount": 0.0,
            "regime": regime
        }
        account["positions"].append(pos_entry)
        existing_codes.add(code)

        buy_records.append({
            "code": code,
            "name": name,
            "shares": raw_shares,
            "buy_price": push_price,
            "cost_amount": total_cost,
            "pos_ratio": (total_cost / account.get("total_assets", INITIAL_CAPITAL)) * 100,
            "stop_loss": stop_loss,
            "strategy_tag": strategy_tag,
            "regime": regime
        })
        print(f"  🛒 [模拟买入] {code} {name} {raw_shares}股 @ ￥{push_price:.2f} | 占用现金: {total_cost:.2f}元 (仓位 {(total_cost / account.get('total_assets', INITIAL_CAPITAL))*100:.1f}%)")

    return buy_records


def update_account_realtime_valuation(account, live_price_map, zt_set, today_str=None):
    """
    盘中 Mark-to-Market 实时盯市资产重估函数
    - 每次推送（09:26/09:31/09:35/09:55）在完成买卖后立即调用
    - 实时刷新持仓个股最新价、市值、浮动盈亏
    - 动态计算账户持仓总市值、实时总资产、今日日内盈亏额/率、累计总收益额/率
    """
    if not today_str:
        today_str = datetime.now().strftime("%Y-%m-%d")

    pos_market_value = 0.0
    for pos in account.get("positions", []):
        code = str(pos.get("code") or "")
        shares = int(pos.get("shares", 0))
        buy_price = n(pos.get("buy_price"))
        cost_amount = n(pos.get("cost_amount"))

        live_info = live_price_map.get(code, {})
        cur_price = n(live_info.get("f2") or live_info.get("price") or pos.get("current_price") or buy_price)
        cur_chg = n(live_info.get("f3") if "f3" in live_info else (live_info.get("change") if "change" in live_info else 0.0))
        high_price = n(live_info.get("f15") or live_info.get("high") or cur_price)

        cur_market_val = shares * cur_price
        pos_market_value += cur_market_val

        pos["current_price"] = cur_price
        pos["market_value"] = round(cur_market_val, 2)
        pos["unrealized_profit_amount"] = round(cur_market_val - cost_amount, 2)
        pos["unrealized_profit_pct"] = round(((cur_price / buy_price) - 1) * 100, 2) if buy_price > 0 else 0.0
        pos["highest_price"] = max(n(pos.get("highest_price")), high_price, cur_price)
        pos["max_profit_pct"] = max(n(pos.get("max_profit_pct")), pos["unrealized_profit_pct"])
        pos["is_zt"] = bool((code in zt_set) or live_info.get("is_zt") or (cur_chg >= 9.85 and cur_price >= high_price))

    total_assets = round(account["cash"] + pos_market_value, 2)
    account["position_market_value"] = round(pos_market_value, 2)
    account["total_assets"] = total_assets

    # 获取前一交易日的总资产作为今日基准
    prev_history = [h for h in account.get("daily_history", []) if h.get("date") < today_str]
    prev_assets = prev_history[-1].get("total_assets", INITIAL_CAPITAL) if prev_history else INITIAL_CAPITAL

    daily_profit = round(total_assets - prev_assets, 2)
    daily_return_pct = round((daily_profit / prev_assets) * 100, 2) if prev_assets > 0 else 0.0
    total_profit = round(total_assets - INITIAL_CAPITAL, 2)
    total_return_pct = round((total_profit / INITIAL_CAPITAL) * 100, 2)

    account["daily_profit"] = daily_profit
    account["daily_return_pct"] = daily_return_pct
    account["total_profit"] = total_profit
    account["total_return_pct"] = total_return_pct

    return account


def settle_daily_account(account, live_price_map, zt_set, today_str=None):
    """
    15:30 每日收盘账户结算
    - 更新当前所有持仓市值
    - 计算账户总资产 = 可用现金 + 持仓总市值
    - 计算今日收益额与累计收益率
    - 记录到 daily_history
    """
    if not today_str:
        today_str = datetime.now().strftime("%Y-%m-%d")

    pos_market_value = 0.0
    for pos in account.get("positions", []):
        code = str(pos.get("code") or "")
        shares = int(pos.get("shares", 0))
        buy_price = n(pos.get("buy_price"))
        cost_amount = n(pos.get("cost_amount"))

        live_info = live_price_map.get(code, {})
        close_price = n(live_info.get("f2") or live_info.get("price") or pos.get("current_price") or buy_price)
        cur_chg = n(live_info.get("f3") if "f3" in live_info else (live_info.get("change") if "change" in live_info else 0.0))
        high_price = n(live_info.get("f15") or live_info.get("high") or close_price)
        cur_market_val = shares * close_price
        pos_market_value += cur_market_val

        pos["current_price"] = close_price
        pos["market_value"] = round(cur_market_val, 2)
        pos["unrealized_profit_amount"] = round(cur_market_val - cost_amount, 2)
        pos["unrealized_profit_pct"] = round(((close_price / buy_price) - 1) * 100, 2) if buy_price > 0 else 0.0
        pos["highest_price"] = max(n(pos.get("highest_price")), high_price, close_price)
        pos["max_profit_pct"] = max(n(pos.get("max_profit_pct")), pos["unrealized_profit_pct"])
        pos["is_zt"] = bool((code in zt_set) or live_info.get("is_zt") or (cur_chg >= 9.85))

    account["position_market_value"] = round(pos_market_value, 2)
    prev_assets = INITIAL_CAPITAL
    prev_history = [h for h in account.get("daily_history", []) if h.get("date") < today_str]
    if prev_history:
        prev_assets = prev_history[-1].get("total_assets", INITIAL_CAPITAL)

    new_total_assets = round(account["cash"] + pos_market_value, 2)
    daily_profit = round(new_total_assets - prev_assets, 2)
    daily_return_pct = round((daily_profit / prev_assets) * 100, 2) if prev_assets > 0 else 0.0
    total_profit = round(new_total_assets - INITIAL_CAPITAL, 2)
    total_return_pct = round((total_profit / INITIAL_CAPITAL) * 100, 2)

    account["total_assets"] = new_total_assets
    account["daily_profit"] = daily_profit
    account["daily_return_pct"] = daily_return_pct
    account["total_profit"] = total_profit
    account["total_return_pct"] = total_return_pct

    # 更新或追加今日日结记录
    history_entry = {
        "date": today_str,
        "total_assets": new_total_assets,
        "cash": account["cash"],
        "position_market_value": round(pos_market_value, 2),
        "daily_profit": daily_profit,
        "daily_return_pct": daily_return_pct,
        "total_profit": total_profit,
        "total_return_pct": total_return_pct,
        "position_count": len(account.get("positions", []))
    }

    # 替换当天已有记录或新增
    existing_idx = next((idx for idx, h in enumerate(account.get("daily_history", [])) if h.get("date") == today_str), None)
    if existing_idx is not None:
        account["daily_history"][existing_idx] = history_entry
    else:
        account["daily_history"].append(history_entry)

    save_account(account)

    # 同步日结记录到 SQLite 并自动刷新 Excel 报表
    try:
        from scalp_trade_db import record_daily_settlement, export_trades_to_excel
        record_daily_settlement(history_entry)
        export_trades_to_excel()
    except Exception:
        pass

    return history_entry
