#!/usr/bin/env python3
"""
Polymarket 自动交易系统 v4 - 目标: $14 → $10,000 (一周)
核心策略变化:
1. 卖掉长期持仓, 释放资金
2. 只做短期确定性盘 (<3天到期, 高edge)
3. 集中火力, 最多3个仓位, 单仓最大70%
4. 快速复利: 结算→立即再投
5. 加密价格套利仍然是主要edge来源
"""
import sys
import json
import time
import math
import re
import requests
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

# === 配置 ===
PROXY_URL = "http://user:pass@your-proxy:port"
PROXIES = {"https": PROXY_URL, "http": PROXY_URL}

TG_TOKEN = "YOUR_TG_BOT_TOKEN"
TG_CHAT_ID = "YOUR_TG_CHAT_ID"

GAMMA_API = "https://gamma-api.polymarket.com"
DATA_API = "https://data-api.polymarket.com"
CLOB_API = "https://clob.polymarket.com"
PRIVATE_KEY = "YOUR_PRIVATE_KEY"
WALLET = "YOUR_WALLET_ADDRESS"
CHAIN_ID = 137

DATA_DIR = Path("/root/polymarket_data")
DATA_DIR.mkdir(exist_ok=True)
TRADES_FILE = DATA_DIR / "trades.json"
CONFIG_FILE = DATA_DIR / "config.json"
SELL_LOG = DATA_DIR / "sells.json"

INITIAL_CAPITAL = 14.0
TARGET = 500.0

# v5: 全仓模式 - $12→$500
def get_phase_params(capital):
    if capital < 100:
        return {
            "phase": 1, "name": "全仓复利",
            "max_position_pct": 0.95,  # 几乎全仓
            "kelly_fraction": 0.90,
            "min_edge": 0.05,
            "max_positions": 1,  # 一次只做一个盘
        }
    elif capital < 500:
        return {
            "phase": 2, "name": "快速增长",
            "max_position_pct": 0.80,
            "kelly_fraction": 0.70,
            "min_edge": 0.04,
            "max_positions": 2,
        }
    elif capital < 5000:
        return {
            "phase": 3, "name": "稳步扩张",
            "max_position_pct": 0.35,
            "kelly_fraction": 0.30,
            "min_edge": 0.04,
            "max_positions": 5,
        }
    else:
        return {
            "phase": 4, "name": "冲刺终点",
            "max_position_pct": 0.25,
            "kelly_fraction": 0.25,
            "min_edge": 0.05,
            "max_positions": 6,
        }

# === 全局 session ===
_session = None
def get_session():
    global _session
    if _session is None:
        _session = requests.Session()
        _session.proxies.update(PROXIES)
        _session.timeout = 15
    return _session

def log(msg):
    ts = datetime.now().strftime('%H:%M:%S')
    print(f"[{ts}] {msg}", flush=True)

def tg_send(msg):
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": msg, "parse_mode": "HTML"},
            timeout=10,
        )
    except:
        pass

# === 数据持久化 ===
def load_json(path, default=None):
    if path.exists():
        with open(path) as f:
            return json.load(f)
    return default if default is not None else {}

def save_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

def load_config():
    return load_json(CONFIG_FILE, {"total_trades": 0, "total_wins": 0, "total_pnl": 0.0, "win_rate": 0.5})

def save_config(cfg):
    save_json(CONFIG_FILE, cfg)

def load_trades():
    return load_json(TRADES_FILE, [])

def save_trades(trades):
    save_json(TRADES_FILE, trades)

# === 余额查询 ===
def check_balance():
    try:
        rpc = "https://polygon-bor-rpc.publicnode.com"
        usdc_e = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
        calldata = "0x70a08231" + "000000000000000000000000" + WALLET[2:].lower()
        s = get_session()
        r = s.post(rpc, json={
            "jsonrpc": "2.0", "method": "eth_call",
            "params": [{"to": usdc_e, "data": calldata}, "latest"], "id": 1
        })
        usdc_bal = int(r.json()["result"], 16) / 1e6
        r2 = s.post(rpc, json={
            "jsonrpc": "2.0", "method": "eth_getBalance",
            "params": [WALLET, "latest"], "id": 2
        })
        pol_bal = int(r2.json()["result"], 16) / 1e18
        return {"usdc": usdc_bal, "pol": pol_bal}
    except:
        return {"usdc": 0, "pol": 0}

# === 链上持仓 ===
def fetch_positions():
    try:
        s = get_session()
        r = s.get(f"{DATA_API}/positions", params={"user": WALLET.lower()})
        r.raise_for_status()
        return r.json() if isinstance(r.json(), list) else []
    except:
        return []

