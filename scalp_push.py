"""
短线决策台定时推送入口脚本 (Scalp Push Entrypoint) - 策略2 (超短打板·龙头接力)
4 阶早盘超短进攻战阵 + 1 阶尾盘观察：
- 09:25:30 竞价爆量 (`stage="auction"`): 竞价抢筹首板选股 + 昨日持仓竞价预警
- 09:31:00 极速秒板 (`stage="instant"`): 开盘60秒闪电封板突击
- 09:40:00 弱转强反包 (`stage="confirm"`): 10分钟分歧洗盘后转一致冲板
- 09:50:00 换手大龙回封 (`stage="settle"`): 充分换手真龙回封确认收官
- 14:30:00 尾盘观察 (`stage="afternoon"`): 尾盘备用观察（配额为0，仅盯盘不买）
"""
import os
import sys
import argparse
from datetime import datetime
from utils.feishu_notifier import FeishuNotifier
from scalp_decision_engine import (
    analyze_scalp_market_v2, build_scalp_feishu_card_v2, get_stage_pushed_stocks
)
from scalp_account_manager import (
    load_account, save_account, check_and_execute_sells, execute_stage_buys,
    update_account_realtime_valuation
)
from utils.trade_date_utils import is_trading_day

DEFAULT_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/186dde11-c61e-47bf-aa54-18514c9dbecb"


