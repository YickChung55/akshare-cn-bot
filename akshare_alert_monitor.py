import os
import sys
import time
import threading
import logging
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import akshare as ak
import pandas as pd
import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("akshare_monitor")

TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "")
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "60"))
ALERT_COOLDOWN_SECONDS = int(os.getenv("ALERT_COOLDOWN_SECONDS", "3600"))
ENABLE_EM = os.getenv("ENABLE_EM", "0") == "1"

DROP_THRESHOLDS: Dict[str, float] = {
    "上证指数": -2.0,
    "深证成指": -3.0,
    "恒生科技": -3.0,
    "科创50": -5.0,
}

A_SHARE_INDICES: Dict[str, str] = {
    "000001": "上证指数",
    "399001": "深证成指",
    "000688": "科创50",
}

ETF_TARGETS: List[Dict[str, Optional[str]]] = [
    {"code": "510210", "sina_symbol": "sh510210", "name": "上证指数ETF富国", "linked_threshold_key": "上证指数"},
    {"code": "159903", "sina_symbol": "sz159903", "name": "南方深证成份ETF", "linked_threshold_key": "深证成指"},
    {"code": "588000", "sina_symbol": "sh588000", "name": "华夏科创50ETF", "linked_threshold_key": "科创50"},
    {"code": "513180", "sina_symbol": "sh513180", "name": "华夏恒生科技ETF", "linked_threshold_key": "恒生科技"},
]

HK_INDICES: Dict[str, str] = {
    "HSTECH": "恒生科技",
}

# 预留 A 股个股列表（填入 6 位代码，如 "600519", "002594"）
A_SHARE_STOCKS: List[str] = []
STOCK_DEFAULT_DROP_THRESHOLD = -5.0

SINA_INDEX_OVERRIDES: Dict[str, str] = {
    "000001": "sh000001",
    "000688": "sh000688",
    "399001": "sz399001",
}

last_alert_ts: Dict[str, float] = {}
fetch_lock = threading.Lock()


def _to_sina_symbol(code: str) -> str:
    c = str(code).strip()
    if c in SINA_INDEX_OVERRIDES:
        return SINA_INDEX_OVERRIDES[c]
    if c.startswith(("sh", "sz", "SH", "SZ")):
        return c.lower()
    if c.startswith(("5", "6", "9")):
        return f"sh{c}"
    return f"sz{c}"


def send_telegram_message(text: str, chat_id: Optional[str] = None, reply_to_message_id: Optional[int] = None) -> bool:
    target_chat = str(chat_id or TG_CHAT_ID).strip()
    if not TG_BOT_TOKEN or not target_chat:
        logger.warning("未设置 TG_BOT_TOKEN 或 TG_CHAT_ID，仅打印消息：\n%s", text)
        return False
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": target_chat,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_to_message_id:
        payload["reply_to_message_id"] = reply_to_message_id
    try:
        resp = requests.post(url, json=payload, timeout=15)
        resp.raise_for_status()
        return True
    except Exception as exc:
        logger.error("Telegram 推送失败: %s", exc)
        return False


def get_bot_username() -> str:
    if not TG_BOT_TOKEN:
        return ""
    try:
        resp = requests.get(f"https://api.telegram.org/bot{TG_BOT_TOKEN}/getMe", timeout=10)
        resp.raise_for_status()
        data = resp.json()
        if data.get("ok"):
            return data["result"].get("username", "")
    except Exception as exc:
        logger.error("获取 Bot 用户名失败: %s", exc)
    return ""


def should_alert(key: str) -> bool:
    now = time.time()
    prev = last_alert_ts.get(key, 0.0)
    if now - prev >= ALERT_COOLDOWN_SECONDS:
        last_alert_ts[key] = now
        return True
    return False


def _extract_spot_rows(df: Optional[pd.DataFrame], targets: Dict[str, str], upper_code: bool = False) -> Dict[str, dict]:
    results: Dict[str, dict] = {}
    if df is None or df.empty:
        return results
    code_col = "代码" if "代码" in df.columns else (df.columns[1] if len(df.columns) > 1 else None)
    pct_col = "涨跌幅" if "涨跌幅" in df.columns else None
    price_col = "最新价" if "最新价" in df.columns else None
    if not code_col or not pct_col:
        return results

    series_code = df[code_col].astype(str).str.strip()
    if upper_code:
        series_code = series_code.str.upper()

    for code, label in targets.items():
        target_code = code.upper() if upper_code else str(code)
        matched = df[series_code == target_code]
        if not matched.empty:
            row = matched.iloc[0]
            results[label] = {
                "code": code,
                "price": float(row[price_col]) if price_col and pd.notna(row[price_col]) else None,
                "pct": float(row[pct_col]) if pd.notna(row[pct_col]) else None,
            }
    return results