# === 实时加密价格 ===
def get_crypto_prices():
    try:
        r = requests.get(
            "https://min-api.cryptocompare.com/data/pricemulti",
            params={"fsyms": "BTC,ETH,SOL,XRP,DOGE,ADA,AVAX,LINK,DOT,MATIC", "tsyms": "USD"},
            timeout=8,
        )
        data = r.json()
        return {k: v["USD"] for k, v in data.items()}
    except:
        try:
            r = requests.get(
                "https://api.coingecko.com/api/v3/simple/price",
                params={"ids": "bitcoin,ethereum,solana,ripple,dogecoin", "vs_currencies": "usd"},
                timeout=8,
            )
            data = r.json()
            return {
                "BTC": data.get("bitcoin", {}).get("usd", 0),
                "ETH": data.get("ethereum", {}).get("usd", 0),
                "SOL": data.get("solana", {}).get("usd", 0),
                "XRP": data.get("ripple", {}).get("usd", 0),
                "DOGE": data.get("dogecoin", {}).get("usd", 0),
            }
        except:
            return {}

# === 市场扫描 (扩大范围) ===
def fetch_markets(limit=500):
    s = get_session()
    markets = []
    seen = set()
    for order_by in ["volume", "liquidity", "startDate"]:
        for offset in [0, 100, 200]:
            try:
                resp = s.get(f"{GAMMA_API}/markets", params={
                    "active": "true", "closed": "false",
                    "limit": 100, "offset": offset,
                    "order": order_by, "ascending": "false",
                })
                for m in resp.json():
                    mid = m.get("id", "")
                    if mid not in seen:
                        seen.add(mid)
                        markets.append(m)
            except:
                pass
    return markets

def parse_market(m):
    prices_raw = m.get("outcomePrices", "[]")
    try:
        prices = [float(p) for p in json.loads(prices_raw)] if isinstance(prices_raw, str) else [float(p) for p in prices_raw]
    except:
        return None
    if len(prices) < 2:
        return None
    tokens_raw = m.get("clobTokenIds", "[]")
    try:
        tokens = json.loads(tokens_raw) if isinstance(tokens_raw, str) else tokens_raw
    except:
        return None
    if not tokens or len(tokens) < 2:
        return None

    end_str = m.get("endDate", "")
    try:
        end_dt = datetime.fromisoformat(end_str.replace("Z", "+00:00")) if end_str else None
        days_left = (end_dt.replace(tzinfo=None) - datetime.now()).total_seconds() / 86400 if end_dt else 999
    except:
        days_left = 999

    return {
        "id": m.get("id", ""),
        "question": m.get("question", ""),
        "slug": m.get("slug", ""),
        "p_yes": prices[0],
        "p_no": prices[1],
        "volume": float(m.get("volumeNum", 0) or 0),
        "liquidity": float(m.get("liquidityNum", 0) or 0),
        "end_date": end_str,
        "days_left": days_left,
        "price_change": float(m.get("oneHourPriceChange", 0) or 0),
        "token_yes": tokens[0],
        "token_no": tokens[1],
        "tick_size": float(m.get("orderPriceMinTickSize", 0.01) or 0.01),
    }

# ========================================
# 信号引擎 v4 - 优先短期确定性
# ========================================

