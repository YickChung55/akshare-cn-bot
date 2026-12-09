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
    if c.upper() == "HSTECH" or c.upper() == "HKHSTECH":
        return "hkHSTECH"
    if c.startswith(("sh", "sz", "hk", "SH", "SZ", "HK")):
        return c.lower() if not c.startswith(("hk", "HK")) else "hk" + c[2:]
    if c.startswith(("5", "6", "9")):
        return f"sh{c}"
    return f"sz{c}"


def _fetch_tencent_quotes(symbols: List[str]) -> Dict[str, dict]:
    """通过腾讯实时行情接口批量拉取盘中最新价、昨收、涨跌幅与时间戳"""
    if not symbols:
        return {}
    out: Dict[str, dict] = {}
    url = "https://qt.gtimg.cn/q=" + ",".join(symbols)
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        resp.encoding = "gbk"
        for line in resp.text.strip().splitlines():
            if "=" not in line or not line.strip().endswith(";"):
                continue
            left, right = line.split("=", 1)
            sym_key = left.replace("v_", "").strip()
            raw_val = right.strip().strip(";").strip('"')
            parts = raw_val.split("~")
            if len(parts) < 33:
                continue
            # parts[2]: 名称, parts[3]: 最新价, parts[4]: 昨收, parts[30]: 时间戳(YYYYMMDDHHMMSS), parts[32]: 涨跌幅(%)
            price = float(parts[3]) if parts[3] not in ("", "0.00") else None
            prev_close = float(parts[4]) if parts[4] not in ("", "0.00") else None
            pct: Optional[float] = None
            if parts[32] not in ("",):
                try:
                    pct = float(parts[32])
                except ValueError:
                    pct = None
            if pct is None and price is not None and prev_close:
                pct = (price - prev_close) / prev_close * 100.0
            ts_raw = parts[30].strip()
            quote_time = ""
            if len(ts_raw) >= 14 and ts_raw[:14].isdigit():
                quote_time = f"{ts_raw[0:4]}-{ts_raw[4:6]}-{ts_raw[6:8]} {ts_raw[8:10]}:{ts_raw[10:12]}:{ts_raw[12:14]}"
            elif len(ts_raw) >= 8 and ts_raw[:8].isdigit():
                quote_time = f"{ts_raw[0:4]}-{ts_raw[4:6]}-{ts_raw[6:8]}"
            out[sym_key] = {
                "name": parts[2].strip(),
                "price": price,
                "pct": pct,
                "quote_time": quote_time,
            }
    except Exception as exc:
        logger.warning("腾讯实时行情接口拉取失败: %s", exc)
    return out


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
                "quote_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
    return results


def fetch_a_share_indices() -> Dict[str, dict]:
    """优先拉取盘中实时行情（腾讯实时 -> AKShare 新浪实时 -> 东财实时）"""
    results: Dict[str, dict] = {}

    sym_to_target = {_to_sina_symbol(code): (code, label) for code, label in A_SHARE_INDICES.items()}
    qq_res = _fetch_tencent_quotes(list(sym_to_target.keys()))
    for sym, (code, label) in sym_to_target.items():
        q = qq_res.get(sym)
        if q and q.get("pct") is not None:
            results[label] = {
                "code": code,
                "price": q.get("price"),
                "pct": q.get("pct"),
                "quote_time": q.get("quote_time", ""),
            }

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

    if ENABLE_EM and len(results) < len(A_SHARE_INDICES):
        for sym in ("上证系列指数", "深证系列指数"):
            try:
                df = ak.index_zh_spot_em(symbol=sym)
                em_res = _extract_spot_rows(df, A_SHARE_INDICES)
                for label, info in em_res.items():
                    if label not in results or results[label].get("pct") is None:
                        results[label] = info
            except Exception as exc:
                logger.warning("index_zh_spot_em(%s) 失败: %s", sym, exc)

    return results


def fetch_etf_quotes() -> Dict[str, dict]:
    """拉取场内 ETF 盘中实时行情（优先腾讯实时 -> AKShare ETF 实时）"""
    results: Dict[str, dict] = {}
    sym_to_item = {}
    for item in ETF_TARGETS:
        sym = item.get("sina_symbol") or _to_sina_symbol(item["code"])
        sym_to_item[sym] = item

    qq_res = _fetch_tencent_quotes(list(sym_to_item.keys()))
    for sym, item in sym_to_item.items():
        q = qq_res.get(sym)
        if q and q.get("pct") is not None:
            results[item["name"]] = {
                "code": item["code"],
                "linked_key": item.get("linked_threshold_key"),
                "price": q.get("price"),
                "pct": q.get("pct"),
                "quote_time": q.get("quote_time", ""),
            }

    if len(results) < len(ETF_TARGETS):
        try:
            df_etf = ak.fund_etf_category_sina(symbol="ETF基金")
            target_map = {item["code"]: item["name"] for item in ETF_TARGETS}
            meta_map = {item["name"]: item for item in ETF_TARGETS}
            sina_etf = _extract_spot_rows(df_etf, target_map)
            for name, info in sina_etf.items():
                if name not in results or results[name].get("pct") is None:
                    results[name] = {
                        **info,
                        "linked_key": meta_map[name].get("linked_threshold_key"),
                    }
        except Exception as exc:
            logger.warning("fund_etf_category_sina 拉取失败: %s", exc)

    return results


