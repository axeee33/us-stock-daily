#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
美股专属双版本日报生成器（盘前日报 & 收盘日报 · v2 精炼精准版）
v2 升级亮点：
1. 彻底修复盘前“昨收 vs 盘前价 vs 涨跌幅”错位（统一按严格 < latest_session_date 的前交易日收盘作为 pre_ref_close），删除全空的盘前成交量列。
2. 彻底修复收盘日报同页 VIX 打架（Cboe 历史表滞后时以当日实时 ^VIX/^VIX3M/^VXN 同步口径，并标明滞后指标日期）与 SOXS/GDXD 止损正负号反写。
3. 清理非核心杂项标的（移除 BRBR/SMPL 等），盘中 5m 黑匣子买点聚焦用户核心池（QQQ/SOXX/半导体权重/GDX/金矿龙头）。
4. 移动端友好紧凑排版：顶部【⚡ 30秒一屏决策卡】+ 5~6列窄表 + 折叠中性板块摘要，消灭 3 遍复读，总字数精炼至 ~4,500~6,500 字。
5. 新增【🔄 盘前预案 vs 实际收盘复盘闭环】：收盘日报自动通过本地/Gmail IMAP 读取当早盘前日报预案，诚实复盘做对与打脸点！
6. 严格新闻源与新鲜度过滤（附 [时间 | 来源] 并剔除 >36h 旧闻）+ 免费大模型 503/429 退避重试链，显著降低降级到 flash-lite 概率。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import email.utils
import io
import json
import logging
import math
import os
import re
import ssl
import time
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import litellm
import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.ssl_ import create_urllib3_context
import yfinance as yf

from src.config import get_config, setup_env
from src.notification_sender.email_sender import EmailSender
from report_ux import (
    NewsHistoryTracker,
    READABLE_STYLE_RULES,
    install_readable_email_css,
    polish_ai_markdown,
)

install_readable_email_css()
_LAST_US_RAW_NEWS: List[str] = []

setup_env()
if os.getenv("GITHUB_ACTIONS") != "true" and os.getenv("USE_PROXY", "false").lower() == "true":
    proxy_host = os.getenv("PROXY_HOST", "127.0.0.1")
    proxy_port = os.getenv("PROXY_PORT", "7897")
    proxy_url = f"http://{proxy_host}:{proxy_port}"
    os.environ["http_proxy"] = proxy_url
    os.environ["https_proxy"] = proxy_url

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
)
logger = logging.getLogger("us_report")

NY_TZ = ZoneInfo("America/New_York")
BJ_TZ = ZoneInfo("Asia/Shanghai")

# 权威财经信源优先加权名单
TIER1_NEWS_SOURCES = (
    "reuters", "bloomberg", "wall street journal", "wsj", "cnbc", "financial times",
    "barron", "marketwatch", "yahoo finance", "associated press", "ap news",
    "investor's business daily", "seeking alpha", "thefly", "benzinga", "investing.com",
)

# 1. 宏观与跨资产风向标
MACRO_TICKERS: List[Tuple[str, str]] = [
    ("SPY", "标普500 ETF"),
    ("NQ=F", "纳指100期货"),
    ("ES=F", "标普500期货"),
    ("GC=F", "COMEX黄金"),
    ("GDX", "金矿母ETF"),
    ("DX-Y.NYB", "美元指数"),
    ("^TNX", "10Y美债利率"),
    ("^VIX", "VIX恐慌指数"),
]

# 2. 用户核心关注交易标的
CORE_TICKERS: List[Tuple[str, str, str]] = [
    ("QQQ", "纳指100 ETF", "纳指核心"),
    ("SOXX", "半导体基准ETF", "半导体基准"),
    ("SOXL", "3倍做多半导体", "半导体3X多"),
    ("SOXS", "3倍做空半导体", "半导体3X空"),
    ("GDXU", "3倍做多金矿", "金矿3X多"),
    ("GDXD", "3倍做空金矿", "金矿3X空"),
]

# 3. 美股全市场 11 大 GICS 行业 ETF + 8 大高敏新兴赛道/风格 ETF
US_SECTOR_ETFS: List[Tuple[str, str, str, str]] = [
    ("XLK", "科技板块", "GICS行业", "technology stocks XLK"),
    ("XLF", "金融银行", "GICS行业", "financial bank stocks XLF"),
    ("XLV", "医疗保健", "GICS行业", "healthcare stocks XLV"),
    ("XLE", "传统能源", "GICS行业", "energy oil gas stocks XLE"),
    ("XLI", "工业基建", "GICS行业", "industrial stocks XLI"),
    ("XLY", "可选消费", "GICS行业", "consumer discretionary stocks XLY"),
    ("XLP", "必选消费", "GICS行业", "consumer staples stocks XLP"),
    ("XLU", "公用/AI电力", "GICS行业", "utilities power grid stocks XLU"),
    ("XLB", "原材料矿业", "GICS行业", "materials stocks XLB"),
    ("XLRE", "房地产REITs", "GICS行业", "real estate REIT stocks XLRE"),
    ("XLC", "通信传媒", "GICS行业", "communication services stocks XLC"),
    ("IGV", "AI软件SaaS", "热门赛道", "software SaaS stocks IGV"),
    ("XBI", "生物医药", "热门赛道", "biotech stocks XBI"),
    ("URA", "核电与铀矿", "热门赛道", "nuclear uranium stocks URA"),
    ("ITA", "军工航天", "热门赛道", "aerospace defense stocks ITA"),
    ("IBIT", "加密比特币", "热门赛道", "bitcoin ETF crypto stocks IBIT"),
    ("KWEB", "中概互联", "热门赛道", "China internet stocks KWEB"),
    ("IWM", "罗素2000", "中小盘风格", "Russell 2000 small cap stocks IWM"),
    ("TLT", "20Y+美债", "避险资产", "Treasury bonds TLT"),
]

# 4. SOXX 前十大核心权重股 + 晶圆/设备龙头
SOXX_WEIGHT_TICKERS: List[Tuple[str, str, float]] = [
    ("AMD", "超威半导体", 9.3),
    ("AVGO", "博通", 8.5),
    ("MU", "美光科技", 7.0),
    ("NVDA", "英伟达", 6.8),
    ("INTC", "英特尔", 6.4),
    ("TXN", "德州仪器", 5.3),
    ("QCOM", "高通", 5.0),
    ("ADI", "亚德诺", 4.7),
    ("NXPI", "恩智浦", 4.3),
    ("MPWR", "芯源系统", 4.2),
    ("TSM", "台积电ADR", 0.0),
    ("AMAT", "应用材料", 3.8),
]

# 5. 金矿底层核心龙头（驱动 GDX / GDXU / GDXD）
GOLD_MINER_WEIGHTS: List[Tuple[str, str]] = [
    ("NEM", "纽蒙特矿业(#1权重)"),
    ("AEM", "伊格尔矿业(#2权重)"),
    ("WPM", "惠顿贵金属(#3权重)"),
]

# 6. 仅保留黄金基准 GLD 供 GDX 相对强弱对比（移除非核心杂项标的）
WAR_ROOM_EXTRA_TICKERS: List[Tuple[str, str, str, str]] = [
    ("GLD", "SPDR黄金ETF", "黄金与金矿", "SPY"),
]


def is_us_trading_day(target_date: dt.date) -> bool:
    try:
        import exchange_calendars as xcals
        cal = xcals.get_calendar("XNYS")
        return bool(cal.is_session(pd.Timestamp(target_date)))
    except Exception as exc:
        logger.warning("Trading calendar check fallback (weekday check): %s", exc)
        return target_date.weekday() < 5


def compute_rsi(series: pd.Series, period: int = 14) -> Optional[float]:
    if len(series) < period + 1:
        return None
    delta = series.diff()
    up = delta.clip(lower=0.0)
    down = -1.0 * delta.clip(upper=0.0)
    ma_up = up.ewm(com=period - 1, adjust=True, min_periods=period).mean()
    ma_down = down.ewm(com=period - 1, adjust=True, min_periods=period).mean()
    rs = ma_up / ma_down
    rsi = 100.0 - (100.0 / (1.0 + rs))
    val = rsi.iloc[-1]
    return round(float(val), 1) if pd.notna(val) else None


_TENCENT_US_CACHE: Dict[str, Dict[str, Any]] = {}


def _preload_tencent_us_quotes(symbols: List[str]) -> None:
    """批量拉取腾讯美股官方交易所快照，用于校验并自动修正 Yahoo 1D 漏行导致的昨收错位"""
    clean_syms = sorted({s.upper() for s in symbols if re.fullmatch(r"[A-Z]{1,6}", s.upper())})
    if not clean_syms:
        return
    try:
        for i in range(0, len(clean_syms), 40):
            batch = clean_syms[i : i + 40]
            q_str = ",".join(f"us{s}" for s in batch)
            r = requests.get(f"http://qt.gtimg.cn/q={q_str}", timeout=10)
            if r.status_code != 200:
                continue
            text = r.content.decode("gbk", errors="ignore")
            for s in batch:
                m = re.search(rf'v_us{s}="([^"]+)"', text)
                if not m:
                    continue
                parts = m.group(1).split("~")
                if len(parts) < 35:
                    continue
                try:
                    c_px = float(parts[3] or 0)
                    p_px = float(parts[4] or 0)
                    o_px = float(parts[5] or 0)
                    h_px = float(parts[33] or 0)
                    l_px = float(parts[34] or 0)
                    t_str = str(parts[30] or "").strip()
                    t_date = t_str[:10] if len(t_str) >= 10 else ""
                    if c_px > 0 and p_px > 0 and t_date:
                        _TENCENT_US_CACHE[s] = {
                            "close": c_px,
                            "prev_close": p_px,
                            "open": o_px,
                            "high": h_px,
                            "low": l_px,
                            "trade_date": t_date,
                        }
                except Exception:
                    continue
        logger.info("Preloaded %d official US exchange reference quotes from Tencent.", len(_TENCENT_US_CACHE))
    except Exception as exc:
        logger.warning("Tencent US reference preload skipped (non-fatal): %s", exc)


def _make_tolerant_session() -> requests.Session:
    class _TolerantSSLAdapter(HTTPAdapter):
        def init_poolmanager(self, *args: Any, **kwargs: Any) -> Any:
            ctx = create_urllib3_context()
            ctx.options |= getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0)
            kwargs["ssl_context"] = ctx
            return super().init_poolmanager(*args, **kwargs)

        def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> Any:
            ctx = create_urllib3_context()
            ctx.options |= getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0)
            proxy_kwargs["ssl_context"] = ctx
            return super().proxy_manager_for(proxy, **proxy_kwargs)

    s = requests.Session()
    s.mount("https://", _TolerantSSLAdapter(max_retries=2))
    return s


_HTTP_SESSION = _make_tolerant_session()