def crypto_price_signals(markets, crypto_prices):
    """策略1: 加密价格盘套利 - 最大edge来源"""
    signals = []
    if not crypto_prices:
        return signals

    parsed = [p for p in (parse_market(m) for m in markets) if p]

    for p in parsed:
        q = p["question"].lower()
        if p["liquidity"] < 300:
            continue

        for coin, cur_price in crypto_prices.items():
            coin_lower = coin.lower()
            names = {"BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana", "XRP": "xrp",
                     "DOGE": "dogecoin", "ADA": "cardano", "AVAX": "avalanche",
                     "LINK": "chainlink", "DOT": "polkadot", "MATIC": "polygon"}
            if coin_lower not in q and coin not in q and names.get(coin, "").lower() not in q:
                continue

            price_match = re.search(r'\$([0-9,]+(?:\.\d+)?)', p["question"])
            if not price_match:
                continue
            target_price = float(price_match.group(1).replace(",", ""))
            if target_price <= 0:
                continue

            is_above = any(w in q for w in ["above", "reach", "hit", "over", "exceed"])
            is_below = any(w in q for w in ["below", "dip", "under", "drop", "fall"])
            if not is_above and not is_below:
                continue

            pct_diff = (cur_price - target_price) / target_price
            days_left = max(p["days_left"], 0.1)

            if is_above:
                if pct_diff > 0:
                    # 已经在目标价以上
                    buffer_pct = pct_diff * 100
                    if days_left <= 0.5 and buffer_pct > 1.5:
                        est_prob = 0.96
                    elif days_left <= 1 and buffer_pct > 2:
                        est_prob = 0.95
                    elif days_left <= 1 and buffer_pct > 0.5:
                        est_prob = 0.88
                    elif days_left <= 2 and buffer_pct > 3:
                        est_prob = 0.90
                    elif days_left <= 3 and buffer_pct > 5:
                        est_prob = 0.88
                    elif days_left <= 7 and buffer_pct > 10:
                        est_prob = 0.85
                    elif buffer_pct > 20:
                        est_prob = 0.80
                    else:
                        est_prob = 0.5 + buffer_pct * 0.02
                    est_prob = min(est_prob, 0.98)
                    edge = est_prob - p["p_yes"]

                    if edge > 0.02:
                        # 短期市场优先级更高
                        priority = 1.0
                        if days_left <= 1:
                            priority = 3.0  # 今天/明天到期, 最高优先
                        elif days_left <= 3:
                            priority = 2.0
                        elif days_left <= 7:
                            priority = 1.5

                        signals.append({
                            "type": "CRYPTO_ABOVE",
                            "market": p,
                            "side": "BUY",
                            "token_id": p["token_yes"],
                            "price": p["p_yes"],
                            "edge": edge,
                            "est_prob": est_prob,
                            "reason": f"{coin}=${cur_price:,.0f} 已在${target_price:,.0f}上方{buffer_pct:.1f}%, {days_left:.1f}天到期",
                            "tick_size": p["tick_size"],
                            "confidence": min(buffer_pct / 4, 1.0),
                            "priority": priority,
                            "days_left": days_left,
                        })
                else:
                    # 在目标价以下 → 买NO
                    below_pct = abs(pct_diff) * 100
                    if days_left <= 0.5 and below_pct > 2:
                        est_prob_no = 0.90
                    elif days_left <= 1 and below_pct > 3:
                        est_prob_no = 0.85
                    elif days_left <= 3 and below_pct > 10:
                        est_prob_no = 0.80
                    else:
                        continue

                    edge = est_prob_no - p["p_no"]
                    if edge > 0.02:
                        priority = 3.0 if days_left <= 1 else 2.0 if days_left <= 3 else 1.0
                        signals.append({
                            "type": "CRYPTO_BELOW_TARGET",
                            "market": p,
                            "side": "BUY",
                            "token_id": p["token_no"],
                            "price": p["p_no"],
                            "edge": edge,
                            "est_prob": est_prob_no,
                            "reason": f"{coin}=${cur_price:,.0f} 在${target_price:,.0f}下方{below_pct:.1f}%, 买NO, {days_left:.1f}天到期",
                            "tick_size": p["tick_size"],
                            "confidence": min(below_pct / 8, 1.0),
                            "priority": priority,
                            "days_left": days_left,
                        })

            elif is_below:
                if cur_price <= target_price:
                    est_prob = 0.99
                    edge = est_prob - p["p_yes"]
                    if edge > 0.01:
                        signals.append({
                            "type": "CRYPTO_DIP_DONE",
                            "market": p,
                            "side": "BUY",
                            "token_id": p["token_yes"],
                            "price": p["p_yes"],
                            "edge": edge,
                            "est_prob": est_prob,
                            "reason": f"{coin}=${cur_price:,.0f} 已跌破${target_price:,.0f}, YES确定",
                            "tick_size": p["tick_size"],
                            "confidence": 1.0,
                            "priority": 3.0,
                            "days_left": days_left,
                        })
                else:
                    above_pct = pct_diff * 100
                    if days_left <= 1 and above_pct > 5:
                        est_prob_no = 0.92
                    elif days_left <= 3 and above_pct > 12:
                        est_prob_no = 0.85
                    elif days_left <= 7 and above_pct > 25:
                        est_prob_no = 0.80
                    else:
                        continue

                    edge = est_prob_no - p["p_no"]
                    if edge > 0.02:
                        priority = 3.0 if days_left <= 1 else 2.0
                        signals.append({
                            "type": "CRYPTO_NO_DIP",
                            "market": p,
                            "side": "BUY",
                            "token_id": p["token_no"],
                            "price": p["p_no"],
                            "edge": edge,
                            "est_prob": est_prob_no,
                            "reason": f"{coin}=${cur_price:,.0f} 距${target_price:,.0f}差{above_pct:.1f}%, 不会跌到, {days_left:.1f}天到期",
                            "tick_size": p["tick_size"],
                            "confidence": min(above_pct / 15, 1.0),
                            "priority": priority,
                            "days_left": days_left,
                        })

    return signals