def fetch_hk_indices() -> Dict[str, dict]:
    """拉取港股指数盘中实时行情（优先腾讯实时 -> AKShare 新浪港股实时 -> 东财港股实时）"""
    qq_res = _fetch_tencent_quotes(["hkHSTECH"])
    q = qq_res.get("hkHSTECH")
    if q and q.get("pct") is not None:
        return {
            "恒生科技": {
                "code": "HSTECH",
                "price": q.get("price"),
                "pct": q.get("pct"),
                "quote_time": q.get("quote_time", ""),
            }
        }

    try:
        df_sina = ak.index_hk_spot_sina()
        res = _extract_spot_rows(df_sina, HK_INDICES, upper_code=True)
        if res:
            return res
    except Exception as exc:
        logger.warning("index_hk_spot_sina 拉取失败: %s", exc)

    if ENABLE_EM:
        try:
            df = ak.index_hk_spot_em()
            res = _extract_spot_rows(df, HK_INDICES, upper_code=True)
            if res:
                return res
        except Exception as exc:
            logger.warning("index_hk_spot_em 失败: %s", exc)

    return {}


def fetch_a_share_stocks(stock_codes: List[str]) -> Dict[str, dict]:
    """拉取 A 股自选个股盘中实时行情（预留接口）"""
    if not stock_codes:
        return {}
    results: Dict[str, dict] = {}
    sym_to_code = {_to_sina_symbol(c): str(c).strip() for c in stock_codes}
    qq_res = _fetch_tencent_quotes(list(sym_to_code.keys()))
    for sym, code in sym_to_code.items():
        q = qq_res.get(sym)
        if q and q.get("pct") is not None:
            results[code] = {
                "name": q.get("name") or code,
                "price": q.get("price"),
                "pct": q.get("pct"),
                "quote_time": q.get("quote_time", ""),
            }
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
    quote_times = []
    for d in (all_indices, etfs, stocks):
        for v in d.values():
            if v.get("quote_time"):
                quote_times.append(v["quote_time"])
    latest_qtime = max(quote_times) if quote_times else now_str

    lines = [
        f"📊 <b>[A股/港股] 盘中实时行情快照</b>",
        f"行情时间：<code>{latest_qtime}</code> | 推送时间：<code>{now_str}</code>\n",
    ]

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
    quote_times = []
    for d in (all_indices, etfs, stocks):
        for v in d.values():
            if v.get("quote_time"):
                quote_times.append(v["quote_time"])
    latest_qtime = max(quote_times) if quote_times else "未知时间"

    for k, v in all_indices.items():
        if v.get("pct") is not None:
            summary_parts.append(f"{k}:{v['pct']:+.2f}%")
    for k, v in etfs.items():
        if v.get("pct") is not None:
            summary_parts.append(f"{k}:{v['pct']:+.2f}%")
    if summary_parts:
        logger.info("行情快照 [%s] -> %s", latest_qtime, " | ".join(summary_parts))
    else:
        logger.warning("本次未获取到任何有效行情字段，请检查网络或行情接口状态")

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
    mention_tag = f"@{bot_username.lower()}" if bot_username else ""
    logger.info("启动 Telegram 指令监听线程（Bot: %s）", mention_tag or "未知")

    offset = 0
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/getUpdates"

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

                if TG_CHAT_ID and chat_id != str(TG_CHAT_ID).strip() and chat_type != "private":
                    continue

                is_mentioned = bool(mention_tag and mention_tag in text_lower)
                if chat_type != "private" and not is_mentioned:
                    continue

                cleaned = text_lower.replace(mention_tag, "").strip() if mention_tag else text_lower
                if chat_type != "private" or cleaned in ("", "/now", "now", "/status", "status", "行情", "查询", "快照", "/start", "/help"):
                    logger.info("收到主动查询指令（chat=%s, text=%s），正在拉取实时快照...", chat_id, text)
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