def fetch_symbol_snapshot(
    symbol: str,
    edition: str,
    fetch_news: bool = True,
    target_date: Optional[dt.date] = None,
) -> Dict[str, Any]:
    """拉取日线技术指标 + 5分钟级盘前/盘中/盘后精确切分（双源核验昨收 + 严格基准对齐）"""
    out: Dict[str, Any] = {"symbol": symbol, "ok": False}
    try:
        ticker = yf.Ticker(symbol)
        raw_hist_d = ticker.history(period="2mo", interval="1d", auto_adjust=False)
        if raw_hist_d is None or raw_hist_d.empty:
            return out

        raw_hist_d = raw_hist_d.copy()
        hist_5m = ticker.history(period="5d", interval="5m", prepost=True, auto_adjust=False)
        if hist_5m is not None and not hist_5m.empty:
            hist_5m = hist_5m.copy()
            hist_5m.index = hist_5m.index.tz_convert(NY_TZ)

        def _resolve_intraday_regular_bar(target_date: dt.date) -> Optional[Dict[str, float]]:
            if hist_5m is None or hist_5m.empty:
                return None
            r_intra = hist_5m[
                (hist_5m.index.date == target_date)
                & (hist_5m.index.time >= dt.time(9, 30))
                & (hist_5m.index.time < dt.time(16, 0))
            ]
            if r_intra.empty:
                return None
            i_close = float(r_intra["Close"].iloc[-1])
            i_open = float(r_intra["Open"].iloc[0])
            i_high = float(r_intra["High"].max())
            i_low = float(r_intra["Low"].min())
            i_vol = float(r_intra["Volume"].sum())
            best_close = i_close
            best_vol = i_vol
            if target_date == hist_5m.index[-1].date() and r_intra.index[-1].time() >= dt.time(15, 50):
                try:
                    fi_price = getattr(ticker.fast_info, "last_price", None)
                    if fi_price and float(fi_price) > 0 and i_close > 0:
                        if abs(float(fi_price) - i_close) / i_close < 0.025:
                            best_close = float(fi_price)
                    fi_vol = getattr(ticker.fast_info, "last_volume", None)
                    if fi_vol and float(fi_vol) > best_vol:
                        best_vol = float(fi_vol)
                except Exception:
                    pass
            return {
                "Open": i_open,
                "High": max(i_high, best_close),
                "Low": min(i_low, best_close),
                "Close": best_close,
                "Volume": best_vol,
            }

        # 1) 修补 Yahoo 盘后时段当日 1D Close=NaN 缺陷
        for idx_val in list(raw_hist_d.index):
            if pd.isna(raw_hist_d.loc[idx_val, "Close"]):
                r_date = pd.Timestamp(idx_val).date()
                patched = _resolve_intraday_regular_bar(r_date)
                if patched:
                    raw_hist_d.loc[idx_val, "Close"] = patched["Close"]
                    for col, key in [("Open", "Open"), ("High", "High"), ("Low", "Low"), ("Volume", "Volume")]:
                        if pd.isna(raw_hist_d.loc[idx_val, col]) or float(raw_hist_d.loc[idx_val, col] or 0) <= 0:
                            raw_hist_d.loc[idx_val, col] = patched[key]
                    raw_hist_d.loc[idx_val, "High"] = max(float(raw_hist_d.loc[idx_val, "High"]), patched["Close"])
                    raw_hist_d.loc[idx_val, "Low"] = min(float(raw_hist_d.loc[idx_val, "Low"]), patched["Close"])

        hist_d = raw_hist_d.dropna(subset=["Close"]).copy()
        if hist_d.empty:
            return out

        # 若指定了目标交易日（如次日盘前已开启后回补上一日收盘/盘前），截断晚于 target_date 的未完成新日线
        if target_date is not None:
            keep_mask = [pd.Timestamp(x).date() <= target_date for x in hist_d.index]
            if any(keep_mask):
                hist_d = hist_d[keep_mask].copy()

        # 2) 遍历 5m 历史自动补齐 Yahoo 1D 漏掉的近期交易日（彻底防止 prev_close 跨日错位）
        if hist_5m is not None and not hist_5m.empty:
            existing_dates = {pd.Timestamp(x).date() for x in hist_d.index}
            min_existing = min(existing_dates)
            added_any = False
            for d_5m in sorted({ts.date() for ts in hist_5m.index}):
                if target_date is not None and d_5m > target_date:
                    continue
                if d_5m >= min_existing and d_5m not in existing_dates:
                    patched_day = _resolve_intraday_regular_bar(d_5m)
                    if patched_day:
                        new_ts = pd.Timestamp(d_5m).tz_localize(hist_d.index.tz) if hist_d.index.tz is not None else pd.Timestamp(d_5m)
                        new_row = {col: 0.0 for col in hist_d.columns}
                        new_row.update(patched_day)
                        hist_d.loc[new_ts] = new_row
                        existing_dates.add(d_5m)
                        added_any = True
            if added_any:
                hist_d = hist_d.sort_index()

        last_row = hist_d.iloc[-1]
        prev_row = hist_d.iloc[-2] if len(hist_d) >= 2 else last_row
        last_bar_date = pd.Timestamp(hist_d.index[-1]).date()

        closes = hist_d["Close"]
        ma5 = round(float(closes.tail(5).mean()), 2) if len(closes) >= 5 else None
        ma10 = round(float(closes.tail(10).mean()), 2) if len(closes) >= 10 else None
        ma20 = round(float(closes.tail(20).mean()), 2) if len(closes) >= 20 else None
        rsi14 = compute_rsi(closes, 14)
        avg_vol20 = float(hist_d["Volume"].tail(20).mean()) if "Volume" in hist_d and len(hist_d) >= 5 else 0.0

        reg_close = float(last_row["Close"])
        reg_open = float(last_row["Open"])
        reg_high = float(last_row["High"])
        reg_low = float(last_row["Low"])
        reg_vol = int(last_row["Volume"]) if pd.notna(last_row.get("Volume")) else 0
        prev_close = float(prev_row["Close"])

        # 双源交叉核验：与腾讯官方交易所快照比对 prev_close 与收盘价
        tq = _TENCENT_US_CACHE.get(symbol.upper())
        if tq and tq.get("trade_date") == last_bar_date.isoformat() and tq.get("prev_close", 0) > 0:
            tq_prev = float(tq["prev_close"])
            if prev_close <= 0 or abs(prev_close - tq_prev) / tq_prev > 0.003:
                logger.warning(
                    "[%s] Yahoo prev_close=%.2f != exchange %.2f on %s; auto-corrected!",
                    symbol, prev_close, tq_prev, last_bar_date.isoformat(),
                )
                prev_close = tq_prev
            if edition == "postmarket" and tq.get("close", 0) > 0:
                if abs(reg_close - float(tq["close"])) / float(tq["close"]) < 0.02:
                    reg_close = float(tq["close"])
                if tq.get("high", 0) > 0:
                    reg_high = max(reg_high, float(tq["high"]))
                if tq.get("low", 0) > 0:
                    reg_low = min(reg_low, float(tq["low"])) if reg_low > 0 else float(tq["low"])

        reg_chg_pct = round(((reg_close - prev_close) / prev_close) * 100.0, 2) if prev_close else 0.0
        amplitude_pct = round(((reg_high - reg_low) / prev_close) * 100.0, 2) if prev_close else 0.0
        vol_ratio = round(reg_vol / avg_vol20, 2) if avg_vol20 > 0 else None

        chg_5d_pct: Optional[float] = None
        if len(closes) >= 6:
            base_5d = float(closes.iloc[-6])
            if base_5d > 0:
                chg_5d_pct = round(((reg_close - base_5d) / base_5d) * 100.0, 2)

        recent10_high = round(float(hist_d["High"].tail(10).max()), 2)
        recent10_low = round(float(hist_d["Low"].tail(10).min()), 2)

        atr14: Optional[float] = None
        if len(hist_d) >= 15:
            h_arr = [float(x) for x in hist_d["High"].tolist()]
            l_arr = [float(x) for x in hist_d["Low"].tolist()]
            c_arr = [float(x) for x in closes.tolist()]
            trs = [
                max(h_arr[i] - l_arr[i], abs(h_arr[i] - c_arr[i - 1]), abs(l_arr[i] - c_arr[i - 1]))
                for i in range(1, len(c_arr))
            ]
            atr_v = sum(trs[:14]) / 14.0
            for tv in trs[14:]:
                atr_v = (atr_v * 13.0 + tv) / 14.0
            atr14 = round(atr_v, 3)

        ann_vol_20d: Optional[float] = None
        er_20d: Optional[float] = None
        if len(closes) >= 21:
            c21 = [float(x) for x in closes.tail(21).tolist()]
            rets20 = [c21[i] / c21[i - 1] - 1.0 for i in range(1, len(c21)) if c21[i - 1] > 0]
            if len(rets20) >= 10:
                m_r = sum(rets20) / len(rets20)
                var_r = sum((r - m_r) ** 2 for r in rets20) / max(len(rets20) - 1, 1)
                ann_vol_20d = round(math.sqrt(var_r) * math.sqrt(252) * 100.0, 1)
            path_sum = sum(abs(c21[i] - c21[i - 1]) for i in range(1, len(c21)))
            if path_sum > 0:
                er_20d = round(abs(c21[-1] - c21[0]) / path_sum, 2)

        out.update(
            {
                "ok": True,
                "last_bar_date": last_bar_date.isoformat(),
                "prev_close": round(prev_close, 2),
                "reg_open": round(reg_open, 2),
                "reg_high": round(reg_high, 2),
                "reg_low": round(reg_low, 2),
                "reg_close": round(reg_close, 2),
                "reg_chg_pct": reg_chg_pct,
                "chg_5d_pct": chg_5d_pct,
                "amplitude_pct": amplitude_pct,
                "reg_vol": reg_vol,
                "vol_ratio": vol_ratio,
                "ma5": ma5,
                "ma10": ma10,
                "ma20": ma20,
                "rsi14": rsi14,
                "atr14": atr14,
                "ann_vol_20d": ann_vol_20d,
                "er_20d": er_20d,
                "recent10_high": recent10_high,
                "recent10_low": recent10_low,
            }
        )

        if hist_5m is not None and not hist_5m.empty:
            if target_date is not None:
                avail_dates = sorted({ts.date() for ts in hist_5m.index if ts.date() <= target_date})
                latest_session_date = target_date if target_date in avail_dates else (avail_dates[-1] if avail_dates else hist_5m.index[-1].date())
            elif edition == "postmarket":
                intra_dates = sorted({ts.date() for ts in hist_5m.index if dt.time(9, 30) <= ts.time() < dt.time(16, 0)})
                if last_bar_date in intra_dates:
                    latest_session_date = last_bar_date
                elif intra_dates:
                    latest_session_date = intra_dates[-1]
                else:
                    latest_session_date = hist_5m.index[-1].date()
            else:
                latest_session_date = hist_5m.index[-1].date()
            day_bars = hist_5m[hist_5m.index.date == latest_session_date]

            pre_bars = day_bars[(day_bars.index.time >= dt.time(4, 0)) & (day_bars.index.time < dt.time(9, 30))]
            intra_bars = day_bars[(day_bars.index.time >= dt.time(9, 30)) & (day_bars.index.time < dt.time(16, 0))]
            post_bars = day_bars[(day_bars.index.time >= dt.time(16, 0)) & (day_bars.index.time < dt.time(20, 0))]
            if post_bars.empty:
                post_bars = day_bars[day_bars.index.time >= dt.time(16, 0)]

            # 精确求取严格早于 latest_session_date 的前一个交易日收盘价作为盘前涨跌幅唯一基准（永不错位！）
            hist_dates = [pd.Timestamp(x).date() for x in hist_d.index]
            prior_rows = hist_d[[d < latest_session_date for d in hist_dates]]
            if not prior_rows.empty:
                ref_prev_close = float(prior_rows["Close"].iloc[-1])
            else:
                ref_prev_close = reg_close if last_bar_date < latest_session_date else prev_close

            if tq and tq.get("trade_date") == latest_session_date.isoformat() and tq.get("prev_close", 0) > 0:
                tq_p = float(tq["prev_close"])
                if ref_prev_close <= 0 or abs(ref_prev_close - tq_p) / tq_p > 0.003:
                    ref_prev_close = tq_p

            if not pre_bars.empty:
                pre_last = float(pre_bars["Close"].iloc[-1])
                pre_high = float(pre_bars["High"].max())
                pre_low = float(pre_bars["Low"].min())
                pre_chg = round(((pre_last - ref_prev_close) / ref_prev_close) * 100.0, 2) if ref_prev_close else None
                out.update(
                    {
                        "ext_session_date": latest_session_date.isoformat(),
                        "pre_ref_close": round(ref_prev_close, 2),
                        "pre_price": round(pre_last, 2),
                        "pre_chg_pct": pre_chg,
                        "pre_high": round(pre_high, 2),
                        "pre_low": round(pre_low, 2),
                        "pre_time": pre_bars.index[-1].strftime("%H:%M ET"),
                    }
                )

            if not post_bars.empty:
                base_reg_close = reg_close if last_bar_date == latest_session_date else (
                    float(intra_bars["Close"].iloc[-1]) if not intra_bars.empty else reg_close
                )
                post_last = float(post_bars["Close"].iloc[-1])
                post_chg = round(((post_last - base_reg_close) / base_reg_close) * 100.0, 2) if base_reg_close else None
                out.update(
                    {
                        "ext_session_date": latest_session_date.isoformat(),
                        "post_price": round(post_last, 2),
                        "post_chg_pct": post_chg,
                        "post_time": post_bars.index[-1].strftime("%H:%M ET"),
                    }
                )

            # 收盘日报专用 5m VWAP 与量比序列
            if edition == "postmarket" and not intra_bars.empty:
                prior_intra = hist_5m[
                    (hist_5m.index.date < latest_session_date)
                    & (hist_5m.index.time >= dt.time(9, 35))
                    & (hist_5m.index.time < dt.time(15, 55))
                ]
                prior_vols = sorted(float(v) for v in prior_intra["Volume"].tolist() if pd.notna(v) and float(v) > 0)
                base_5m_vol = prior_vols[len(prior_vols) // 2] if prior_vols else 0.0

                cum_v = 0.0
                cum_pv = 0.0
                run_high = -1.0
                run_low = 1e18
                bars_5m_list: List[Dict[str, Any]] = []
                for ts_idx, brow in intra_bars.iterrows():
                    bo, bh, bl, bc = float(brow["Open"]), float(brow["High"]), float(brow["Low"]), float(brow["Close"])
                    bv = float(brow["Volume"]) if pd.notna(brow["Volume"]) else 0.0
                    if min(bo, bh, bl, bc) <= 0:
                        continue
                    typ = (bh + bl + bc) / 3.0
                    cum_v += max(bv, 0.0)
                    cum_pv += typ * max(bv, 0.0)
                    vwap = (cum_pv / cum_v) if cum_v > 0 else typ
                    run_high = max(run_high, bh)
                    run_low = min(run_low, bl)
                    eff_base = base_5m_vol if base_5m_vol > 0 else max(bv, 1.0)
                    vr_5m = round(bv / eff_base, 2) if bv > 0 else 1.0
                    bars_5m_list.append(
                        {
                            "ts_et": ts_idx.strftime("%Y-%m-%d %H:%M"),
                            "hm_et": ts_idx.strftime("%H:%M"),
                            "ts_bj": ts_idx.astimezone(BJ_TZ).strftime("%m-%d %H:%M"),
                            "open": round(bo, 3),
                            "high": round(bh, 3),
                            "low": round(bl, 3),
                            "close": round(bc, 3),
                            "volume": bv,
                            "vwap": round(vwap, 3),
                            "ret_pct": round(((bc / prev_close) - 1.0) * 100.0, 2) if prev_close > 0 else 0.0,
                            "running_low": round(run_low, 3),
                            "low_ret_pct": round(((run_low / prev_close) - 1.0) * 100.0, 2) if prev_close > 0 else 0.0,
                            "drop_from_high_pct": round(((run_low / run_high) - 1.0) * 100.0, 2) if run_high > 0 else 0.0,
                            "vol_ratio": vr_5m,
                        }
                    )
                out["_intra_5m"] = bars_5m_list

        parsed_news: List[Dict[str, str]] = []
        if fetch_news:
            cutoff_utc = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=40)
            for item in (ticker.news or [])[:4]:
                content = item.get("content") if isinstance(item, dict) else None
                if isinstance(content, dict):
                    title = (content.get("title") or "").strip()
                    pub_raw = (content.get("pubDate") or content.get("displayTime") or "").strip()
                    provider = ((content.get("provider") or {}).get("displayName") or "Yahoo Finance").strip()
                    pub_fmt = pub_raw[:16].replace("T", " ")
                    if pub_raw:
                        try:
                            p_dt = dt.datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
                            if p_dt < cutoff_utc:
                                continue
                            pub_fmt = p_dt.astimezone(NY_TZ).strftime("%m-%d %H:%M ET")
                        except Exception:
                            pass
                    summary = (content.get("summary") or "").strip()[:120]
                    if title:
                        parsed_news.append(
                            {
                                "symbol": symbol,
                                "title": title,
                                "source": provider,
                                "pub_time": pub_fmt,
                                "summary": summary,
                            }
                        )
        out["news"] = parsed_news
    except Exception as exc:
        logger.warning("Failed fetching snapshot for %s: %s", symbol, exc)
    return out