def near_certain_signals(markets):
    """策略2: 近确定性市场 — 结果几乎确定, 吃最后几个百分点"""
    signals = []
    parsed = [p for p in (parse_market(m) for m in markets) if p]

    for p in parsed:
        if p["liquidity"] < 500:
            continue

        # 优先短期: 快到期的更好(快结算=快拿钱)
        days_left = max(p["days_left"], 0.1)

        # YES 几乎确定
        if 0.93 < p["p_yes"] < 0.995:
            profit_pct = (1.0 - p["p_yes"]) / p["p_yes"]
            if profit_pct > 0.003:
                priority = 2.5 if days_left <= 3 else 1.5 if days_left <= 7 else 0.8
                signals.append({
                    "type": "NEAR_CERTAIN_YES",
                    "market": p,
                    "side": "BUY",
                    "token_id": p["token_yes"],
                    "price": p["p_yes"],
                    "edge": 1.0 - p["p_yes"],
                    "est_prob": 0.99,
                    "reason": f"YES={p['p_yes']:.3f} 几乎确定, 利润{profit_pct:.1%}, {days_left:.0f}天到期",
                    "tick_size": p["tick_size"],
                    "confidence": 0.7,
                    "priority": priority,
                    "days_left": days_left,
                })

        # NO 几乎确定
        if p["p_yes"] < 0.07 and p["p_yes"] > 0.003:
            profit_pct = (1.0 - p["p_no"]) / p["p_no"]
            if profit_pct > 0.003:
                priority = 2.5 if days_left <= 3 else 1.5 if days_left <= 7 else 0.8
                signals.append({
                    "type": "NEAR_CERTAIN_NO",
                    "market": p,
                    "side": "BUY",
                    "token_id": p["token_no"],
                    "price": p["p_no"],
                    "edge": 1.0 - p["p_no"],
                    "est_prob": 0.99,
                    "reason": f"YES={p['p_yes']:.3f}极低, 买NO利润{profit_pct:.1%}, {days_left:.0f}天到期",
                    "tick_size": p["tick_size"],
                    "confidence": 0.7,
                    "priority": priority,
                    "days_left": days_left,
                })

    return signals

def momentum_signals(markets):
    """策略3: 动量信号 — 只关注短期"""
    signals = []
    parsed = [p for p in (parse_market(m) for m in markets) if p]

    for p in parsed:
        if abs(p["price_change"]) < 0.03 or p["liquidity"] < 2000:
            continue
        if not (0.15 < p["p_yes"] < 0.85):
            continue
        days_left = max(p["days_left"], 0.1)
        if days_left > 7:
            continue  # v4: 只做短期动量

        if p["price_change"] > 0.03:
            edge = min(abs(p["price_change"]) * 1.5, 0.12)
            price, token_id, direction = p["p_yes"], p["token_yes"], "YES"
        else:
            edge = min(abs(p["price_change"]) * 1.5, 0.12)
            price, token_id, direction = p["p_no"], p["token_no"], "NO"

        priority = 2.0 if days_left <= 3 else 1.0
        signals.append({
            "type": "MOMENTUM",
            "market": p,
            "side": "BUY",
            "token_id": token_id,
            "price": price,
            "edge": edge,
            "est_prob": price + edge,
            "reason": f"Momentum {direction} ({p['price_change']:+.1%}), {days_left:.0f}天到期",
            "tick_size": p["tick_size"],
            "confidence": 0.5,
            "priority": priority,
            "days_left": days_left,
        })

    return signals

# ========================================
# 仓位管理 v4
# ========================================

def kelly_size(edge, price, capital, params):
    if price <= 0 or price >= 1 or edge <= 0:
        return 0
    odds = (1 / price) - 1
    p = min(price + edge, 0.99)
    f = max(0, (p * odds - (1 - p)) / odds) * params["kelly_fraction"]
    max_size = capital * params["max_position_pct"]
    return round(min(f * capital, max_size), 2)

# ========================================
# 交易客户端 v4
# ========================================

class TradingClient:
    def __init__(self):
        from py_clob_client.client import ClobClient
        self.client = ClobClient(
            host=CLOB_API, key=PRIVATE_KEY,
            chain_id=CHAIN_ID, signature_type=0,
        )
        creds = self.client.create_or_derive_api_creds()
        self.client.set_api_creds(creds)
        if hasattr(self.client, "session"):
            self.client.session.proxies.update(PROXIES)
        self._patch_proxies()
        log("交易客户端就绪")

    def _patch_proxies(self):
        original_post = requests.Session.post
        original_get = requests.Session.get
        original_delete = requests.Session.delete
        def patched(orig):
            def wrapper(self_s, url, *a, **kw):
                if "clob.polymarket.com" in str(url):
                    kw.setdefault("proxies", PROXIES)
                return orig(self_s, url, *a, **kw)
            return wrapper
        requests.Session.post = patched(original_post)
        requests.Session.get = patched(original_get)
        requests.Session.delete = patched(original_delete)

    def place_order(self, token_id, side, price, size, tick_size=0.01):
        from py_clob_client.clob_types import OrderArgs, OrderType
        order_args = OrderArgs(
            token_id=token_id,
            price=round(price, 2),
            size=round(size, 0),
            side=side,
        )
        signed = self.client.create_order(order_args)
        return self.client.post_order(signed, OrderType.GTC)

    def sell_order(self, token_id, price, shares):
        """卖出持仓"""
        return self.place_order(token_id, "SELL", price, shares)

    def cancel_all(self):
        """取消所有挂单"""
        try:
            result = self.client.cancel_all()
            return result
        except Exception as e:
            log(f"取消挂单失败: {e}")
            return None

    def get_open_orders(self):
        """获取挂单"""
        try:
            return self.client.get_orders()
        except:
            return []