def get_feishu_webhook():
    """获取飞书 Webhook 地址"""
    webhook = os.environ.get("FEISHU_WEBHOOK")
    if webhook:
        return webhook

    try:
        import yaml
        config_path = "config/config.yaml"
        if os.path.exists(config_path):
            with open(config_path, "r", encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
            webhook = cfg.get("feishu", {}).get("webhook_url")
            if webhook:
                return webhook
    except Exception:
        pass

    return DEFAULT_WEBHOOK


STAGE_NAME_MAP = {
    "auction": "早盘竞价首板 (09:25:30 爆量抢筹)",
    "instant": "开盘极速秒板 (09:31:00 闪电封死)",
    "confirm": "弱转强反包冲板 (09:40:00 分歧转一致)",
    "settle": "换手大龙回封 (09:50:00 龙头收官)",
    "afternoon": "尾盘备用观察 (14:30 仅盯盘不买)"
}

STAGE_TIME_WINDOWS = {
    "auction": ("09:15", "09:32"),
    "instant": ("09:30", "09:38"),
    "confirm": ("09:36", "09:48"),
    "settle":  ("09:46", "10:15"),
    "afternoon": ("14:15", "14:55")
}


def run_scalp_push(stage="auction", is_demo=False, force=False):
    """
    执行短线决策台 V2 推送与 10万模拟账户联动
    stage: 'auction' (09:25:30) | 'instant' (09:31:00) | 'confirm' (09:40:00) | 'settle' (09:50:00) | 'afternoon' (14:30:00)
    """
    today_str = datetime.now().strftime("%Y-%m-%d")
    stage_label = STAGE_NAME_MAP.get(stage, stage)
    print(f"🚀 开始执行短线决策台 V2 推送 [{stage_label}] - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    # 交易日校验 (演示模式或强制模式跳过)
    if not is_demo and not force:
        if not is_trading_day(today_str):
            print(f"☕ 今天 {today_str} 不是交易日，短线决策台跳过推送。")
            return True

        # 时段运行时间窗口校验（防止 GitHub Actions 延迟或外部误触在非对应时段覆盖早盘数据）
        window = STAGE_TIME_WINDOWS.get(stage)
        if window:
            cur_hm = datetime.now().strftime("%H:%M")
            start_t, end_t = window
            if not (start_t <= cur_hm <= end_t):
                print(f"⏰ [时间窗口拦截] 当前时间 {cur_hm} 不在阶段【{stage_label}】允许的时间窗口 ({start_t} ~ {end_t}) 内，跳过执行以防污染记录。")
                return True

    webhook_url = get_feishu_webhook()
    notifier = FeishuNotifier(webhook_url)

    print(f"  📊 正在运行 V2 量化多因子与多战法计算引擎 (阶段: {stage})...")
    res = analyze_scalp_market_v2(stage=stage, is_demo=is_demo)

    qualified_cnt = res.get("summary", {}).get("qualified_count", 0)
    total_cnt = res.get("summary", {}).get("total_count", 0)
    print(f"  ✓ 分析完成: 全市场扫描 {total_cnt} 只，合格优选 {qualified_cnt} 只，市场处于【{res.get('regime')}】模式")

    # 提取真正上榜推荐的标的
    observe_confirm = stage == "confirm" and not is_demo and not force
    eligible_for_shadow = [] if observe_confirm else None
    pushed_stocks = get_stage_pushed_stocks(res, stage=stage, eligible_for_shadow=eligible_for_shadow)

    # ── 1. 模拟账户操作：处理昨日持仓处置 (T+1 卖出/预警) ──
    account = load_account()
    raw_map = res.get("raw_price_map", {})
    analyzed_map = {str(s["code"]): s for s in res.get("stocks", [])}
    live_price_map = {**raw_map, **analyzed_map}
    zt_set = res.get("zt_set") or {str(s["code"]) for s in res.get("stocks", []) if s.get("is_zt", False)}

    sell_actions = check_and_execute_sells(account, live_price_map, zt_set, stage=stage, today_str=today_str)

    # ── 2. 模拟账户操作：今日推荐新标的模拟分仓买入 ──
    regime = res.get("regime", "中性")
    buy_records = execute_stage_buys(account, pushed_stocks, stage=stage, today_str=today_str, regime=regime)

    # ── 3. 盘中盯市资产重估：实时计算持仓市值、总资产、今日盈亏与累计收益 ──
    account = update_account_realtime_valuation(account, live_price_map, zt_set, today_str=today_str)

    # 保存账户最新状态
    save_account(account)

    # 保存阶段推送记录以供收盘 15:30 自动复盘及 SQLite 存档
    try:
        from scalp_daily_review import save_stage_push_record
        save_stage_push_record(stage, pushed_stocks, res=res, date_str=today_str, force=force)
        from scalp_trade_db import record_push_signals
        record_push_signals(stage, pushed_stocks, date_str=today_str, force=force)
    except Exception as e:
        print(f"  ⚠️ 保存推送记录异常: {e}")

    # ── 3. 构建飞书交互式卡片 ──
    card_json = build_scalp_feishu_card_v2(
        res,
        stage=stage,
        pushed_stocks=pushed_stocks,
        sell_actions=sell_actions,
        buy_records=buy_records,
        account_data=account
    )

    # 发送推送，并在 finally 中执行 09:40 旁路影子记录（不阻塞飞书推送）
    try:
        return _send_stage_push(
            notifier, card_json, stage_label, today_str, res, account, pushed_stocks, sell_actions
        )
    finally:
        if observe_confirm:
            try:
                from scalp_confirm_shadow import record_shadow
                record_shadow(today_str, pushed_stocks, eligible_for_shadow)
            except Exception as exc:
                print(f"  ⚠️ 09:40 旁路影子快照记录失败: {exc}")


def _send_stage_push(notifier, card_json, stage_label, today_str, res, account, pushed_stocks, sell_actions):
    print("  📤 正在向飞书推送卡片...")
    success = notifier.send_card(card_json)
    if success:
        print("  🎉 飞书卡片推送成功！")
        return True
    else:
        print("  ⚠️ 卡片推送失败，尝试降级文本推送...")
        text_lines = [
            f"⚡ 短线决策台 {stage_label} ({today_str})",
            f"市场状态: {res.get('regime')}模式 | 优选标的: {len(pushed_stocks)}只",
            f"模拟账户: 总资产 ￥{account.get('total_assets', 100000.0):,.2f} | 现金 ￥{account.get('cash', 100000.0):,.2f}",
            ""
        ]
        if sell_actions:
            text_lines.append("📦 【持仓处置指引】")
            for sa in sell_actions:
                text_lines.append(f"• {sa['code']} {sa['name']}: {sa['action']} - {sa['reason']}")
            text_lines.append("")

        text_lines.append("🎯 【今日选股推荐】")
        for s in pushed_stocks:
            text_lines.append(f"🟢 {s['code']} {s['name']} (￥{s['price']:.2f} {s['change']:+.2f}%) - {s['grade']}级 {s['score']}分")
            if s.get("watch_only"):
                text_lines.append(f"   仅观察：{s['entry_block_reason']}")
            text_lines.append(f"   战法: {s['strategy_tag']} | 买入参考: ￥{s['push_price']:.2f} | 止损: ￥{s['stop_loss']:.2f}")

        return notifier.send_text("\n".join(text_lines))


def main():
    parser = argparse.ArgumentParser(description="短线决策台飞书自动推送脚本")
    parser.add_argument("--stage", choices=["auction", "instant", "confirm", "settle", "afternoon"], default="auction",
                        help="推送阶段: auction(09:25:30 竞价首板), instant(09:31:00 极速秒板), confirm(09:40:00 弱转强反包), settle(09:50:00 换手大龙回封), afternoon(14:30 尾盘备用观察)")
    parser.add_argument("--demo", action="store_true", help="使用演示模拟数据运行（非交易日测试）")
    parser.add_argument("--force", action="store_true", help="忽略交易日判断强制执行")

    args = parser.parse_args()
    success = run_scalp_push(stage=args.stage, is_demo=args.demo, force=args.force)
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