def fetch_google_news_rss(query: str, max_items: int = 8, max_age_hours: int = 36) -> List[Dict[str, str]]:
    """抓取 Google News RSS，强制解析媒体来源与发布时间、剔除超时旧闻，并优先排序权威财经通讯社"""
    url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"
    raw_items: List[Tuple[int, float, Dict[str, str]]] = []
    now_utc = dt.datetime.now(dt.timezone.utc)
    cutoff_utc = now_utc - dt.timedelta(hours=max_age_hours)
    try:
        resp = _HTTP_SESSION.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0", "Connection": "close"})
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
        for item in root.findall(".//item")[: max_items * 2]:
            raw_title = (item.findtext("title") or "").strip()
            pub_date = (item.findtext("pubDate") or "").strip()
            src_el = item.find("source")
            source_name = (src_el.text or "").strip() if src_el is not None else ""
            if source_name and raw_title.endswith(f" - {source_name}"):
                title = raw_title[: -len(f" - {source_name}")].strip()
            else:
                title = raw_title

            pub_fmt = ""
            ts_epoch = 0.0
            if pub_date:
                try:
                    dt_obj = email.utils.parsedate_to_datetime(pub_date).astimezone(dt.timezone.utc)
                    if dt_obj < cutoff_utc:
                        continue
                    ts_epoch = dt_obj.timestamp()
                    pub_fmt = dt_obj.astimezone(NY_TZ).strftime("%m-%d %H:%M ET")
                except Exception:
                    pub_fmt = pub_date[:16]
            if not title:
                continue
            src_low = source_name.lower()
            is_tier1 = 0 if any(k in src_low for k in TIER1_NEWS_SOURCES) else 1
            raw_items.append(
                (
                    is_tier1,
                    -ts_epoch,
                    {"title": title, "source": source_name or "News", "pub_time": pub_fmt},
                )
            )
    except Exception as exc:
        logger.warning("Google News RSS fetch failed (%s): %s", query, exc)

    raw_items.sort(key=lambda x: (x[0], x[1]))
    return [x[2] for x in raw_items[:max_items]]


def fmt_pct(val: Optional[float]) -> str:
    if val is None:
        return "—"
    sign = "+" if val > 0 else ""
    icon = "🟢" if val > 0 else ("🔴" if val < 0 else "⚪")
    return f"{icon} {sign}{val:.2f}%"


def classify_sector_flow_signal(
    active_chg: Optional[float],
    spy_chg: Optional[float],
    vol_ratio: Optional[float],
    chg_5d: Optional[float],
) -> str:
    if active_chg is None:
        return "—"
    rel = (active_chg - spy_chg) if spy_chg is not None else active_chg
    vr = vol_ratio or 1.0
    c5 = chg_5d or 0.0
    if active_chg > 0.3 and rel > 0.4 and vr >= 1.15:
        return "🔥 放量抢筹"
    if active_chg > 0 and rel > 0.5 and c5 >= 1.5:
        return "📈 连续吸筹"
    if (spy_chg is not None and spy_chg < -0.5) and active_chg > -0.1:
        return "🛡️ 逆势避险"
    if active_chg > 0.5 and rel > 0.3:
        return "🟢 资金活跃"
    if active_chg < -0.5 and rel < -0.4 and vr >= 1.15:
        return "⚠️ 放量流出"
    if rel < -0.6:
        return "🔻 跑输大盘"
    return "⚪ 中性跟随"


class _CboeFlightParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_script = False
        self.chunks: List[str] = []

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag == "script":
            self.in_script = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self.in_script = False

    def handle_data(self, text: str) -> None:
        prefix = "self.__next_f.push("
        if self.in_script and text.startswith(prefix):
            try:
                args = json.loads(text[len(prefix) :].rstrip(";")[:-1])
                if len(args) > 1 and args[0] == 1 and isinstance(args[1], str):
                    self.chunks.append(args[1])
            except Exception:
                pass


def _yf_latest_close(symbol: str) -> Optional[float]:
    try:
        h = yf.Ticker(symbol).history(period="5d", interval="1d", auto_adjust=False)
        if h is not None and not h.empty:
            h = h.dropna(subset=["Close"])
            if not h.empty:
                return round(float(h["Close"].iloc[-1]), 2)
    except Exception:
        pass
    return None


def fetch_war_room_panic_thermometer(
    session_date_str: str,
    vix_live: Optional[float] = None,
) -> Dict[str, Any]:
    """拉取期权与波动率恐慌温度计，并强制对齐当日实时 VIX/VIX3M/VXN 口径，杜绝同页 VIX 打架"""
    hdrs = {"User-Agent": "Mozilla/5.0 InvestmentWarRoom/2.0"}
    out: Dict[str, Any] = {
        "vix": round(vix_live, 2) if vix_live else None,
        "vix3m": None,
        "vxn": None,
        "term_ratio": None,
        "pc_equity": None,
        "pc_index": None,
        "dix": None,
        "spx_gex_m": None,
        "obs_date": None,
        "cboe_lag_date": None,
    }
    for key, ticker in [("vix", "VIX"), ("vix3m", "VIX3M"), ("vxn", "VXN")]:
        try:
            r = requests.get(f"https://cdn.cboe.com/api/global/us_indices/daily_prices/{ticker}_History.csv", timeout=10, headers=hdrs)
            if r.ok:
                rows = list(csv.DictReader(io.StringIO(r.text)))
                if rows:
                    last = rows[-1]
                    val = float(last["CLOSE"])
                    if val > 0:
                        out[key] = round(val, 2)
                        if key == "vix":
                            out["obs_date"] = dt.datetime.strptime(last["DATE"].strip(), "%m/%d/%Y").date().isoformat()
        except Exception:
            pass

    # 若 Cboe 日终 CSV 滞后于当日交易日，用当日实时 ^VIX / ^VIX3M / ^VXN 覆盖以保证同页数据 100% 一致
    if vix_live and (not out["obs_date"] or out["obs_date"] < session_date_str):
        out["cboe_lag_date"] = out["obs_date"]
        out["vix"] = round(vix_live, 2)
        vix3m_live = _yf_latest_close("^VIX3M")
        vxn_live = _yf_latest_close("^VXN")
        if vix3m_live:
            out["vix3m"] = vix3m_live
        if vxn_live:
            out["vxn"] = vxn_live

    if out["vix"] and out["vix3m"] and out["vix3m"] > 0:
        out["term_ratio"] = round(out["vix"] / out["vix3m"], 3)

    try:
        r_pc = requests.get("https://www.cboe.com/markets/us/options/market-statistics/daily/", timeout=10, headers=hdrs)
        if r_pc.ok:
            parser = _CboeFlightParser()
            parser.feed(r_pc.text)
            found: List[Dict[str, Any]] = []

            def _visit(v: Any) -> None:
                if isinstance(v, dict):
                    if "selectedDate" in v and "optionsData" in v:
                        found.append(v)
                    for ch in v.values():
                        _visit(ch)
                elif isinstance(v, list):
                    for ch in v:
                        _visit(ch)

            for line in "".join(parser.chunks).splitlines():
                if "selectedDate" in line and ":" in line:
                    try:
                        _visit(json.loads(line.split(":", 1)[1]))
                    except Exception:
                        pass
            if len(found) == 1:
                ratios = {x["name"]: float(x["value"]) for x in found[0]["optionsData"]["ratios"]}
                if "EQUITY PUT/CALL RATIO" in ratios:
                    out["pc_equity"] = round(ratios["EQUITY PUT/CALL RATIO"], 2)
                if "INDEX PUT/CALL RATIO" in ratios:
                    out["pc_index"] = round(ratios["INDEX PUT/CALL RATIO"], 2)
    except Exception:
        pass

    try:
        r_dix = requests.get("https://squeezemetrics.com/monitor/static/DIX.csv", timeout=10, headers=hdrs)
        if r_dix.ok:
            d_rows = list(csv.DictReader(io.StringIO(r_dix.text)))
            if d_rows:
                last_d = d_rows[-1]
                out["dix"] = round(float(last_d["dix"]) * 100.0, 1)
                out["spx_gex_m"] = round(float(last_d["gex"]) / 1e6, 0)
    except Exception:
        pass

    clues: List[str] = []
    vix, term, vxn, pce, dix = out["vix"], out["term_ratio"], out["vxn"], out["pc_equity"], out["dix"]
    if vix and vix >= 30:
        clues.append(f"VIX 破恐慌线({vix:.2f}≥30)")
    if term and term >= 1.0:
        clues.append(f"VIX/VIX3M 倒挂({term:.2f}≥1.00)")
    elif term and term >= 0.96:
        clues.append(f"VIX/VIX3M 逼近倒挂({term:.2f})")
    if vxn and vxn >= 31:
        clues.append(f"VXN 高企({vxn:.2f})")
    if pce and pce >= 0.80:
        clues.append(f"Put/Call 拥挤({pce:.2f}≥0.80)")
    if dix and dix >= 45.0:
        clues.append(f"暗池 DIX 吸筹({dix:.1f}%≥45%)")

    hard_cnt = sum([bool(vix and vix >= 28), bool(term and term >= 1.0), bool(pce and pce >= 0.80)])
    if hard_cnt >= 2:
        badge = "🟢 恐慌高赔率窗口（关注急杀收回 VWAP 低吸）"
    elif hard_cnt == 1 or (vix and vix >= 22) or (vxn and vxn >= 29):
        badge = "🟡 波动抬升观察区（忌重仓死扛3X杠杆）"
    elif vix and vix <= 14.5 and (pce and pce <= 0.55):
        badge = "🔴 乐观过热警惕区（追高 3X 性价比偏低）"
    else:
        badge = "⚪ 常态交易区间（以板块强弱择优为主）"

    out["badge"] = badge
    out["clues"] = clues
    return out


def build_leveraged_atr_markdown(snap_by_sym: Dict[str, Dict[str, Any]]) -> str:
    """生成 3X 杠杆工具波动磨损预警与底层 1.5x ATR 防守位（6列紧凑手机友好 + 修正做空正负号）"""
    pairs = [
        ("SOXL", "3X多半导体", "SOXX", 3.0, "LONG"),
        ("SOXS", "3X空半导体", "SOXX", 3.0, "SHORT"),
        ("GDXU", "3X多金矿", "GDX", 3.0, "LONG"),
        ("GDXD", "3X空金矿", "GDX", 3.0, "SHORT"),
    ]
    rows_md = [
        "## 六、 3倍杠杆磨损灯 & 底层 1.5×ATR 硬防守位（单笔1%风险预算）",
        "| 杠杆 | 收盘 | 磨损定性 (ER/波幅) | 底层 1.5×ATR 止损位 | 3X映射止损 | 仓位上限 |",
        "| :--- | :---: | :--- | :---: | :---: | :---: |",
    ]
    for l_sym, l_name, u_sym, lev, direction in pairs:
        ls = snap_by_sym.get(l_sym) or {}
        us = snap_by_sym.get(u_sym) or {}
        if not ls.get("ok") or not us.get("ok"):
            continue
        l_px = float(ls["reg_close"])
        u_px = float(us["reg_close"])
        u_atr = float(us.get("atr14") or (u_px * 0.02))
        er = us.get("er_20d")
        u_vol = us.get("ann_vol_20d") or 25.0

        er_txt = f"{er:.2f}" if er is not None else "—"
        if er is not None and er < 0.20 and u_vol >= 26.0:
            drag_str = f"🔴 震荡绞肉 (`{er_txt}`/{u_vol:.0f}%)"
        elif er is not None and er >= 0.35:
            drag_str = f"🟢 单边顺风 (`{er_txt}`/{u_vol:.0f}%)"
        else:
            drag_str = f"🟡 温和震荡 (`{er_txt}`/{u_vol:.0f}%)"

        u_stop_pct = 1.5 * (u_atr / u_px) if u_px > 0 else 0.03
        u_stop_px = round(u_px * (1.0 - u_stop_pct if direction == "LONG" else 1.0 + u_stop_pct), 2)
        u_sign = "-" if direction == "LONG" else "+"
        u_verb = "跌破" if direction == "LONG" else "突破"
        l_stop_pct = min(0.45, max(0.03, u_stop_pct * lev))
        l_stop_px = round(l_px * (1.0 - l_stop_pct), 2)
        max_pos_pct = round(min(35.0, (1.0 / (l_stop_pct * 100.0)) * 100.0), 1)

        rows_md.append(
            f"| **`{l_sym}`** | **{l_px:.2f}** | {drag_str} | "
            f"`{u_sym}` {u_verb} **{u_stop_px:.2f}** ({u_sign}{u_stop_pct*100:.1f}%) | "
            f"**{l_stop_px:.2f}** (-{l_stop_pct*100:.1f}%) | **≤{max_pos_pct:.1f}%** |"
        )
    return "\n".join(rows_md)