# ========================================
# v4: 仓位清理 — 卖掉长期持仓
# ========================================

def should_sell_position(pos, days_threshold=7):
    """判断是否应该卖出持仓"""
    end_date = pos.get("endDate", "")
    try:
        end_dt = datetime.fromisoformat(end_date.replace("Z", "+00:00"))
        days_left = (end_dt.replace(tzinfo=None) - datetime.now()).total_seconds() / 86400
    except:
        days_left = 999

    cur_value = pos.get("currentValue", 0)
    init_value = pos.get("initialValue", 0)
    pnl_pct = (cur_value - init_value) / init_value if init_value > 0 else 0

    # 卖出条件:
    # 1. 到期时间超过一周且没有大幅盈利
    if days_left > days_threshold and pnl_pct < 0.50:
        return True, f"长期持仓({days_left:.0f}天到期), 占用资金"
    # 2. 亏损超过20%
    if pnl_pct < -0.20:
        return True, f"亏损{pnl_pct:.0%}, 止损释放资金"
    # 3. 极低价值持仓(几乎归零)
    if cur_value < 0.3:
        return True, f"持仓价值极低(${cur_value:.2f}), 清理"

    return False, ""

def cleanup_positions(client, positions):
    """清理长期/亏损持仓, 释放资金"""
    sells = load_json(SELL_LOG, [])
    sold_count = 0

    for pos in positions:
        size = pos.get("size", 0)
        if size <= 0:
            continue

        should_sell, reason = should_sell_position(pos)
        if not should_sell:
            continue

        title = pos.get("title", "?")[:50]
        cur_price = pos.get("curPrice", 0)
        asset = pos.get("asset", "")

        if cur_price <= 0.01 or not asset:
            continue

        # 稍微降价卖出(市价-1tick)
        sell_price = max(round(cur_price - 0.01, 2), 0.01)
        shares = round(size, 0)

        log(f"清仓: {title}")
        log(f"  原因: {reason}")
        log(f"  卖出 {shares}股 @ {sell_price}")

        try:
            result = client.sell_order(asset, sell_price, shares)
            sell_record = {
                "time": datetime.now().isoformat(),
                "title": title,
                "asset": asset,
                "shares": shares,
                "price": sell_price,
                "reason": reason,
                "result": str(result)[:200],
                "status": "placed",
            }
            sells.append(sell_record)
            sold_count += 1

            tg_send(
                f"📤 <b>清仓</b>\n"
                f"市场: {title}\n"
                f"卖出 {shares}股 @ {sell_price}\n"
                f"原因: {reason}"
            )
            log(f"  ✓ 卖出成功")
            time.sleep(1)

        except Exception as e:
            log(f"  ✗ 卖出失败: {str(e)[:80]}")
            sell_record = {
                "time": datetime.now().isoformat(),
                "title": title,
                "reason": reason,
                "error": str(e)[:200],
                "status": "failed",
            }
            sells.append(sell_record)

    save_json(SELL_LOG, sells)
    if sold_count > 0:
        log(f"清理了 {sold_count} 个持仓")
    return sold_count

# ========================================
# 结算监控
# ========================================

def check_settled_positions():
    positions = fetch_positions()
    cfg = load_config()
    trades = load_trades()
    updated = False

    for pos in positions:
        if not pos.get("redeemable"):
            continue
        title = pos.get("title", "")
        size = pos.get("size", 0)
        avg_price = pos.get("avgPrice", 0)
        cur_value = pos.get("currentValue", 0)
        cost = size * avg_price
        pnl = cur_value - cost
        won = pnl > 0

        for t in trades:
            if t.get("status") == "placed" and t.get("token_id") == pos.get("asset"):
                t["status"] = "settled"
                t["pnl"] = round(pnl, 2)
                t["settled_at"] = datetime.now().isoformat()
                updated = True

        cfg["total_trades"] = cfg.get("total_trades", 0) + 1
        if won:
            cfg["total_wins"] = cfg.get("total_wins", 0) + 1
        cfg["total_pnl"] = cfg.get("total_pnl", 0) + pnl
        if cfg["total_trades"] > 0:
            cfg["win_rate"] = cfg["total_wins"] / cfg["total_trades"]

        sign = "+" if won else ""
        tg_send(
            f"{'✅' if won else '❌'} <b>交易结算</b>\n"
            f"市场: {title[:50]}\n"
            f"份额: {size} | 成本: ${cost:.2f}\n"
            f"盈亏: {sign}{pnl:.2f} USDC\n"
            f"累计PnL: {cfg['total_pnl']:+.2f}"
        )
        log(f"结算: {title[:40]} | PnL: {sign}{pnl:.2f}")

    if updated:
        save_trades(trades)
    save_config(cfg)

# ========================================
# 报告
# ========================================