def fetch_a_share_indices() -> Dict[str, dict]:
    results: Dict[str, dict] = {}
    if ENABLE_EM:
        for sym in ("上证系列指数", "深证系列指数"):
            try:
                df = ak.index_zh_spot_em(symbol=sym)
                results.update(_extract_spot_rows(df, A_SHARE_INDICES))
            except Exception as exc:
                logger.warning("index_zh_spot_em(%s) 失败: %s", sym, exc)

    if len(results) < len(A_SHARE_INDICES):
        try:
            df_sina = ak.index_zh_spot_sina()
            sina_map = {_to_sina_symbol(k): v for k, v in A_SHARE_INDICES.items()}
            sina_res = _extract_spot_rows(df_sina, sina_map)
            for label, info in sina_res.items():
                if label not in results or results[label].get("pct") is None:
                    results[label] = info
        except Exception as exc:
            logger.warning("index_zh_spot_sina 拉取失败: %s", exc)

    for code, label in A_SHARE_INDICES.items():
        if label not in results or results[label].get("pct") is None:
            sina_sym = _to_sina_symbol(code)
            try:
                df_d = ak.index_zh_daily_sina(symbol=sina_sym)
                parsed = _calc_pct_from_sina_hist(df_d)
                if parsed:
                    results[label] = {"code": code, **parsed}
            except Exception as exc:
                logger.warning("index_zh_daily_sina(%s) 失败: %s", sina_sym, exc)

    return results


def _calc_pct_from_sina_hist(df: Optional[pd.DataFrame]) -> Optional[dict]:
    if df is None or df.empty or "close" not in df.columns:
        return None
    closes = pd.to_numeric(df["close"], errors="coerce").dropna()
    if len(closes) < 2:
        return None
    last_close = float(closes.iloc[-1])
    prev_close = float(closes.iloc[-2])
    if prev_close == 0:
        return None
    pct = (last_close - prev_close) / prev_close * 100.0
    return {"price": last_close, "pct": pct}


def fetch_etf_quotes() -> Dict[str, dict]:
    results: Dict[str, dict] = {}
    for item in ETF_TARGETS:
        code = item["code"]
        name = item["name"]
        sina_sym = item.get("sina_symbol") or _to_sina_symbol(code)
        try:
            df = ak.fund_etf_hist_sina(symbol=sina_sym)
            parsed = _calc_pct_from_sina_hist(df)
            if parsed:
                results[name] = {
                    "code": code,
                    "linked_key": item.get("linked_threshold_key"),
                    **parsed,
                }
                continue
        except Exception as exc:
            logger.warning("fund_etf_hist_sina(%s) 失败: %s", sina_sym, exc)
        logger.error("拉取 ETF %s (%s) 行情失败", name, code)
    return results


def fetch_hk_indices() -> Dict[str, dict]:
    if ENABLE_EM:
        try:
            df = ak.index_hk_spot_em()
            res = _extract_spot_rows(df, HK_INDICES, upper_code=True)
            if res:
                return res
        except Exception as exc:
            logger.warning("index_hk_spot_em 失败: %s", exc)

    try:
        df_sina = ak.index_hk_spot_sina()
        res = _extract_spot_rows(df_sina, HK_INDICES, upper_code=True)
        if res:
            return res
    except Exception as exc:
        logger.error("index_hk_spot_sina 拉取失败: %s", exc)
    return {}


def fetch_a_share_stocks(stock_codes: List[str]) -> Dict[str, dict]:
    if not stock_codes:
        return {}
    results: Dict[str, dict] = {}
    for code in stock_codes:
        c = str(code).strip()
        sina_sym = _to_sina_symbol(c)
        try:
            df = ak.stock_zh_a_daily(symbol=sina_sym, adjust="")
            parsed = _calc_pct_from_sina_hist(df)
            if parsed:
                results[c] = {"name": c, **parsed}
        except Exception as exc:
            logger.warning("stock_zh_a_daily(%s) 失败: %s", sina_sym, exc)
    return results