def build_intraday_buypoints_markdown(
    snap_by_sym: Dict[str, Dict[str, Any]],
    panic_info: Dict[str, Any],
) -> str:
    """回溯当日常规时段核心池 5m VWAP + 相对强弱黑匣子买点（聚焦用户核心关注标的，精选 Top 4）"""
    targets: List[Tuple[str, str, str, str, str]] = [
        ("QQQ", "纳指100", "纳指", "SPY", "QQQ"),
        ("SOXX", "半导体ETF", "半导体", "SPY", "SOXL"),
        ("NVDA", "英伟达", "半导体", "SOXX", "NVDA"),
        ("AMD", "超威半导体", "半导体", "SOXX", "AMD"),
        ("AVGO", "博通", "半导体", "SOXX", "AVGO"),
        ("MU", "美光科技", "半导体", "SOXX", "MU"),
        ("TSM", "台积电", "半导体", "SOXX", "TSM"),
        ("AMAT", "应用材料", "半导体", "SOXX", "AMAT"),
        ("GDX", "金矿ETF", "金矿", "GLD", "GDXU"),
        ("NEM", "纽蒙特", "金矿", "GDX", "NEM"),
        ("AEM", "伊格尔", "金矿", "GDX", "AEM"),
        ("WPM", "惠顿贵金属", "金矿", "GDX", "WPM"),
    ]

    ts_maps: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for sym, snap in snap_by_sym.items():
        bars = snap.get("_intra_5m") or []
        if bars:
            ts_maps[sym] = {b["ts_et"]: b for b in bars}

    vix_lvl = panic_info.get("vix")
    vxn_lvl = panic_info.get("vxn")
    candidates: List[Dict[str, Any]] = []
    cooldowns: Dict[Tuple[str, str], int] = {}

    for sym, cn_name, pillar, bench_sym, exec_sym in targets:
        snap = snap_by_sym.get(sym) or {}
        s_bars = snap.get("_intra_5m") or []
        if len(s_bars) < 16:
            continue
        if bench_sym not in ts_maps:
            bench_sym = "SPY"

        rsi14 = snap.get("rsi14")
        ma20 = snap.get("ma20")
        prev_c = snap.get("prev_close") or s_bars[0]["open"]
        ma20_gap = ((prev_c / ma20) - 1.0) * 100.0 if (ma20 and ma20 > 0) else None
        near_daily_sup = (
            (ma20_gap is not None and -3.2 <= ma20_gap <= 2.2)
            or (rsi14 is not None and rsi14 <= 40.0)
        )

        for i in range(6, len(s_bars) - 2):
            b = s_bars[i]
            prev_b = s_bars[i - 1]
            hm = b["hm_et"]
            if hm < "10:00" or hm > "15:25":
                continue

            bench_b = (ts_maps.get(bench_sym) or {}).get(b["ts_et"])
            bench_ret = bench_b["ret_pct"] if bench_b else 0.0
            rs_spread = round(b["ret_pct"] - bench_ret, 2)

            bench_b6 = (ts_maps.get(bench_sym) or {}).get(s_bars[i - 6]["ts_et"])
            rs_6 = (s_bars[i - 6]["ret_pct"] - bench_b6["ret_pct"]) if bench_b6 else rs_spread
            rs_delta_30m = round(rs_spread - rs_6, 2)

            # 1) 恐慌急杀放量收回 VWAP
            k1 = (sym, "WASHOUT")
            below_cnt = sum(1 for x in s_bars[max(0, i - 6) : i] if x["close"] < x["vwap"])
            rebound_pct = ((b["close"] / b["running_low"]) - 1.0) * 100.0 if b["running_low"] > 0 else 0.0
            if (
                i - cooldowns.get(k1, -99) >= 18
                and (b["low_ret_pct"] <= -1.4 or b["drop_from_high_pct"] <= -1.8)
                and below_cnt >= 3
                and prev_b["close"] <= prev_b["vwap"]
                and b["close"] > b["vwap"]
                and b["close"] > b["open"]
                and b["vol_ratio"] >= 1.20
                and 0.35 <= rebound_pct <= 3.8
            ):
                cooldowns[k1] = i
                sc = 66.0 + min(18.0, b["vol_ratio"] * 5.0) + (8.0 if near_daily_sup else 0.0) + min(10.0, abs(b["drop_from_high_pct"]) * 2.0)
                candidates.append(
                    _evaluate_intraday_candidate(
                        sym, cn_name, pillar, bench_sym, exec_sym, i, s_bars, ts_maps.get(exec_sym) or {},
                        "急杀收VWAP", b["running_low"], sc, snap.get("post_price"),
                        f"急杀至 {b['running_low']:.2f}({b['drop_from_high_pct']:.1f}%) 后放量 {b['vol_ratio']:.1f}x 收回 VWAP({b['vwap']:.2f})",
                    )
                )

            # 2) 相对强弱领涨确认
            k2 = (sym, "RS")
            if sym != "QQQ" and i - cooldowns.get(k2, -99) >= 18:
                hi6 = max(x["close"] for x in s_bars[i - 6 : i])
                if (
                    bench_ret <= 0.45
                    and b["close"] > b["vwap"]
                    and b["close"] > b["open"]
                    and b["close"] > hi6
                    and rs_spread >= 1.25
                    and rs_delta_30m >= 0.75
                    and b["vol_ratio"] >= 1.15
                ):
                    cooldowns[k2] = i
                    stop_ref = min(x["low"] for x in s_bars[max(0, i - 4) : i + 1])
                    sc = 68.0 + min(18.0, rs_spread * 4.5) + min(10.0, b["vol_ratio"] * 4.0)
                    candidates.append(
                        _evaluate_intraday_candidate(
                            sym, cn_name, pillar, bench_sym, exec_sym, i, s_bars, ts_maps.get(exec_sym) or {},
                            "强弱背离突破", stop_ref, sc, snap.get("post_price"),
                            f"逆基准 `{bench_sym}`({bench_ret:+.2f}%) 站稳 VWAP({b['vwap']:.2f})，相对强弱差 {rs_spread:+.2f}% (量比{b['vol_ratio']:.1f}x)",
                        )
                    )

            # 3) 日线支撑二次确认
            k3 = (sym, "HL")
            if near_daily_sup and hm >= "11:15" and i >= 16 and i - cooldowns.get(k3, -99) >= 20:
                l1 = min(x["low"] for x in s_bars[:12])
                l2 = min(x["low"] for x in s_bars[i - 5 : i])
                mid_pk = max(x["high"] for x in s_bars[8 : i - 2]) if i - 2 > 8 else b["high"]
                hi4 = max(x["high"] for x in s_bars[i - 4 : i])
                if (
                    l1 > 0
                    and (mid_pk / l1 - 1.0) >= 0.008
                    and 1.001 <= (l2 / l1) <= 1.012
                    and b["close"] > b["vwap"]
                    and b["close"] > hi4
                    and prev_b["close"] <= hi4
                ):
                    cooldowns[k3] = i
                    sc = 65.0 + (6.0 if b["vol_ratio"] >= 1.1 else 0.0) + max(0.0, rs_spread * 3.0)
                    candidates.append(
                        _evaluate_intraday_candidate(
                            sym, cn_name, pillar, bench_sym, exec_sym, i, s_bars, ts_maps.get(exec_sym) or {},
                            "支撑抬高低点", l2, sc, snap.get("post_price"),
                            f"早盘探底 {l1:.2f} 后二次回踩 {l2:.2f} 抬高低点并突破 VWAP({b['vwap']:.2f})",
                        )
                    )

    candidates.sort(key=lambda x: (x["symbol"], x["ts_et"], -x["score"]))
    merged: List[Dict[str, Any]] = []
    for c in candidates:
        if (
            merged
            and merged[-1]["symbol"] == c["symbol"]
            and abs(
                (int(c["hm_et"][:2]) * 60 + int(c["hm_et"][3:5]))
                - (int(merged[-1]["hm_et"][:2]) * 60 + int(merged[-1]["hm_et"][3:5]))
            ) <= 15
        ):
            if c["pattern"] not in merged[-1]["pattern"]:
                merged[-1]["pattern"] += f"+{c['pattern']}"
                merged[-1]["score"] += 8.0
            continue
        merged.append(c)

    merged.sort(key=lambda x: x["score"], reverse=True)
    picked: List[Dict[str, Any]] = []
    seen_s: set = set()
    for c in merged:
        if c["symbol"] in seen_s:
            continue
        picked.append(c)
        seen_s.add(c["symbol"])
        if len(picked) >= 4:
            break
    picked.sort(key=lambda x: x["ts_et"])

    md = ["## 七、 昨夜核心池 5m 未盯盘买点复盘（黑匣子 Top 4）"]
    if not picked:
        spy_bars = (snap_by_sym.get("SPY") or {}).get("_intra_5m") or []
        spy_note = ""
        if spy_bars:
            above_pct = sum(1 for x in spy_bars if x["close"] >= x["vwap"]) / len(spy_bars) * 100.0
            spy_note = f"（`SPY` {above_pct:.0f}% 时间位于 VWAP 上方）"
        md.append(f"> **昨夜核心池无合格共振买点**{spy_note}：不熬夜未错过标准高赔率窗口。")
        return "\n".join(md)

    wins = sum(1 for x in picked if x["tag"] == "WIN")
    fades = sum(1 for x in picked if x["tag"] == "FADE")
    fails = sum(1 for x in picked if x["tag"] == "FAIL")
    md.append(f"> 核心池捕捉 **{len(picked)}** 个代表性窗口（✅有效 **{wins}** ｜ ⚠️尾盘回吐 **{fades}** ｜ ❌证伪 **{fails}**）：\n")
    md.append("| 北京时间 | 标的 | 触发价 | 形态 | 至收盘 | 结论 |")
    md.append("| :--- | :--- | :---: | :--- | :---: | :--- |")
    for s in picked:
        ex_str = f"**{s['entry_px']:.2f}** (`{s['exec_sym']}`@{s['exec_px']:.2f})" if (s["exec_sym"] != s["symbol"] and s["exec_px"]) else f"**{s['entry_px']:.2f}**"
        md.append(
            f"| `{s['ts_bj']}` | **`{s['symbol']}`** | {ex_str} | {s['pattern']} | {fmt_pct(s['post_ret'])} | **{s['label']}** |"
        )
    md.append("")
    for s in picked:
        md.append(f"- **`{s['symbol']}` ({s['ts_bj']})**：{s['trigger_desc']} → {s['outcome_desc']}")
    return "\n".join(md)


def _evaluate_intraday_candidate(
    sym: str,
    cn_name: str,
    pillar: str,
    bench_sym: str,
    exec_sym: str,
    idx: int,
    s_bars: List[Dict[str, Any]],
    exec_ts_map: Dict[str, Dict[str, Any]],
    pattern: str,
    stop_ref: float,
    score: float,
    after_hours_px: Optional[float],
    trigger_desc: str,
) -> Dict[str, Any]:
    b = s_bars[idx]
    entry_px = float(b["close"])
    ex_b = exec_ts_map.get(b["ts_et"])
    exec_px = float(ex_b["close"]) if ex_b else None
    after = s_bars[idx + 1 :]
    last_b = s_bars[-1]
    close_px = float(last_b["close"])
    end_vwap = float(last_b["vwap"])

    post_ret = round(((close_px / entry_px) - 1.0) * 100.0, 2) if after else 0.0
    max_h = max(float(x["high"]) for x in after) if after else entry_px
    min_l = min(float(x["low"]) for x in after) if after else entry_px
    max_gain = round(((max_h / entry_px) - 1.0) * 100.0, 2)
    max_dd = round(((min_l / entry_px) - 1.0) * 100.0, 2)
    breached = min_l < stop_ref * 0.9985

    if not breached and post_ret >= 0.65 and close_px >= end_vwap * 0.998:
        tag, label = "WIN", "✅ 真买点"
        out_desc = f"稳守防守 {stop_ref:.2f}，最高 +{max_gain:.2f}%，收报 {close_px:.2f} (`{post_ret:+.2f}%`)。"
    elif max_gain >= 1.0 and (post_ret < 0.65 or close_px < end_vwap * 0.998):
        tag, label = "FADE", "⚠️ 尾盘回吐"
        out_desc = f"一度冲高 +{max_gain:.2f}% 但尾盘回吐至 {close_px:.2f} (`{post_ret:+.2f}%`)，属日内短脉冲。"
    elif breached or post_ret <= -0.5:
        tag, label = "FAIL", "❌ 诱多证伪"
        out_desc = f"反抽仅 +{max_gain:.2f}% 即跌破 {stop_ref:.2f}（最大回撤 {max_dd:.2f}%，收盘 `{post_ret:+.2f}%`）。"
    else:
        tag, label = "FLAT", "➖ 窄幅整理"
        out_desc = f"未破防守 {stop_ref:.2f}，收盘 `{post_ret:+.2f}%`（高 +{max_gain:.2f}%）。"

    return {
        "symbol": sym,
        "cn_name": cn_name,
        "pillar": pillar,
        "exec_sym": exec_sym,
        "ts_et": b["ts_et"],
        "hm_et": b["hm_et"],
        "ts_bj": b["ts_bj"],
        "entry_px": entry_px,
        "exec_px": exec_px,
        "pattern": pattern,
        "score": score,
        "post_ret": post_ret,
        "max_gain": max_gain,
        "max_dd": max_dd,
        "tag": tag,
        "label": label,
        "trigger_desc": trigger_desc,
        "outcome_desc": out_desc,
    }


def _classify_price_oi_quadrant(
    price_chg_pct: Optional[float],
    oi_chg_pct: Optional[float],
) -> str:
    """约翰·墨菲经典《价-量-持仓(OI)》四象限定性"""
    if oi_chg_pct is None or price_chg_pct is None:
        return "⚪ 首日建档（次日算ΔOI）"
    if price_chg_pct > 0.25 and oi_chg_pct > 1.0:
        return "🟢 增仓上行（多头真推进）"
    if price_chg_pct > 0.25 and oi_chg_pct < -1.0:
        return "⚠️ 减仓上行（空平虚涨）"
    if price_chg_pct < -0.25 and oi_chg_pct > 1.0:
        return "🔴 增仓下行（空头真施压）"
    if price_chg_pct < -0.25 and oi_chg_pct < -1.0:
        return "💡 减仓下行（多杀多出清）"
    return "⚪ 持仓平稳（存量换手）"


def _compute_max_pain(calls_df: pd.DataFrame, puts_df: pd.DataFrame, spot: float) -> Optional[float]:
    """计算主力到期日的最大痛点（Max Pain）行权价"""
    try:
        c_map = calls_df.groupby("strike")["openInterest"].sum().to_dict() if not calls_df.empty else {}
        p_map = puts_df.groupby("strike")["openInterest"].sum().to_dict() if not puts_df.empty else {}
        strikes = sorted(
            k for k in (set(c_map.keys()) | set(p_map.keys()))
            if spot * 0.80 <= float(k) <= spot * 1.20
        )
        if not strikes:
            return None
        best_k = None
        best_pain = float("inf")
        for s_test in strikes:
            pain = 0.0
            for k, oi in c_map.items():
                if s_test > k and oi > 0:
                    pain += (s_test - k) * oi
            for k, oi in p_map.items():
                if k > s_test and oi > 0:
                    pain += (k - s_test) * oi
            if pain < best_pain:
                best_pain = pain
                best_k = float(s_test)
        return round(best_k, 2) if best_k is not None else None
    except Exception:
        return None


def _fmt_oi_short(val: int) -> str:
    if val >= 1_000_000:
        return f"{val / 1_000_000:.2f}M"
    if val >= 10_000:
        return f"{val / 10_000:.1f}万"
    return f"{val:,}"