def generate_report(to_tg=True, to_stdout=True):
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_pos = pool.submit(fetch_positions)
        f_bal = pool.submit(check_balance)
        f_price = pool.submit(get_crypto_prices)
        positions = f_pos.result()
        bal = f_bal.result()
        crypto = f_price.result()

    elapsed = time.time() - t0
    cfg = load_config()

    total_iv = sum(p.get("initialValue", 0) for p in positions)
    total_cv = sum(p.get("currentValue", 0) for p in positions)
    total_pnl = total_cv - total_iv
    total_assets = bal["usdc"] + total_cv

    params = get_phase_params(total_assets)
    progress = total_assets / TARGET * 100

    if to_stdout:
        print(f"\n{'='*100}")
        print(f" PM v4 | {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | Phase {params['phase']}: {params['name']} | {elapsed:.1f}s")
        print(f" 目标: ${INITIAL_CAPITAL} → ${TARGET:,.0f} | 进度: {progress:.2f}% | 总资产: ${total_assets:.2f}")
        print(f"{'='*100}")

        if crypto:
            prices_str = " | ".join(f"{k}=${v:,.0f}" for k, v in list(crypto.items())[:5])
            print(f" 实时价格: {prices_str}")
            print(f"{'─'*100}")

        for p in positions:
            title = p.get("title", "?")[:42]
            size = p.get("size", 0)
            avg = p.get("avgPrice", 0)
            cur = p.get("curPrice", 0)
            iv = p.get("initialValue", 0)
            cv = p.get("currentValue", 0)
            pnl = cv - iv
            pnl_pct = (pnl / iv * 100) if iv > 0 else 0
            outcome = p.get("outcome", "?")
            end = p.get("endDate", "")[:10]
            sign = "+" if pnl >= 0 else ""
            print(f"  {outcome[:3]:>3} | {title:<42} | "
                  f"买{avg:.3f} 现{cur:.3f} | {size:.0f}股 | "
                  f"${iv:.2f}→${cv:.2f} | {sign}{pnl:.2f} ({sign}{pnl_pct:.1f}%) | {end}")

        print(f"{'─'*100}")
        if total_iv > 0:
            sign = "+" if total_pnl >= 0 else ""
            print(f" 持仓: {len(positions)}笔 | 投入: ${total_iv:.2f} | 现值: ${total_cv:.2f} | "
                  f"盈亏: {sign}{total_pnl:.2f} ({sign}{total_pnl/total_iv*100:.1f}%)")
        else:
            print(f" 持仓: 0笔")
        print(f" 余额: {bal['usdc']:.2f} USDC.e | 总资产: ${total_assets:.2f} | "
              f"胜率: {cfg.get('win_rate',0):.0%} | 总PnL: {cfg.get('total_pnl',0):+.2f}")
        print(f"{'='*100}\n")

    if to_tg:
        msg = f"📊 <b>PM v4 报告</b> | Phase {params['phase']}\n"
        msg += f"⏰ {datetime.now().strftime('%m-%d %H:%M')}\n"
        msg += f"🎯 ${INITIAL_CAPITAL}→${TARGET:,.0f} | 进度{progress:.2f}%\n"
        msg += f"━━━━━━━━━━━━━━━\n"

        if crypto:
            msg += "💱 " + " | ".join(f"{k}${v:,.0f}" for k, v in list(crypto.items())[:5]) + "\n"

        msg += f"💰 余额: {bal['usdc']:.2f} USDC.e\n"
        msg += f"📈 持仓: {len(positions)}笔\n\n"

        for p in positions:
            title = p.get("title", "?")[:38]
            iv = p.get("initialValue", 0)
            cv = p.get("currentValue", 0)
            pnl = cv - iv
            pnl_pct = (pnl / iv * 100) if iv > 0 else 0
            outcome = p.get("outcome", "?")
            size = p.get("size", 0)
            avg = p.get("avgPrice", 0)
            cur = p.get("curPrice", 0)
            sign = "+" if pnl >= 0 else ""
            arrow = "📗" if pnl >= 0 else "📕"
            msg += f"{arrow} {title}\n"
            msg += f"  {outcome} {size:.0f}股 | {avg:.3f}→{cur:.3f} | {sign}{pnl:.2f}({sign}{pnl_pct:.0f}%)\n"

        msg += f"\n━━━━━━━━━━━━━━━\n"
        if total_iv > 0:
            sign = "+" if total_pnl >= 0 else ""
            msg += f"💵 投入${total_iv:.2f} 现值${total_cv:.2f} | {sign}{total_pnl:.2f}\n"
        msg += f"🏦 总资产: ${total_assets:.2f}\n"
        msg += f"📊 胜率{cfg.get('win_rate',0):.0%} | 累计PnL{cfg.get('total_pnl',0):+.2f}"
        tg_send(msg)

    return {"positions": positions, "balance": bal, "total_assets": total_assets,
            "crypto_prices": crypto, "total_pnl": total_pnl}