def collect_market_data() -> Tuple[Dict[str, dict], Dict[str, dict], Dict[str, dict]]:
    with fetch_lock:
        a_idx = fetch_a_share_indices()
        hk_idx = fetch_hk_indices()
        etfs = fetch_etf_quotes()
        stocks = fetch_a_share_stocks(A_SHARE_STOCKS)
    return {**a_idx, **hk_idx}, etfs, stocks


def format_snapshot_report(all_indices: Dict[str, dict], etfs: Dict[str, dict], stocks: Dict[str, dict]) -> str:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [f"📊 <b>[A股/港股] 实时行情快照</b>（{now_str}）\n"]

    lines.append("<b>【核心指数】</b>")
    for name in ("上证指数", "深证成指", "科创50", "恒生科技"):
        info = all_indices.get(name)
        if info and info.get("pct") is not None:
            price_str = f"{info['price']:.2f}" if info.get("price") is not None else "N/A"
            icon = "🟢" if info["pct"] < 0 else ("🔴" if info["pct"] > 0 else "⚪")
            lines.append(f"{icon} {name}：<code>{price_str}</code> (<b>{info['pct']:+.2f}%</b>)")
        else:
            lines.append(f"⚪ {name}：暂无数据")

    lines.append("\n<b>【跟踪场内 ETF】</b>")
    for item in ETF_TARGETS:
        name = item["name"]
        info = etfs.get(name)
        if info and info.get("pct") is not None:
            price_str = f"{info['price']:.4f}" if info.get("price") is not None else "N/A"
            icon = "🟢" if info["pct"] < 0 else ("🔴" if info["pct"] > 0 else "⚪")
            lines.append(f"{icon} {name} ({info['code']})：<code>{price_str}</code> (<b>{info['pct']:+.2f}%</b>)")
        else:
            lines.append(f"⚪ {name} ({item['code']})：暂无数据")

    if stocks:
        lines.append("\n<b>【自选个股】</b>")
        for code, info in stocks.items():
            if info.get("pct") is not None:
                price_str = f"{info['price']:.2f}" if info.get("price") is not None else "N/A"
                icon = "🟢" if info["pct"] < 0 else ("🔴" if info["pct"] > 0 else "⚪")
                lines.append(f"{icon} {info['name']} ({code})：<code>{price_str}</code> (<b>{info['pct']:+.2f}%</b>)")

    return "\n".join(lines)


def evaluate_and_notify(force_test_msg: bool = False) -> None:
    all_indices, etfs, stocks = collect_market_data()
    alerts: List[str] = []

    for name, threshold in DROP_THRESHOLDS.items():
        info = all_indices.get(name)
        if not info or info.get("pct") is None:
            continue
        pct = info["pct"]
        if pct < threshold and should_alert(f"idx_{name}"):
            price_str = f"{info['price']:.2f}" if info.get("price") is not None else "N/A"
            alerts.append(
                f"🔻 <b>{name}</b> ({info['code']}) 跌幅超阈值\n"
                f"最新：{price_str} | 涨跌幅：<b>{pct:.2f}%</b>（阈值：{threshold:.1f}%）"
            )

    for etf_name, info in etfs.items():
        if info.get("pct") is None:
            continue
        linked_key = info.get("linked_key")
        threshold = DROP_THRESHOLDS.get(linked_key) if linked_key else None
        if threshold is not None and info["pct"] < threshold and should_alert(f"etf_{etf_name}"):
            price_str = f"{info['price']:.4f}" if info.get("price") is not None else "N/A"
            alerts.append(
                f"📉 <b>{etf_name}</b> ({info['code']}) 跌幅超对应阈值\n"
                f"最新：{price_str} | 涨跌幅：<b>{info['pct']:.2f}%</b>（关联 {linked_key} 阈值：{threshold:.1f}%）"
            )

    for code, info in stocks.items():
        if info.get("pct") is not None and info["pct"] < STOCK_DEFAULT_DROP_THRESHOLD:
            if should_alert(f"stk_{code}"):
                price_str = f"{info['price']:.2f}" if info.get("price") is not None else "N/A"
                alerts.append(
                    f"⚠️ <b>{info['name']}</b> ({code}) 个股跌幅超阈值\n"
                    f"最新：{price_str} | 涨跌幅：<b>{info['pct']:.2f}%</b>（阈值：{STOCK_DEFAULT_DROP_THRESHOLD:.1f}%）"
                )

    summary_parts = []
    for k, v in all_indices.items():
        if v.get("pct") is not None:
            summary_parts.append(f"{k}:{v['pct']:+.2f}%")
    for k, v in etfs.items():
        if v.get("pct") is not None:
            summary_parts.append(f"{k}:{v['pct']:+.2f}%")
    if summary_parts:
        logger.info("行情快照 -> %s", " | ".join(summary_parts))
    else:
        logger.warning("本次未获取到任何有效行情字段，请检查网络或 AKShare 接口状态")

    if force_test_msg:
        send_telegram_message(format_snapshot_report(all_indices, etfs, stocks))
        return

    if alerts:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        msg = f"🚨 <b>[A股/港股] 市场跌幅预警</b>（{now_str}）\n\n" + "\n\n".join(alerts)
        send_telegram_message(msg)