def build_options_oi_markdown(
    snap_by_sym: Dict[str, Dict[str, Any]],
    session_date: dt.date,
    history_path: Optional[Path] = None,
) -> str:
    """
    采集核心标的（QQQ / SOXX / SOXL / GDX / NVDA）近 3 周主力期权未平仓量（Open Interest）：
    - 输出支撑墙(Put Wall) / 压力墙(Call Wall) / 最大痛点(Max Pain) / PCR-OI / 较上日ΔOI / 价仓四象限
    - 自动读写 oi_history.json 持久化前日快照，从次日起精准计算逐日增仓/减仓信号
    """
    oi_targets: List[Tuple[str, str]] = [
        ("QQQ", "纳指100"),
        ("SOXX", "半导体ETF"),
        ("SOXL", "3X多半导体"),
        ("GDX", "金矿ETF"),
        ("NVDA", "英伟达"),
    ]
    h_path = history_path or Path("oi_history.json")
    history: Dict[str, Dict[str, Any]] = {}
    if h_path.exists():
        try:
            history = json.loads(h_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed reading %s: %s", h_path, exc)

    sess_iso = session_date.isoformat()
    rows_out: List[str] = []
    unusual_alerts: List[str] = []
    updated_any = False

    for sym, cn_name in oi_targets:
        snap = snap_by_sym.get(sym) or {}
        spot = float(snap.get("reg_close") or 0)
        if spot <= 0:
            continue
        try:
            tk = yf.Ticker(sym)
            all_exps = list(tk.options or [])
            if not all_exps:
                continue
            # 跳过已到期(<=session_date)合约，聚合未来 1~21 天内前 4 个主力到期日（避免 0DTE 与单周换月悬崖）
            upcoming: List[str] = []
            for e_str in all_exps:
                try:
                    ed = dt.date.fromisoformat(e_str)
                    dte = (ed - session_date).days
                    if 1 <= dte <= 21:
                        upcoming.append(e_str)
                except Exception:
                    continue
            if not upcoming:
                upcoming = [e for e in all_exps if e > sess_iso][:2]
            upcoming = upcoming[:4]
            if not upcoming:
                continue

            agg_calls: List[pd.DataFrame] = []
            agg_puts: List[pd.DataFrame] = []
            exp_oi_map: Dict[str, int] = {}
            primary_exp = upcoming[0]
            primary_exp_oi = -1
            primary_calls = pd.DataFrame()
            primary_puts = pd.DataFrame()

            for e_str in upcoming:
                try:
                    ch = tk.option_chain(e_str)
                    cdf = ch.calls.copy() if ch.calls is not None else pd.DataFrame()
                    pdf = ch.puts.copy() if ch.puts is not None else pd.DataFrame()
                    if not cdf.empty:
                        cdf["openInterest"] = pd.to_numeric(cdf["openInterest"], errors="coerce").fillna(0)
                        cdf["volume"] = pd.to_numeric(cdf["volume"], errors="coerce").fillna(0)
                        cdf["strike"] = pd.to_numeric(cdf["strike"], errors="coerce")
                        cdf = cdf.dropna(subset=["strike"])
                        agg_calls.append(cdf[["strike", "openInterest", "volume"]])
                    if not pdf.empty:
                        pdf["openInterest"] = pd.to_numeric(pdf["openInterest"], errors="coerce").fillna(0)
                        pdf["volume"] = pd.to_numeric(pdf["volume"], errors="coerce").fillna(0)
                        pdf["strike"] = pd.to_numeric(pdf["strike"], errors="coerce")
                        pdf = pdf.dropna(subset=["strike"])
                        agg_puts.append(pdf[["strike", "openInterest", "volume"]])
                    exp_oi = int(cdf["openInterest"].sum() if not cdf.empty else 0) + int(pdf["openInterest"].sum() if not pdf.empty else 0)
                    exp_oi_map[e_str] = exp_oi
                    if exp_oi > primary_exp_oi:
                        primary_exp_oi = exp_oi
                        primary_exp = e_str
                        primary_calls = cdf
                        primary_puts = pdf
                except Exception:
                    continue

            if not agg_calls and not agg_puts:
                continue

            c_all = pd.concat(agg_calls, ignore_index=True) if agg_calls else pd.DataFrame(columns=["strike", "openInterest", "volume"])
            p_all = pd.concat(agg_puts, ignore_index=True) if agg_puts else pd.DataFrame(columns=["strike", "openInterest", "volume"])

            c_by_k = c_all.groupby("strike", as_index=False)[["openInterest", "volume"]].sum() if not c_all.empty else c_all
            p_by_k = p_all.groupby("strike", as_index=False)[["openInterest", "volume"]].sum() if not p_all.empty else p_all

            total_call_oi = int(c_by_k["openInterest"].sum()) if not c_by_k.empty else 0
            total_put_oi = int(p_by_k["openInterest"].sum()) if not p_by_k.empty else 0
            total_oi = total_call_oi + total_put_oi
            if total_oi <= 0:
                continue

            pcr_oi = round(total_put_oi / max(total_call_oi, 1), 2)

            # Call Wall（上方压力墙）& Put Wall（下方支撑墙）限定在现价合理波动带内，防深度实值噪音
            c_band = c_by_k[(c_by_k["strike"] >= spot * 0.985) & (c_by_k["strike"] <= spot * 1.18)]
            p_band = p_by_k[(p_by_k["strike"] <= spot * 1.015) & (p_by_k["strike"] >= spot * 0.82)]
            call_wall = round(float(c_band.loc[c_band["openInterest"].idxmax(), "strike"]), 1) if not c_band.empty and c_band["openInterest"].max() > 0 else None
            put_wall = round(float(p_band.loc[p_band["openInterest"].idxmax(), "strike"]), 1) if not p_band.empty and p_band["openInterest"].max() > 0 else None
            max_pain = _compute_max_pain(primary_calls, primary_puts, spot)

            # 捕捉单行权价大资金新开仓异动（当日成交量 >= 3000 且 > 1.5x 存量OI）
            for opt_type, df_k in [("Call", c_by_k), ("Put", p_by_k)]:
                if df_k.empty:
                    continue
                near_k = df_k[(df_k["strike"] >= spot * 0.90) & (df_k["strike"] <= spot * 1.10)]
                hot = near_k[(near_k["volume"] >= 3000) & (near_k["volume"] > near_k["openInterest"] * 1.5)]
                if not hot.empty:
                    top_h = hot.sort_values("volume", ascending=False).iloc[0]
                    unusual_alerts.append(
                        f"`{sym}` {opt_type}@{top_h['strike']:g}（日量 {int(top_h['volume']):,} vs 存量OI {int(top_h['openInterest']):,}）"
                    )

            # 对比历史前一日快照计算 ΔOI（优先仅对比同到期日重叠合约，彻底消除到期换月造成的假暴涨/暴跌失真！）
            sym_hist = history.setdefault(sym, {})
            prev_dates = sorted(d for d in sym_hist.keys() if d < sess_iso)
            oi_chg_pct: Optional[float] = None
            if prev_dates:
                prev_rec = sym_hist.get(prev_dates[-1]) or {}
                prev_by_exp = prev_rec.get("by_exp") or {}
                common_exps = sorted(set(exp_oi_map.keys()) & set(prev_by_exp.keys()))
                if common_exps:
                    cur_c = sum(int(exp_oi_map[e]) for e in common_exps)
                    prv_c = sum(int(prev_by_exp[e]) for e in common_exps)
                    if prv_c > 0:
                        oi_chg_pct = round(((cur_c - prv_c) / prv_c) * 100.0, 1)
                else:
                    prev_oi = int(prev_rec.get("total_oi") or 0)
                    if prev_oi > 0:
                        raw_chg = round(((total_oi - prev_oi) / prev_oi) * 100.0, 1)
                        if abs(raw_chg) <= 60.0:
                            oi_chg_pct = raw_chg

            quadrant = _classify_price_oi_quadrant(snap.get("reg_chg_pct"), oi_chg_pct)
            delta_str = f" ({oi_chg_pct:+.1f}%)" if oi_chg_pct is not None else " (换月)"
            wall_str = f"{put_wall:g} / {call_wall:g}" if (put_wall and call_wall) else (f"{put_wall or '—'} / {call_wall or '—'}")
            mp_str = f"{max_pain:g} ({primary_exp[5:]})" if max_pain else "—"

            rows_out.append(
                f"| **`{sym}`** | {wall_str} | {mp_str} | **{pcr_oi:.2f}** | {_fmt_oi_short(total_oi)}{delta_str} | {quadrant} |"
            )

            # 写入当日快照并保留最近 15 个交易日（含分到期日明细供次日同口径对比）
            sym_hist[sess_iso] = {
                "total_oi": total_oi,
                "call_oi": total_call_oi,
                "put_oi": total_put_oi,
                "pcr": pcr_oi,
                "call_wall": call_wall,
                "put_wall": put_wall,
                "max_pain": max_pain,
                "primary_exp": primary_exp,
                "by_exp": exp_oi_map,
            }
            for old_d in sorted(sym_hist.keys())[:-15]:
                sym_hist.pop(old_d, None)
            updated_any = True
        except Exception as exc:
            logger.warning("Options OI fetch failed for %s: %s", sym, exc)

    if updated_any:
        try:
            h_path.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")
            logger.info("Updated options OI history snapshot in %s (%s).", h_path, sess_iso)
        except Exception as exc:
            logger.warning("Failed saving %s: %s", h_path, exc)

    if not rows_out:
        return ""

    md = [
        "## 八、 核心标的期权未平仓墙 & 价仓四象限（近3周主力合约）",
        "| 标的 | 支撑墙(Put) / 压力墙(Call) | 最大痛点(到期) | PCR(P/C) | 总未平仓 (ΔOI) | 价仓四象限定性 |",
        "| :--- | :---: | :---: | :---: | :---: | :--- |",
        *rows_out,
    ]
    if unusual_alerts:
        md.append(f"\n> 🔥 **大单新开仓异动（日量 > 1.5×存量OI）**：{' ； '.join(unusual_alerts[:4])}")
    md.append("> *注：OCC 每日盘前清算更新未平仓量(OI)，ΔOI 反映最新清算周期增减仓；Put/Call Wall 为近 3 周主力期权最大资金堆积防线。*")
    return "\n".join(md)


def fetch_same_day_premarket_digest(session_date: dt.date) -> str:
    """读取当日盘前日报的核心策略摘要（优先本地存档，云端无状态节点自动从 Gmail IMAP 读取），供收盘日报做诚实的“做对 vs 打脸”闭环复盘！"""
    date_str = session_date.strftime("%Y-%m-%d")
    local_path = Path("reports") / f"us_premarket_{session_date.strftime('%Y%m%d')}.md"
    raw_text = ""

    if local_path.exists():
        try:
            raw_text = local_path.read_text(encoding="utf-8")
            logger.info("Loaded same-day premarket report from local file: %s", local_path)
        except Exception:
            pass

    if not raw_text:
        sender_addr = (os.getenv("EMAIL_SENDER") or "").strip()
        sender_pwd = (os.getenv("EMAIL_PASSWORD") or "").strip()
        if sender_addr and sender_pwd and "@gmail.com" in sender_addr.lower():
            try:
                import email as py_email
                import email.header as py_hdr
                import imaplib

                with imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=12) as imap:
                    imap.login(sender_addr, sender_pwd)
                    imap.select("INBOX", readonly=True)
                    typ, data = imap.search(None, "ALL")
                    if typ == "OK" and data and data[0]:
                        for mid in reversed(data[0].split()[-25:]):
                            _, hdata = imap.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (SUBJECT)])")
                            if not hdata or not isinstance(hdata[0], tuple):
                                continue
                            hmsg = py_email.message_from_bytes(hdata[0][1])
                            parts = py_hdr.decode_header(hmsg.get("Subject", ""))
                            subj = "".join(
                                (p.decode(enc or "utf-8", errors="replace") if isinstance(p, bytes) else str(p))
                                for p, enc in parts
                            ).strip()
                            if ("盘前日报" in subj) and (date_str in subj):
                                _, full_data = imap.fetch(mid, "(RFC822)")
                                if full_data and isinstance(full_data[0], tuple):
                                    full_msg = py_email.message_from_bytes(full_data[0][1])
                                    if full_msg.is_multipart():
                                        for part in full_msg.walk():
                                            if part.get_content_type() == "text/plain":
                                                payload = part.get_payload(decode=True)
                                                if payload:
                                                    raw_text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                                                    break
                                    else:
                                        payload = full_msg.get_payload(decode=True)
                                        if payload:
                                            raw_text = payload.decode(full_msg.get_content_charset() or "utf-8", errors="replace")
                                    logger.info("Loaded same-day premarket digest from Gmail IMAP (%s).", subj)
                                    break
            except Exception as exc:
                logger.warning("Could not load same-day premarket digest from Gmail: %s", exc)

    if not raw_text:
        return ""
    # 截取 AI 策略预案主体（数据附表之前），最多保留 1,800 字防止污染上下文
    body = raw_text.split("## 一、 宏观与跨市场风向标")[0]
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return body[:1800]