# ========================================
# 扫描模式
# ========================================

def scan_opportunities():
    log("扫描市场机会...")

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_markets = pool.submit(fetch_markets)
        f_prices = pool.submit(get_crypto_prices)
        f_bal = pool.submit(check_balance)
        markets = f_markets.result()
        crypto = f_prices.result()
        bal = f_bal.result()

    log(f"获取 {len(markets)} 个市场 | 加密价格: {crypto}")

    all_signals = []
    all_signals.extend(crypto_price_signals(markets, crypto))
    all_signals.extend(near_certain_signals(markets))
    all_signals.extend(momentum_signals(markets))

    # v4: 按 edge * confidence * priority 排序
    all_signals.sort(key=lambda s: s["edge"] * s.get("confidence", 0.5) * s.get("priority", 1.0), reverse=True)

    positions = fetch_positions()
    held_tokens = {p.get("asset", "") for p in positions}
    total_assets = bal["usdc"] + sum(p.get("currentValue", 0) for p in positions)
    params = get_phase_params(total_assets)

    print(f"\n{'='*100}")
    print(f" v4 信号扫描 | Phase {params['phase']}: {params['name']} | 资产: ${total_assets:.2f}")
    print(f" 找到 {len(all_signals)} 个信号 | 已持仓: {len(positions)}笔")
    print(f"{'='*100}")

    for i, sig in enumerate(all_signals[:30]):
        q = sig["market"]["question"][:50]
        held = "🔒" if sig["token_id"] in held_tokens else "  "
        size = kelly_size(sig["edge"], sig["price"], total_assets, params)
        days = sig.get("days_left", 999)
        prio = sig.get("priority", 1.0)
        print(f" {held} [{sig['type']:<18}] edge={sig['edge']:.3f} conf={sig.get('confidence',0):.2f} prio={prio:.1f} | "
              f"price={sig['price']:.3f} | size=${size:.2f} | {days:.0f}d | {q}")
        print(f"     → {sig['reason']}")

    print(f"{'='*100}\n")
    return all_signals

# ========================================
# 主交易循环 v4
# ========================================