def telegram_command_listener() -> None:
    """监听群组中 @机器人 或 /now@机器人 的主动查询指令"""
    if not TG_BOT_TOKEN:
        logger.warning("未配置 TG_BOT_TOKEN，跳过 Telegram 指令监听线程")
        return

    bot_username = get_bot_username() or "AsharesETF_bot"
    if bot_username.lower() != "ashares etf_bot".replace(" ", ""):
        bot_username = "AsharesETF_bot"
    mention_tag = f"@{bot_username.lower()}" if bot_username else ""
    logger.info("启动 Telegram 指令监听线程（Bot: %s）", mention_tag or "未知")

    offset = 0
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/getUpdates"

    # 启动时先跳过历史积压未读消息，只响应启动后的新指令
    try:
        init_resp = requests.get(url, params={"timeout": 1, "offset": -1}, timeout=10).json()
        if init_resp.get("ok") and init_resp.get("result"):
            offset = init_resp["result"][-1]["update_id"] + 1
    except Exception:
        pass

    while True:
        try:
            resp = requests.get(
                url,
                params={"timeout": 30, "offset": offset, "allowed_updates": '["message"]'},
                timeout=35,
            )
            data = resp.json()
            if not data.get("ok"):
                time.sleep(5)
                continue

            for upd in data.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message")
                if not msg or "text" not in msg:
                    continue

                chat_id = str(msg["chat"]["id"])
                chat_type = msg["chat"].get("type", "")
                text = msg["text"].strip()
                text_lower = text.lower()
                msg_id = msg.get("message_id")

                # 仅响应配置的群组（或私聊）
                if TG_CHAT_ID and chat_id != str(TG_CHAT_ID).strip() and chat_type != "private":
                    continue

                # 群聊必须明确 @当前机器人 或使用 /cmd@当前机器人，避免和同群其他机器人冲突
                is_mentioned = bool(mention_tag and mention_tag in text_lower)
                if chat_type != "private" and not is_mentioned:
                    continue

                cleaned = text_lower.replace(mention_tag, "").strip() if mention_tag else text_lower
                if chat_type != "private" or cleaned in ("", "/now", "now", "/status", "status", "行情", "查询", "快照", "/start", "/help"):
                    logger.info("收到主动查询指令（chat=%s, text=%s），正在拉取快照...", chat_id, text)
                    all_indices, etfs, stocks = collect_market_data()
                    report = format_snapshot_report(all_indices, etfs, stocks)
                    send_telegram_message(report, chat_id=chat_id, reply_to_message_id=msg_id)

        except Exception as exc:
            logger.warning("Telegram 指令轮询异常: %s", exc)
            time.sleep(5)


def main() -> None:
    once = "--once" in sys.argv
    test_tg = "--test-tg" in sys.argv
    logger.info("启动 AKShare 监控（once=%s, test_tg=%s, enable_em=%s）", once, test_tg, ENABLE_EM)

    if once:
        evaluate_and_notify(force_test_msg=test_tg)
        return

    cmd_thread = threading.Thread(target=telegram_command_listener, daemon=True)
    cmd_thread.start()

    while True:
        try:
            evaluate_and_notify(force_test_msg=False)
        except Exception as exc:
            logger.exception("监控循环发生未预期异常: %s", exc)
        time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