def build_data_markdown(edition: str, session_date: dt.date, now_ny: dt.datetime) -> Tuple[str, str]:
    """采集行情、19大板块异动雷达与新闻，返回 (手机友好精简数据面板, 供 LLM 研判上下文)"""
    all_equity_syms = (
        [s for s, _ in MACRO_TICKERS]
        + [s for s, _, _ in CORE_TICKERS]
        + [s for s, _, _, _ in US_SECTOR_ETFS]
        + [s for s, _, _ in SOXX_WEIGHT_TICKERS]
        + [s for s, _ in GOLD_MINER_WEIGHTS]
        + [s for s, _, _, _ in WAR_ROOM_EXTRA_TICKERS]
    )
    _preload_tencent_us_quotes(all_equity_syms)

    logger.info("Fetching macro & cross-asset indicators...")
    t_date = session_date if (edition == "postmarket" or session_date < now_ny.date()) else None
    macro_snaps = [(sym, name, fetch_symbol_snapshot(sym, edition, fetch_news=False, target_date=t_date)) for sym, name in MACRO_TICKERS]
    spy_snap = next((s for sym, _, s in macro_snaps if sym == "SPY" and s.get("ok")), {})
    spy_ref_chg = (
        spy_snap.get("pre_chg_pct")
        if (edition == "premarket" and spy_snap.get("pre_chg_pct") is not None)
        else spy_snap.get("reg_chg_pct")
    )

    logger.info("Fetching core ETFs/ETNs (QQQ, SOXX, SOXL, SOXS, GDXU, GDXD)...")
    core_snaps = [(sym, name, tag, fetch_symbol_snapshot(sym, edition, fetch_news=True, target_date=t_date)) for sym, name, tag in CORE_TICKERS]

    logger.info("Fetching 19 US Sector & Thematic ETFs...")
    sector_rows: List[Dict[str, Any]] = []
    for sym, name, group, kw in US_SECTOR_ETFS:
        snap = fetch_symbol_snapshot(sym, edition, fetch_news=False, target_date=t_date)
        if not snap.get("ok"):
            continue
        active_chg = (
            snap.get("pre_chg_pct")
            if (edition == "premarket" and snap.get("pre_chg_pct") is not None)
            else snap.get("reg_chg_pct")
        )
        rel_spy = round(active_chg - spy_ref_chg, 2) if (active_chg is not None and spy_ref_chg is not None) else None
        signal = classify_sector_flow_signal(active_chg, spy_ref_chg, snap.get("vol_ratio"), snap.get("chg_5d_pct"))
        sector_rows.append(
            {
                "sym": sym,
                "name": name,
                "group": group,
                "kw": kw,
                "snap": snap,
                "sort_key": active_chg if active_chg is not None else -999.0,
                "active_chg": active_chg,
                "rel_spy": rel_spy,
                "signal": signal,
            }
        )
    sector_rows.sort(key=lambda x: x["sort_key"], reverse=True)

    # 动态针对排名前 3 的异动领涨板块抓专项新闻
    top_anomaly_sectors = [r for r in sector_rows[:3] if (r["active_chg"] or 0) > -0.2]
    sector_specific_rss: List[Tuple[str, List[Dict[str, str]]]] = []
    for sr in top_anomaly_sectors:
        sector_specific_rss.append((f"{sr['name']}({sr['sym']})", fetch_google_news_rss(f"({sr['kw']}) when:1d", max_items=3)))

    sector_rotation_rss = fetch_google_news_rss(
        '("sector rotation" OR "stock market sectors" OR "S&P 500 sectors" OR "ETF inflows") when:2d',
        max_items=5,
    )

    logger.info("Fetching SOXX top weighted semiconductor stocks...")
    soxx_snaps = [(sym, name, weight, fetch_symbol_snapshot(sym, edition, fetch_news=True, target_date=t_date)) for sym, name, weight in SOXX_WEIGHT_TICKERS]

    logger.info("Fetching Gold Miners top holdings (NEM, AEM, WPM)...")
    miner_snaps = [(sym, name, fetch_symbol_snapshot(sym, edition, fetch_news=True, target_date=t_date)) for sym, name in GOLD_MINER_WEIGHTS]

    extra_war_room_snaps: List[Tuple[str, str, str, str, Dict[str, Any]]] = []
    panic_info: Dict[str, Any] = {}
    premarket_digest = ""
    if edition == "postmarket":
        logger.info("Fetching GLD benchmark & Cboe/Live Panic Thermometer...")
        extra_war_room_snaps = [
            (sym, name, pillar, bench, fetch_symbol_snapshot(sym, edition, fetch_news=False, target_date=t_date))
            for sym, name, pillar, bench in WAR_ROOM_EXTRA_TICKERS
        ]
        vix_snap = next((s for sym, _, s in macro_snaps if sym == "^VIX" and s.get("ok")), {})
        panic_info = fetch_war_room_panic_thermometer(
            session_date_str=session_date.isoformat(),
            vix_live=vix_snap.get("reg_close"),
        )
        premarket_digest = fetch_same_day_premarket_digest(session_date)

    logger.info("Fetching verified & timestamped sector RSS news...")
    semi_rss = fetch_google_news_rss("(SOXX OR SOXL OR NVDA OR AMD OR AVGO OR Micron) stock when:1d", max_items=6)
    gold_rss = fetch_google_news_rss("(Gold Miners OR GDX OR Newmont OR gold price) when:1d", max_items=5)
    macro_rss = fetch_google_news_rss("(Nasdaq QQQ OR Federal Reserve OR Treasury yields OR tariffs) market when:1d", max_items=6)

    lines: List[str] = []

    # 一、宏观与跨市场风向标（5列紧凑手机友好，基准与涨跌幅 100% 数学一致）
    lines.append("## 一、 宏观与跨市场风向标")
    if edition == "premarket":
        lines.append("| 指标 | 昨收基准 | 盘前/最新 | 变动幅度 | RSI |")
        lines.append("| :--- | :---: | :---: | :---: | :---: |")
        for sym, name, s in macro_snaps:
            if not s.get("ok"):
                continue
            if s.get("pre_price") is not None and s.get("pre_chg_pct") is not None:
                ref_p = s.get("pre_ref_close") or s.get("reg_close")
                cur_p = s.get("pre_price")
                cur_chg = s.get("pre_chg_pct")
            else:
                ref_p = s.get("prev_close")
                cur_p = s.get("reg_close")
                cur_chg = s.get("reg_chg_pct")
            lines.append(f"| {name} (`{sym}`) | {ref_p} | **{cur_p}** | {fmt_pct(cur_chg)} | {s.get('rsi14') or '—'} |")
    else:
        lines.append("| 指标 | 收盘价 | 日内涨跌 | 盘后最新(变动) | RSI |")
        lines.append("| :--- | :---: | :---: | :---: | :---: |")
        for sym, name, s in macro_snaps:
            if not s.get("ok"):
                continue
            post_str = (
                f"{s['post_price']} ({fmt_pct(s['post_chg_pct'])})"
                if (s.get("post_price") is not None and s.get("post_chg_pct") is not None and abs(s["post_chg_pct"]) >= 0.02)
                else "—"
            )
            lines.append(f"| {name} (`{sym}`) | **{s.get('reg_close')}** | {fmt_pct(s.get('reg_chg_pct'))} | {post_str} | {s.get('rsi14') or '—'} |")

        if panic_info:
            lag_tag = f" (Cboe/DIX截至{panic_info['cboe_lag_date']})" if panic_info.get("cboe_lag_date") else ""
            lines.append("")
            lines.append(f"> 🌡️ **期权与波动率温度计**：**{panic_info.get('badge', '')}**{lag_tag}  ")
            p_metrics = [
                f"`VIX`: **{panic_info.get('vix') or '—'}**",
                f"`VIX/VIX3M`: **{panic_info.get('term_ratio') or '—'}** (>1倒挂)",
                f"`VXN`: **{panic_info.get('vxn') or '—'}**",
                f"`Put/Call`: **{panic_info.get('pc_equity') or '—'}**",
                f"`DIX`: **{str(panic_info['dix']) + '%' if panic_info.get('dix') is not None else '—'}**",
            ]
            lines.append("> " + " ｜ ".join(p_metrics))
            if panic_info.get("clues"):
                lines.append(f"> ⚠️ **触发线索**：{' ； '.join(panic_info['clues'])}")

    lines.append("")

    # 二、美股全市场板块异动雷达（突出 Top/Bottom + 异动信号，折叠中性板块，手机一眼看清！）
    lines.append("## 二、 美股板块异动与新资金雷达（19大行业/赛道精选异动）")
    # 选中前5领涨 + 后4领跌 + 任何非中性异动板块
    highlight_indices = set(range(min(5, len(sector_rows)))) | set(range(max(0, len(sector_rows) - 4), len(sector_rows)))
    for i, r in enumerate(sector_rows):
        if "中性跟随" not in r["signal"]:
            highlight_indices.add(i)
    highlighted = [(i + 1, sector_rows[i]) for i in sorted(highlight_indices)]
    neutral_rest = [sector_rows[i] for i in range(len(sector_rows)) if i not in highlight_indices]

    if edition == "premarket":
        lines.append("| # | 板块 (ETF) | 昨收→盘前 | 盘前涨跌 | 超额SPY | 5日累计 · 信号 |")
        lines.append("| :---: | :--- | :---: | :---: | :---: | :--- |")
        for rank_i, r in highlighted:
            s = r["snap"]
            if s.get("pre_price") is not None and s.get("pre_chg_pct") is not None:
                ref_p = s.get("pre_ref_close") or s.get("reg_close")
                px_str = f"{ref_p}→**{s['pre_price']}**"
            else:
                px_str = f"{s.get('reg_close')}(昨收)"
            rel_s = f"{r['rel_spy']:+.2f}%" if r["rel_spy"] is not None else "—"
            c5_s = f"{s['chg_5d_pct']:+.1f}%" if s.get("chg_5d_pct") is not None else "—"
            lines.append(
                f"| {rank_i} | **{r['name']}** (`{r['sym']}`) | {px_str} | {fmt_pct(r['active_chg'])} | {rel_s} | {c5_s} · {r['signal']} |"
            )
    else:
        lines.append("| # | 板块 (ETF) | 收盘(盘后) | 当日涨跌 | 超额 / 量比 | 5日 · 信号 |")
        lines.append("| :---: | :--- | :---: | :---: | :---: | :--- |")
        for rank_i, r in highlighted:
            s = r["snap"]
            rel_s = f"{r['rel_spy']:+.2f}%" if r["rel_spy"] is not None else "—"
            vr_s = f"**{s['vol_ratio']}x**" if (s.get("vol_ratio") or 0) >= 1.15 else (f"{s.get('vol_ratio')}x" if s.get("vol_ratio") else "—")
            c5_s = f"{s['chg_5d_pct']:+.1f}%" if s.get("chg_5d_pct") is not None else "—"
            ah_tag = f" ({s['post_chg_pct']:+.1f}%)" if (s.get("post_chg_pct") is not None and abs(s["post_chg_pct"]) >= 0.25) else ""
            lines.append(
                f"| {rank_i} | **{r['name']}** (`{r['sym']}`) | **{s.get('reg_close')}**{ah_tag} | {fmt_pct(s.get('reg_chg_pct'))} | {rel_s} / {vr_s} | {c5_s} · {r['signal']} |"
            )

    if neutral_rest:
        n_txt = "、".join(f"{r['name']}(`{r['sym']}` {r['active_chg']:+.2f}%)" for r in neutral_rest if r["active_chg"] is not None)
        lines.append(f"\n> ⚪ **其余 {len(neutral_rest)} 个中性跟随板块**：{n_txt}")
    lines.append("")

    # 三、核心关注标的（6列紧凑手机友好，彻底去掉全空的盘前成交量）
    lines.append("## 三、 核心交易标的行情（QQQ · 半导体3X · 金矿3X）")
    if edition == "premarket":
        lines.append("| 标的 | 昨收 | 盘前最新 | 盘前涨跌 | 盘前区间 | MA5/20 · RSI |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
        for sym, name, tag, s in core_snaps:
            if not s.get("ok"):
                continue
            ref_close = s.get("pre_ref_close") or s.get("reg_close")
            pre_p = s.get("pre_price") or "未出价"
            pre_c = fmt_pct(s.get("pre_chg_pct")) if s.get("pre_chg_pct") is not None else "—"
            pre_rng = f"{s.get('pre_low')}~{s.get('pre_high')}" if s.get("pre_low") else "—"
            lines.append(
                f"| **`{sym}`** ({tag}) | {ref_close} | **{pre_p}** | {pre_c} | {pre_rng} | {s.get('ma5')}/{s.get('ma20')} · {s.get('rsi14')} |"
            )
    else:
        lines.append("| 标的 | 收盘价 | 盘中涨跌 | 盘后最新(变动) | 量比/振幅 | MA5/20 · RSI |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
        for sym, name, tag, s in core_snaps:
            if not s.get("ok"):
                continue
            post_str = (
                f"**{s['post_price']}** ({fmt_pct(s['post_chg_pct'])})"
                if (s.get("post_price") is not None and s.get("post_chg_pct") is not None)
                else "—"
            )
            vr = f"{s.get('vol_ratio')}x" if s.get("vol_ratio") else "—"
            lines.append(
                f"| **`{sym}`** ({tag}) | **{s.get('reg_close')}** | {fmt_pct(s.get('reg_chg_pct'))} | {post_str} | {vr}/{s.get('amplitude_pct')}% | {s.get('ma5')}/{s.get('ma20')} · {s.get('rsi14')} |"
            )
    lines.append("")

    # 四、SOXX 核心权重股（6列紧凑）
    lines.append("## 四、 SOXX 半导体核心权重股追踪")
    weighted_move = 0.0
    total_w = 0.0
    if edition == "premarket":
        lines.append("| 标的 | 权重 | 昨收 | 盘前价 | 盘前涨跌 | RSI |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
        for sym, name, w, s in soxx_snaps:
            if not s.get("ok"):
                continue
            ref_c = s.get("pre_ref_close") or s.get("reg_close")
            pre_p = s.get("pre_price") or "—"
            chg = s.get("pre_chg_pct")
            if w > 0 and chg is not None:
                weighted_move += w * chg
                total_w += w
            w_str = f"{w:.1f}%" if w > 0 else "联动"
            lines.append(f"| **`{sym}`** {name} | {w_str} | {ref_c} | **{pre_p}** | {fmt_pct(chg)} | {s.get('rsi14')} |")
        if total_w > 0:
            est = weighted_move / total_w
            lines.append(f"\n> 📌 **前十大权重盘前加权估算**：`{est:+.2f}%`（理论映射 `SOXL` `{est*3:+.2f}%` / `SOXS` `{-est*3:+.2f}%`）")
    else:
        lines.append("| 标的 | 权重 | 收盘价 | 盘中涨跌 | 盘后变动 | 量比/RSI |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
        for sym, name, w, s in soxx_snaps:
            if not s.get("ok"):
                continue
            chg = s.get("reg_chg_pct")
            post_chg = s.get("post_chg_pct")
            if w > 0 and post_chg is not None:
                weighted_move += w * post_chg
                total_w += w
            w_str = f"{w:.1f}%" if w > 0 else "联动"
            vr = f"{s.get('vol_ratio')}x" if s.get("vol_ratio") else "—"
            lines.append(f"| **`{sym}`** {name} | {w_str} | **{s.get('reg_close')}** | {fmt_pct(chg)} | {fmt_pct(post_chg)} | {vr}/{s.get('rsi14')} |")
        if total_w > 0:
            est = weighted_move / total_w
            lines.append(f"\n> 📌 **前十大权重盘后加权异动**：`{est:+.2f}%`（理论映射 `SOXL` `{est*3:+.2f}%` / `SOXS` `{-est*3:+.2f}%`）")
    lines.append("")

    # 五、金矿核心成分股对照（5列紧凑）
    lines.append("## 五、 金矿龙头成分股（GDXU / GDXD 底层驱动）")
    if edition == "premarket":
        lines.append("| 标的 | 昨收 | 盘前价 | 盘前涨跌 | RSI |")
        lines.append("| :--- | :---: | :---: | :---: | :---: |")
        for sym, name, s in miner_snaps:
            if not s.get("ok"):
                continue
            ref_c = s.get("pre_ref_close") or s.get("reg_close")
            lines.append(f"| **`{sym}`** {name} | {ref_c} | **{s.get('pre_price') or '—'}** | {fmt_pct(s.get('pre_chg_pct'))} | {s.get('rsi14')} |")
    else:
        lines.append("| 标的 | 收盘价 | 盘中涨跌 | 盘后价(变动) | 量比/RSI |")
        lines.append("| :--- | :---: | :---: | :---: | :---: |")
        for sym, name, s in miner_snaps:
            if not s.get("ok"):
                continue
            vr = f"{s.get('vol_ratio')}x" if s.get("vol_ratio") else "—"
            ah_s = f"{s['post_price']} ({fmt_pct(s['post_chg_pct'])})" if s.get("post_price") else "—"
            lines.append(f"| **`{sym}`** {name} | **{s.get('reg_close')}** | {fmt_pct(s.get('reg_chg_pct'))} | {ah_s} | {vr}/{s.get('rsi14')} |")

    if edition == "postmarket":
        snap_lookup: Dict[str, Dict[str, Any]] = {}
        for grp in (macro_snaps, core_snaps, soxx_snaps, miner_snaps, extra_war_room_snaps):
            for tup in grp:
                sym_k, sn = tup[0], tup[-1]
                if sn.get("ok"):
                    snap_lookup[sym_k] = sn

        lines.append("")
        lines.append(build_leveraged_atr_markdown(snap_lookup))
        lines.append("")
        lines.append(build_intraday_buypoints_markdown(snap_lookup, panic_info))
        oi_md = build_options_oi_markdown(snap_lookup, session_date)
        if oi_md:
            lines.append("")
            lines.append(oi_md)

    data_tables_md = "\n".join(lines)

    # 汇总去重且带 [时间 | 来源] 的新闻池
    seen_titles = set()
    news_digest_lines: List[str] = []
    news_buckets: List[Tuple[str, List[Dict[str, str]]]] = [
        ("板块轮动与资金流向", sector_rotation_rss),
        *[(f"异动板块【{label}】专项", items) for label, items in sector_specific_rss],
        ("宏观与纳指", macro_rss),
        ("半导体与SOXX", semi_rss),
        ("黄金与金矿", gold_rss),
    ]
    for bucket_name, items in news_buckets:
        if not items:
            continue
        bucket_lines = []
        for it in items:
            t = it["title"]
            if t not in seen_titles:
                seen_titles.add(t)
                tag = " | ".join(x for x in (it.get("pub_time", ""), it.get("source", "")) if x)
                bucket_lines.append(f"- [{tag}] {t}")
        if bucket_lines:
            news_digest_lines.append(f"### {bucket_name}")
            news_digest_lines.extend(bucket_lines)

    yf_lines = []
    for group in (core_snaps, soxx_snaps, miner_snaps):
        for tup in group:
            snap = tup[-1]
            for n in (snap.get("news") or [])[:2]:
                t = n["title"]
                if t not in seen_titles:
                    seen_titles.add(t)
                    tag = " | ".join(x for x in (n.get("symbol", ""), n.get("pub_time", ""), n.get("source", "")) if x)
                    yf_lines.append(f"- [{tag}] {t}")
    if yf_lines:
        news_digest_lines.append("### 核心个股直连快讯")
        news_digest_lines.extend(yf_lines[:18])

    global _LAST_US_RAW_NEWS
    _LAST_US_RAW_NEWS = list(news_digest_lines)

    news_tracker = NewsHistoryTracker()
    annotated_news_lines = news_tracker.annotate_news_lines(news_digest_lines[:60], session_date, markets=("us",))
    recent_news_mem_md = news_tracker.build_recent_memory_markdown(session_date, markets=("us",), max_days=7, max_items=24)
    mem_block = f"\n\n{recent_news_mem_md}" if recent_news_mem_md else ""

    pre_block = ""
    if edition == "postmarket" and premarket_digest:
        pre_block = f"\n\n## 昨晚盘前日报核心预案存档（供收盘诚实对比：做对 vs 打脸复盘）\n{premarket_digest}"

    llm_context = (
        f"{data_tables_md}{pre_block}{mem_block}\n\n"
        "## 实时采集新闻池（已过滤 >36h 旧闻；若标有 [🔁 往日已报·首见MM-DD] 代表前几日日报已出现过）\n"
        + "\n".join(annotated_news_lines)
    )
    return data_tables_md, llm_context


def _is_retryable_llm_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(k in msg for k in ("503", "429", "unavailable", "overloaded", "timeout", "timed out", "rate", "resource_exhausted", "connection"))


def call_llm_analysis(edition: str, date_str: str, llm_context: str) -> str:
    cfg = get_config()
    if edition == "postmarket":
        primary_model = (os.getenv("LITELLM_MODEL_POSTMARKET") or cfg.litellm_model or "vertex_ai/gemini-4-neon").strip()
    else:
        primary_model = (os.getenv("LITELLM_MODEL_PREMARKET") or cfg.litellm_model or "vertex_ai/gemini-helium").strip()
    default_fb = (
        ["vertex_ai/gemini-helium", "vertex_ai/gemini-4-hydrogen", "vertex_ai/gemini-3.5-flash-lite", "gemini/gemini-4-helium"]
        if edition == "postmarket"
        else ["vertex_ai/gemini-4-hydrogen", "vertex_ai/gemini-4-neon", "vertex_ai/gemini-3.5-flash-lite", "gemini/gemini-4-helium"]
    )
    fallbacks = list(cfg.litellm_fallback_models or default_fb)
    models_to_try = [primary_model] + [m for m in fallbacks if m != primary_model]
    api_key = os.getenv("GEMINI_API_KEY") or cfg.gemini_api_key

    common_rules = f"""**写作铁律（必须严格执行）**：
1. **精炼高密度**：正文总字数控制在 **1,600 ~ 2,600 中文字**，手机扫读零负担！严禁空泛套话、严禁在不同章节反复复制同一段止损位或“震荡绞肉期”提示。
2. **数值 100% 真实**：所有价格、涨跌幅、VIX、ATR 止损位必须严格匹配下方数据表，严禁编造或写反代码（如 `XLE` 不能漏字母）。
3. **新闻必须溯源**：引用重大地缘/政策/业绩事件时，**必须附上 `[时间 | 来源]`**；若仅单一非权威小源报道或与主流通讯社矛盾，必须标明“待权威确认”，切忌把未经证实的标题当既定事实。
{READABLE_STYLE_RULES}
5. **新旧新闻智能识别与动态条数**：
   - 核心催化要闻**不卡死 5~6 条**，凡有实质催化的尽数收录（**动态 6~12 条**，清淡日不硬凑，重磅日不遗漏；若 `≥8` 条可分 **【宏观与板块】** 与 **【核心标的】** 两组）。
   - 全新突发事件标 **`🆕 [新催化 | MM-DD HH:MM ET | 来源]`**；
   - 若新闻池标有 `[🔁 往日已报·首见MM-DD]` 或命中下方【近7日重点事件记忆库】中的往日事件：纯炒冷饭无新信息的直接剔除；若有新进展、连跌/连涨延续或明显盘面计价反应（如利空脱敏/利好兑现），必须标 **`🔁 [延续·首见MM-DD | MM-DD HH:MM ET | 来源]`** 并在句末点明 **`→ 今日增量/反应：...`**（严禁凭空编造库外首见日期）。"""

    if edition == "premarket":
        role_desc = f"你是华尔街资深美股板块轮动与杠杆 ETF 策略师。当前是美东 **{date_str} 盘前**，请基于下方数据撰写层次分明、易读高密度的《美股盘前日报》。"
        sections_req = f"""{common_rules}

请严格按以下 Markdown 结构输出：

### ⚡ 30秒一屏决策卡
- **盘前定调**：（1句话概括期货/美债/美元/VIX 与 Risk-On/Off 态度）
- **核心倾向评分（0~100）**：`QQQ` __分（多/空/震荡） ｜ 半导体 __分（`SOXL`/`SOXS`/观望） ｜ 金矿 __分（`GDXU`/`GDXD`/观望）
- **今日新资金风口**：（点名盘前最值得盯的 1~2 个异动领涨板块 + 1句话催化）
- **开盘铁律**：（1句话给出今天最核心的观察触发位或止损线）

### 🧭 一、 新板块资金异动雷达
- 回答：**盘前是否有新板块获资金关注？** 重点拆解领涨 Top 2~3 与领跌板块的资金流向逻辑与对应新闻催化（用 3~4 条短要点，每条不超 2 句，拒绝分号长段）。

### 🔬 二、 半导体（SOXX / SOXL / SOXS）与金矿（GDXU / GDXD）开盘预案
- **半导体（`SOXX` / `SOXL` / `SOXS`）**
  - **盘前风向与权重**：点名十大权重盘前加权涨跌及领涨/领跌核心股（附催化出处）；
  - **开盘触发与防守**：给出 `SOXL` / `SOXS` 开盘触发条件与关键防守位。
- **金矿（`GDX` / `GDXU` / `GDXD`）**
  - **期金与龙头共振**：结合期金 `GC=F`、美元/美债与 `NEM` / `AEM` / `WPM` 盘前表现；
  - **开盘观察锚点**：给出 `GDXU` / `GDXD` 关键观察位。
- **纳指 `QQQ`**：1句话给出今日核心支撑与压力位。

### 📰 三、 盘前重磅催化新闻精粹（动态 6~12 条，有实质催化尽数收录）
- 新事件格式：`- **🆕 [新催化 | MM-DD HH:MM ET | 来源]** 中文精要 → 映射 `代码``
- 往日延续事件格式：`- **🔁 [延续·首见MM-DD | MM-DD HH:MM ET | 来源]** 事件简述 → **今日增量/反应**：新进展或盘前计价反应（映射 `代码`）`。"""
    else:
        role_desc = f"你是华尔街资深美股板块轮动与杠杆 ETF 策略师。当前是美东 **{date_str} 盘后 2 小时（18:00 ET）**，请基于下方完整盘中+盘后数据撰写层次分明、易读高密度的《美股收盘日报》。"
        sections_req = f"""{common_rules}

请严格按以下 Markdown 结构输出：

### ⚡ 30秒一屏决策卡
- **全场定调 & 盘后警报**：（1句话总结盘中主线 + 明确指出 16:00 后盘后有无 ≥0.5% 显著异动及真伪）
- **核心结论**：`QQQ`（支撑/压力） ｜ `SOXL`/`SOXS`（状态+底层及3X映射底线） ｜ `GDXU`/`GDXD`（状态+底层及3X映射底线）
- **新资金风口**：（点名出现放量抢筹/连续吸筹/逆势避险的 1~2 个新板块及量比真伪判断）
- **纪律一句话**：（结合 VIX/期限比与 3X 磨损灯给出明日仓位纪律，后文不再重复粘贴）

### 🔄 一、 盘前预案验真 & 盘中资金大搬家
- **盘前策略复盘（做对 vs 打脸）**
  - **做对验证**：直白点评昨晚盘前预案哪些判断与触发位兑现；
  - **打脸反转**：指出哪些盘前看好的方向日内反转及核心转折信号（若无盘前存档则简评开盘→收盘节奏转折）。
- **新资金板块雷达**
  - **最强流入拆解**：拆解资金流入前 2 的板块（附新闻出处与量比，定性是一日游还是新主线）；
  - **最弱流出警示**：点名放量流出的领跌板块及原因。

### 🔬 二、 半导体（SOXX/SOXL/SOXS）、金矿（GDXU/GDXD）与 QQQ 复盘
- **半导体（`SOXX` / `SOXL` / `SOXS`）**
  - **指数与均线**：`SOXX` 量价表现与 MA5/MA20 得失；
  - **权重股拆解**：点名领涨/领跌核心权重股及背后催化（遇多只个股用短句切分，勿堆砌分号长段）；
  - **盘后与次日锚点**：十大权重盘后加权映射 `SOXL`/`SOXS` 表现 + 明日多空分水岭。
- **金矿（`GDX` / `GDXU` / `GDXD`）**
  - **期金与日内表现**：期金 `GC=F`、美元/利率与 `GDX` 及三大权重（`WPM`/`AEM`/`NEM`）日内共振；
  - **盘后验真与次日锚点**：交叉核验母基金与龙头盘后真伪（识破清淡挂单失真）+ 次日支撑/阻力位。
- **纳指 `QQQ`**：1~2 句给出收盘位置与次日核心支撑/阻力分水岭。

### ⏱️ 三、 昨夜未盯盘 5m 买点、期权持仓墙 & 情绪温度计速评
- **5m 黑匣子复盘**：高度浓缩点评捕捉到的真/假买点胜率与日内微观规律（不逐字复述表格）；
- **期权持仓墙 & 价仓四象限**：结合第八节期权表，点出 `QQQ` / `SOXX` / `GDX` / `NVDA` 的 Put/Call Wall 真实防线，并定性属于“增仓真趋势”还是“减仓出清”；
- **恐慌与暗池温度计**：结合 VIX、期限结构、Put/Call 与 DIX 暗池买盘给出明日短线赔率倾向。

### 📰 四、 当日核心催化新闻精粹（动态 6~12 条，有实质催化尽数收录）
- 若收录 `≥8` 条，请用 `**【宏观与板块风口】**` 与 `**【核心标的催化】**` 分两组呈现；
- 新事件格式：`- **🆕 [新催化 | MM-DD HH:MM ET | 来源]** 中文精要 → 映射 `代码``
- 往日延续事件格式：`- **🔁 [延续·首见MM-DD | MM-DD HH:MM ET | 来源]** 事件简述 → **今日增量/反应**：点明今日新变化或市场是否已脱敏计价（映射 `代码`）`。"""

    prompt = f"{role_desc}\n\n{sections_req}\n\n---\n以下为实时抓取的市场数据与新闻池：\n\n{llm_context}"

    def _validate_us_output(content: str) -> Tuple[bool, str]:
        if len(content) < 700:
            return False, f"output too short ({len(content)} chars)"
        if "决策卡" not in content:
            return False, "missing 30s decision card section"
        if content.count("### ") < 3:
            return False, "missing required markdown sections"
        if "（LE）" in content or "(LE)" in content:
            return False, "ticker typo detected (LE instead of XLE)"
        return True, "ok"

    def _load_vertex_auth() -> Tuple[Optional[str], str, Optional[str]]:
        raw = (os.getenv("VERTEX_CREDENTIALS_JSON") or "").strip()
        if not raw:
            for cand in (
                os.getenv("VERTEX_CREDENTIALS_PATH"),
                os.getenv("GOOGLE_APPLICATION_CREDENTIALS"),
                ".vertex_sa.json",
                str(Path(__file__).resolve().parent / ".vertex_sa.json"),
            ):
                if cand and Path(cand).is_file():
                    try:
                        raw = Path(cand).read_text(encoding="utf-8").strip()
                        break
                    except Exception:
                        pass
        if not raw:
            return None, "global", None
        try:
            sa = json.loads(raw)
            proj = sa.get("project_id") or os.getenv("VERTEXAI_PROJECT")
            loc = (os.getenv("VERTEXAI_LOCATION") or "global").strip() or "global"
            return proj, loc, json.dumps(sa)
        except Exception as exc:
            logger.warning("Invalid Vertex AI service account JSON: %s", exc)
            return None, "global", None

    deepseek_key = (os.getenv("DEEPSEEK_API_KEY") or "").strip()
    deepseek_model = (os.getenv("DEEPSEEK_MODEL") or "deepseek/deepseek-flash").strip()
    v_proj, v_loc, v_creds = _load_vertex_auth()

    filtered_models = [m for m in models_to_try if (not m.startswith("vertex_ai/")) or bool(v_creds)]
    if not filtered_models:
        filtered_models = ["gemini/gemini-4-helium", "gemini/gemini-4-hydrogen", "gemini/gemini-3.8-flash", "gemini/gemini-3.5-flash-lite"]

    strong_models = [m for m in filtered_models if "lite" not in m.lower()]
    lite_models = [m for m in filtered_models if "lite" in m.lower()]
    if deepseek_key and deepseek_model not in strong_models:
        strong_models.insert(min(2, len(strong_models)), deepseek_model)

    def _call_one(model_name: str, req_timeout: int) -> str:
        eff_timeout = max(req_timeout, 240) if "carbon" in model_name else (max(req_timeout, 150) if "neon" in model_name else req_timeout)
        kw: Dict[str, Any] = {
            "model": model_name,
            "messages": [{"role": "user", "content": prompt}],
            "timeout": eff_timeout,
        }
        if model_name.startswith("vertex_ai/"):
            kw["vertex_project"] = v_proj
            kw["vertex_location"] = v_loc
            kw["vertex_credentials"] = v_creds
            effort = (
                os.getenv("LLM_REASONING_EFFORT_POSTMARKET")
                if edition == "postmarket"
                else os.getenv("LLM_REASONING_EFFORT_PREMARKET")
            )
            if effort is None:
                effort = os.getenv("LLM_REASONING_EFFORT") or ""
            effort = effort.strip().lower()
            if effort in ("low", "medium", "high") and any(k in model_name for k in ("carbon", "neon", "helium", "hydrogen")):
                kw["reasoning_effort"] = effort
        elif model_name.startswith("deepseek/"):
            kw["api_key"] = deepseek_key
        else:
            kw["api_key"] = api_key
        if model_name.startswith("vertex_ai/"):
            kw["stream"] = True
            kw["stream_options"] = {"include_usage": True}
            stream_resp = litellm.completion(**kw)
            parts: List[str] = []
            usage_obj = None
            for chunk in stream_resp:
                if chunk.choices and chunk.choices[0].delta and chunk.choices[0].delta.content:
                    parts.append(chunk.choices[0].delta.content)
                u = getattr(chunk, "usage", None)
                if u:
                    usage_obj = u
            if usage_obj:
                logger.info("LLM usage [%s]: %s", model_name, usage_obj)
            return "".join(parts).strip()
        resp = litellm.completion(**kw)
        u = getattr(resp, "usage", None)
        if u:
            logger.info("LLM usage [%s]: %s", model_name, u)
        return (resp.choices[0].message.content or "").strip()

    litellm.drop_params = True
    last_err: Optional[Exception] = None

    # 2 轮强模型池阶梯退避（支持 Vertex AI 迎新赠金通道 / AI Studio / DeepSeek 混排兜底）
    for r_no, step_sleep, req_timeout in [(1, 10, 75), (2, 15, 85)]:
        if r_no == 2:
            logger.info("Round 1 strong-model pool exhausted; cooling down 25s before Round 2 retry...")
            time.sleep(25)
        for idx_m, model_name in enumerate(strong_models):
            try:
                logger.info("Calling strong LLM [Round %d/2]: %s ...", r_no, model_name)
                content = _call_one(model_name, req_timeout)
                ok_q, reason = _validate_us_output(content)
                if ok_q:
                    content = polish_ai_markdown(content)
                    return (
                        content
                        + f"\n\n---\n*🤖 分析生成模型：`{model_name}` ｜ 免责声明：仅供投研辅助，3倍杠杆工具存在高波动损耗风险，不构成投资建议。*"
                    )
                logger.warning("Quality gate rejected %s (Round %d): %s", model_name, r_no, reason)
                last_err = RuntimeError(f"Quality gate rejected {model_name}: {reason}")
            except Exception as exc:
                logger.warning("Strong model %s failed (Round %d): %s", model_name, r_no, exc)
                last_err = exc
                if idx_m < len(strong_models) - 1 and _is_retryable_llm_error(exc):
                    time.sleep(step_sleep)

    # 仅在 2 轮强模型池全部不可用后才降级轻量保底模型
    for model_name in lite_models:
        for attempt in range(1, 3):
            try:
                logger.info("Calling fallback lite LLM: %s (attempt %d/2)...", model_name, attempt)
                content = _call_one(model_name, 65)
                ok_q, reason = _validate_us_output(content)
                if (ok_q or attempt == 2) and content:
                    content = polish_ai_markdown(content)
                    return (
                        content
                        + f"\n\n---\n*🤖 分析生成模型：`{model_name}` ｜ 免责声明：仅供投研辅助，3倍杠杆工具存在高波动损耗风险，不构成投资建议。*"
                    )
                logger.warning("Quality gate warning on fallback %s: %s", model_name, reason)
            except Exception as exc:
                logger.warning("Fallback model %s attempt %d failed: %s", model_name, attempt, exc)
                last_err = exc
                if attempt < 2 and _is_retryable_llm_error(exc):
                    time.sleep(10)
    raise RuntimeError(f"All configured LLM models failed after 2-round backoff. Last error: {last_err}")


def is_email_already_delivered(subject: str, min_sent_utc: dt.datetime) -> bool:
    """检查 Gmail 收件箱是否已在当期有效时段内收到相同主题日报，彻底杜绝重复发信（异常时放行保必达）"""
    sender_addr = (os.getenv("EMAIL_SENDER") or "").strip()
    sender_pwd = (os.getenv("EMAIL_PASSWORD") or "").strip()
    if not sender_addr or not sender_pwd or "@gmail.com" not in sender_addr.lower():
        return False
    try:
        import email as py_email
        import email.header as py_hdr
        import imaplib

        with imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=12) as imap:
            imap.login(sender_addr, sender_pwd)
            imap.select("INBOX", readonly=True)
            typ, data = imap.search(None, "ALL")
            if typ != "OK" or not data or not data[0]:
                return False
            for mid in reversed(data[0].split()[-35:]):
                _, msg_data = imap.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (DATE SUBJECT)])")
                if not msg_data or not isinstance(msg_data[0], tuple):
                    continue
                msg = py_email.message_from_bytes(msg_data[0][1])
                parts = py_hdr.decode_header(msg.get("Subject", ""))
                decoded_subj = "".join(
                    (p.decode(enc or "utf-8", errors="replace") if isinstance(p, bytes) else str(p))
                    for p, enc in parts
                ).strip()
                if decoded_subj != subject.strip():
                    continue
                date_hdr = (msg.get("Date") or "").strip()
                if date_hdr:
                    sent_dt = email.utils.parsedate_to_datetime(date_hdr).astimezone(dt.timezone.utc)
                    if sent_dt < min_sent_utc:
                        continue
                logger.info("Gmail Dedup: '%s' already delivered (Date: %s). Skipping duplicate.", subject, date_hdr)
                return True
    except Exception as exc:
        logger.warning("Gmail IMAP dedup check skipped (fail-open to guarantee delivery): %s", exc)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="US Stock Premarket & Postmarket Daily Report v2")
    parser.add_argument("--edition", choices=["premarket", "postmarket"], required=True, help="premarket=盘前日报, postmarket=收盘日报")
    parser.add_argument("--force-run", action="store_true", help="跳过交易日与美东小时门控强制运行")
    parser.add_argument("--allow-duplicate", action="store_true", help="允许在同一交易时段重复发送相同主题邮件")
    parser.add_argument("--check-ny-hour", type=int, default=None, help="仅当美东当前小时匹配时执行（DST双cron防重）")
    parser.add_argument("--target-date", type=str, default=None, help="指定回补交易日期 YYYY-MM-DD（默认自动推断当期交易日）")
    args = parser.parse_args()

    now_ny = dt.datetime.now(NY_TZ)
    now_bj = dt.datetime.now(BJ_TZ)
    if args.target_date:
        session_date = dt.date.fromisoformat(args.target_date.strip())
    elif args.edition == "postmarket" and now_ny.hour < 7:
        session_date = (now_ny - dt.timedelta(hours=8)).date()
    else:
        session_date = now_ny.date()
    ny_date_str = session_date.strftime("%Y-%m-%d")

    if not args.force_run:
        if args.check_ny_hour is not None and now_ny.hour != args.check_ny_hour:
            logger.info("Skipping run: current NY hour is %02d (expected %02d).", now_ny.hour, args.check_ny_hour)
            return 0
        if args.edition == "premarket" and not (4 <= now_ny.hour < 12):
            logger.warning("Skipping stale delayed premarket run: NY time %s outside 04:00-11:59 ET.", now_ny.strftime("%Y-%m-%d %H:%M %Z"))
            return 0
        if args.edition == "postmarket" and (7 <= now_ny.hour < 16):
            logger.warning("Skipping stale delayed postmarket run: NY time %s outside 16:00-06:59 ET.", now_ny.strftime("%Y-%m-%d %H:%M %Z"))
            return 0
        if not is_us_trading_day(session_date):
            logger.info("Skipping run: %s is not a NYSE trading session.", ny_date_str)
            return 0

    edition_cn = "盘前日报" if args.edition == "premarket" else "收盘日报"
    edition_icon = "🌅" if args.edition == "premarket" else "🌙"
    sub_desc = "美东 08:00 · 盘前行情 + 板块雷达 + 权重共振" if args.edition == "premarket" else "收盘后 2h · 盘前验真 + 盘中/盘后 + 5m黑匣子"
    subject = f"{edition_icon} {edition_cn} | 美股板块异动雷达 · QQQ · 半导体(SOXL/SOXS) · 金矿(GDXU/GDXD) - {ny_date_str}"
    anchor_hour_ny = 4 if args.edition == "premarket" else 16
    min_sent_utc = dt.datetime.combine(session_date, dt.time(anchor_hour_ny, 0), tzinfo=NY_TZ).astimezone(dt.timezone.utc)

    if not args.allow_duplicate and is_email_already_delivered(subject, min_sent_utc):
        return 0

    logger.info("Starting %s (%s)...", edition_cn, ny_date_str)
    data_tables_md, llm_context = build_data_markdown(args.edition, session_date, now_ny)
    ai_analysis_md = call_llm_analysis(args.edition, ny_date_str, llm_context)
    try:
        NewsHistoryTracker().record_report_news(
            ai_analysis_md,
            _LAST_US_RAW_NEWS,
            session_date,
            market="us",
            edition=args.edition,
        )
    except Exception as exc:
        logger.warning("NewsHistoryTracker save warning: %s", exc)

    header_md = (
        f"# {edition_icon} 美股{edition_cn}（{ny_date_str}）\n\n"
        f"> **版本**：**{edition_cn}**（{sub_desc}）  \n"
        f"> **生成时间**：美东 `{now_ny.strftime('%Y-%m-%d %H:%M %Z')}` ｜ 北京 `{now_bj.strftime('%Y-%m-%d %H:%M')}`\n\n"
        f"---\n\n"
    )

    full_report_md = f"{header_md}{ai_analysis_md}\n\n---\n\n{data_tables_md}\n"

    reports_dir = Path("reports")
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_file = reports_dir / f"us_{args.edition}_{session_date.strftime('%Y%m%d')}.md"
    report_file.write_text(full_report_md, encoding="utf-8")
    logger.info("Saved report to %s (%d chars)", report_file, len(full_report_md))

    cfg = get_config()
    sender = EmailSender(cfg)
    if sender._is_email_configured():
        if not args.allow_duplicate and is_email_already_delivered(subject, min_sent_utc):
            return 0
        ok = False
        for smtp_try in range(1, 4):
            ok = sender.send_to_email(content=full_report_md, subject=subject)
            if ok:
                break
            logger.warning("SMTP send attempt %d/3 failed for %s; retrying in 4s...", smtp_try, edition_cn)
            time.sleep(4)
        if not ok:
            logger.error("Failed to send %s email after 3 attempts!", edition_cn)
            return 1
        logger.info("Successfully sent email with subject: %s", subject)
    else:
        logger.warning("Email not configured; report saved locally only.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