def run_once():
    cfg = load_config()
    trades = load_trades()

    with ThreadPoolExecutor(max_workers=4) as pool:
        f_bal = pool.submit(check_balance)
        f_markets = pool.submit(fetch_markets)
        f_prices = pool.submit(get_crypto_prices)
        f_pos = pool.submit(fetch_positions)
        bal = f_bal.result()
        markets = f_markets.result()
        crypto = f_prices.result()
        positions = f_pos.result()

    total_assets = bal["usdc"] + sum(p.get("currentValue", 0) for p in positions)
    params = get_phase_params(total_assets)
    active_positions = [p for p in positions if p.get("size", 0) > 0]
    log(f"Phase {params['phase']} | 资产: ${total_assets:.2f} | 余额: {bal['usdc']:.2f} | 持仓: {len(active_positions)}")

    if crypto:
        log(f"价格: {' | '.join(f'{k}=${v:,.0f}' for k,v in list(crypto.items())[:5])}")

    # 检查结算
    check_settled_positions()

    # v4: 清理长期持仓释放资金
    if len(active_positions) >= params["max_positions"] or bal["usdc"] < 1.0:
        client = None
        try:
            client = TradingClient()
        except Exception as e:
            log(f"客户端初始化失败(清仓): {e}")

        if client:
            # 先取消所有未成交挂单
            try:
                client.cancel_all()
                log("已取消所有挂单")
                time.sleep(2)
                # 重新获取余额
                bal = check_balance()
            except Exception as e:
                log(f"取消挂单: {e}")

            sold = cleanup_positions(client, active_positions)
            if sold > 0:
                time.sleep(3)
                bal = check_balance()
                positions = fetch_positions()
                active_positions = [p for p in positions if p.get("size", 0) > 0]
                total_assets = bal["usdc"] + sum(p.get("currentValue", 0) for p in positions)
                log(f"清仓后 | 资产: ${total_assets:.2f} | 余额: {bal['usdc']:.2f} | 持仓: {len(active_positions)}")

    # 生成信号
    all_signals = []
    all_signals.extend(crypto_price_signals(markets, crypto))
    all_signals.extend(near_certain_signals(markets))
    all_signals.extend(momentum_signals(markets))

    # v4: 按 edge * confidence * priority 排序
    all_signals.sort(key=lambda s: s["edge"] * s.get("confidence", 0.5) * s.get("priority", 1.0), reverse=True)

    log(f"信号: {len(all_signals)} 个")
    if not all_signals:
        log("无可执行信号")
        return

    # 去重 — 只用链上持仓去重，不用trades.json
    held_tokens = {p.get("asset", "") for p in active_positions}

    # 初始化客户端
    client = None
    if bal["usdc"] >= 0.5:
        try:
            client = TradingClient()
        except Exception as e:
            log(f"客户端初始化失败: {e}")

    slots = params["max_positions"] - len(active_positions)
    if slots <= 0:
        log(f"仓位已满 ({len(active_positions)}/{params['max_positions']})")
        return

    executed = 0
    for sig in all_signals:
        if executed >= slots:
            break

        q = sig["market"]["question"]
        if sig["token_id"] in held_tokens:
            continue

        if sig["edge"] < params["min_edge"]:
            continue

        # v5: 只做3天内到期的，快速结算复利
        days_left = sig.get("days_left", 999)
        if days_left > 3:
            continue

        # v5: 全仓模式 — 用几乎全部余额
        size_usdc = bal["usdc"] * params["max_position_pct"]
        if size_usdc < 0.5:
            continue

        shares = size_usdc / sig["price"]
        if shares < 5:
            continue

        price = round(round(sig["price"] / sig["tick_size"]) * sig["tick_size"], 3)

        log(f"下单: {q[:50]}")
        log(f"  [{sig['type']}] BUY @ {price} | ${size_usdc:.2f} = {shares:.0f}股 | edge={sig['edge']:.3f} | {days_left:.0f}天到期")
        log(f"  原因: {sig['reason']}")

        trade_record = {
            "time": datetime.now().isoformat(),
            "question": q,
            "market_id": sig["market"]["id"],
            "slug": sig["market"]["slug"],
            "direction": "YES" if sig["token_id"] == sig["market"]["token_yes"] else "NO",
            "side": sig["side"],
            "price": price,
            "size_usdc": size_usdc,
            "shares": round(shares, 0),
            "edge": sig["edge"],
            "token_id": sig["token_id"],
            "reason": sig["reason"],
            "type": sig["type"],
            "days_left": round(days_left, 1),
            "priority": sig.get("priority", 1.0),
            "status": "pending",
        }

        if client:
            try:
                result = client.place_order(
                    sig["token_id"], sig["side"], price, shares, sig["tick_size"]
                )
                trade_record["status"] = "placed"
                trade_record["order_result"] = str(result)[:200]
                log(f"  ✓ 成功")

                direction = trade_record["direction"]
                tg_send(
                    f"📈 <b>v4新交易</b> [{sig['type']}]\n"
                    f"市场: {q[:55]}\n"
                    f"BUY {direction} @ {price} | ${size_usdc:.2f} ({shares:.0f}股)\n"
                    f"Edge: {sig['edge']:.1%} | {days_left:.0f}天到期\n"
                    f"{sig['reason']}"
                )
                bal["usdc"] -= size_usdc
                executed += 1

            except Exception as e:
                err = str(e)
                trade_record["status"] = "failed"
                trade_record["error"] = err[:200]
                log(f"  ✗ 失败: {err[:80]}")
        else:
            trade_record["status"] = "no_client"
            log(f"  [跳过] 余额不足或客户端未就绪")

        trades.append(trade_record)
        placed_questions.add(q)
        held_tokens.add(sig["token_id"])
        time.sleep(1)

    save_trades(trades)
    if executed > 0:
        log(f"本轮执行 {executed} 笔交易")

# ========================================
# 主循环
# ========================================

def main():
    interval = int(sys.argv[2]) if len(sys.argv) > 2 else 180  # v4: 3分钟扫描(更快)

    log(f"=== PM v4 启动 | 目标: ${INITIAL_CAPITAL}→${TARGET:,.0f} ===")
    log(f"扫描间隔: {interval}s | 策略: 短期确定性 + 清仓释放 + 快速复利")

    tg_send(
        f"🚀 <b>PM v4 启动</b>\n"
        f"目标: ${INITIAL_CAPITAL} → ${TARGET:,.0f}\n"
        f"策略: 卖长期→买短期 + 快速复利\n"
        f"扫描间隔: {interval}s\n"
        f"最大仓位: 3个, 单仓最大70%"
    )

    cycle = 0
    while True:
        try:
            cycle += 1
            log(f"\n--- 第 {cycle} 轮 ---")
            run_once()

            if cycle % 10 == 0:  # 每30分钟报告
                generate_report(to_tg=True, to_stdout=False)

        except Exception as e:
            log(f"出错: {e}")
            traceback.print_exc()
            tg_send(f"⚠️ v4系统错误: {str(e)[:100]}")

        time.sleep(interval)

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "report":
        generate_report(to_tg=True, to_stdout=True)
    elif cmd == "status":
        generate_report(to_tg=False, to_stdout=True)
    elif cmd == "scan":
        scan_opportunities()
    elif cmd == "once":
        run_once()
        generate_report(to_tg=True, to_stdout=True)
    elif cmd == "cleanup":
        # 手动清仓
        positions = fetch_positions()
        active = [p for p in positions if p.get("size", 0) > 0]
        client = TradingClient()
        client.cancel_all()
        time.sleep(2)
        cleanup_positions(client, active)
    else:
        main()
