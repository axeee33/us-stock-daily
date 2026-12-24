#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
美股专属双版本日报生成器（盘前日报 & 收盘日报）
- 盘前日报 (premarket): 美东 08:00 ET（北京冬令时 21:00 / 夏令时 20:00，开盘前 1.5 小时）运行，聚焦隔夜/盘前行情、全市场板块异动资金风向、SOXX 权重股盘前共振与盘前新闻。
- 收盘日报 (postmarket): 美东 18:00 ET（北京冬令时次日 07:00 / 夏令时次日 06:00，收盘后 2 小时）运行，聚焦当日盘中全场表现 + 16:00-18:00 盘后异动、全市场板块资金流入雷达、权重股贡献度与盘中/盘后新闻。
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
import sys
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf
import litellm

from src.config import get_config, setup_env
from src.notification_sender.email_sender import EmailSender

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

# 1. 宏观与跨资产风向标
MACRO_TICKERS: List[Tuple[str, str]] = [
    ("SPY", "标普500 ETF(基准)"),
    ("NQ=F", "纳指100期货"),
    ("ES=F", "标普500期货"),
    ("GC=F", "COMEX黄金期货"),
    ("GDX", "金矿母ETF(GDX)"),
    ("DX-Y.NYB", "美元指数(DXY)"),
    ("^TNX", "10年期美债收益率"),
    ("^VIX", "VIX恐慌指数"),
]

# 2. 用户核心关注交易标的
CORE_TICKERS: List[Tuple[str, str, str]] = [
    ("QQQ", "纳指100 ETF", "纳指核心"),
    ("SOXX", "iShares半导体ETF", "半导体基准"),
    ("SOXL", "3倍做多半导体ETF", "半导体3X多"),
    ("SOXS", "3倍做空半导体ETF", "半导体3X空"),
    ("GDXU", "MicroSectors 3倍做多金矿ETN", "金矿3X多"),
    ("GDXD", "MicroSectors 3倍做空金矿ETN", "金矿3X空"),
]

# 3. 美股全市场 11 大 GICS 行业 ETF + 8 大高敏新兴赛道/风格 ETF（捕捉新板块资金异动！）
US_SECTOR_ETFS: List[Tuple[str, str, str, str]] = [
    # 标普 11 大一级行业
    ("XLK", "科技板块", "GICS一级行业", "technology stocks XLK"),
    ("XLF", "金融银行", "GICS一级行业", "financial bank stocks XLF"),
    ("XLV", "医疗保健", "GICS一级行业", "healthcare stocks XLV"),
    ("XLE", "传统能源/油气", "GICS一级行业", "energy oil gas stocks XLE"),
    ("XLI", "工业制造/基建", "GICS一级行业", "industrial stocks XLI"),
    ("XLY", "可选消费", "GICS一级行业", "consumer discretionary stocks XLY"),
    ("XLP", "必选消费(防御)", "GICS一级行业", "consumer staples stocks XLP"),
    ("XLU", "公用事业/AI电力", "GICS一级行业", "utilities power grid stocks XLU"),
    ("XLB", "原材料/化工矿业", "GICS一级行业", "materials stocks XLB"),
    ("XLRE", "房地产/REITs", "GICS一级行业", "real estate REIT stocks XLRE"),
    ("XLC", "通信与互联网传媒", "GICS一级行业", "communication services stocks XLC"),
    # 新兴高弹性赛道与大小盘轮动
    ("IGV", "AI软件与SaaS", "新兴主题赛道", "software SaaS stocks IGV"),
    ("XBI", "生物科技/创新药", "新兴主题赛道", "biotech stocks XBI"),
    ("URA", "核电与铀矿", "新兴主题赛道", "nuclear uranium stocks URA"),
    ("ITA", "军工与商业航天", "新兴主题赛道", "aerospace defense stocks ITA"),
    ("IBIT", "比特币/加密资产", "新兴主题赛道", "bitcoin ETF crypto stocks IBIT"),
    ("KWEB", "中概互联网", "新兴主题赛道", "China internet stocks KWEB"),
    ("IWM", "罗素2000中小盘", "大小盘风格", "Russell 2000 small cap stocks IWM"),
    ("TLT", "20年+长端美债", "跨资产避险", "Treasury bonds TLT"),
]

# 4. SOXX 前十大核心权重股（合计占比约 61%）+ 关键晶圆/设备风向标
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
    ("TSM", "台积电(ADR联动)", 0.0),
    ("AMAT", "应用材料(设备龙头)", 3.8),
]

# 5. 金矿底层核心龙头（驱动 GDX / GDXU / GDXD）
GOLD_MINER_WEIGHTS: List[Tuple[str, str]] = [
    ("NEM", "纽蒙特矿业(GDX第一权重)"),
    ("AEM", "伊格尔矿业(GDX第二权重)"),
    ("WPM", "惠顿贵金属(GDX第三权重)"),
]

# 6. 作战室盘中买点复盘扩展主线标的（存储芯片 / 定制芯片 / 乳清消费 / 现货黄金ETF）
WAR_ROOM_EXTRA_TICKERS: List[Tuple[str, str, str, str]] = [
    ("GLD", "SPDR黄金ETF", "黄金与金矿", "SPY"),
    ("MRVL", "迈威尔科技(定制芯片/光互连)", "半导体", "SOXX"),
    ("SNDK", "闪迪(NAND/企业SSD)", "存储芯片", "SOXX"),
    ("WDC", "西部数据(存储)", "存储芯片", "SOXX"),
    ("STX", "希捷科技(大容量存储)", "存储芯片", "SOXX"),
    ("BRBR", "BellRing(蛋白粉/乳清下游)", "乳清消费", "SPY"),
    ("SMPL", "Simply Good(高蛋白消费)", "乳清消费", "SPY"),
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
                        _TENCENT_US_CACHE[s] = {"close": c_px, "prev_close": p_px, "open": o_px, "high": h_px, "low": l_px, "trade_date": t_date}
                except Exception:
                    continue
        logger.info("Preloaded %d official US exchange reference quotes from Tencent.", len(_TENCENT_US_CACHE))
    except Exception as exc:
        logger.warning("Tencent US reference preload skipped: %s", exc)


def fetch_symbol_snapshot(symbol: str, edition: str, fetch_news: bool = True) -> Dict[str, Any]:
    """拉取日线技术指标（含近5日动量）+ 5分钟级盘前/盘中/盘后分时精确切分（自动修补雅虎盘后时段当日日线 Close=NaN 问题）"""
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
            # 若当日常规交易已接近或完成收盘（>=15:50 ET），优先取雅虎官方 regularMarketPrice 收盘集合竞价精确值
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

        # 1) 修补雅虎财经在美股收盘后~午夜清算前当日 1D K线 Close=NaN 的已知缺陷
        for idx_val in list(raw_hist_d.index):
            if pd.isna(raw_hist_d.loc[idx_val, "Close"]):
                r_date = pd.Timestamp(idx_val).date()
                patched = _resolve_intraday_regular_bar(r_date)
                if patched:
                    raw_hist_d.loc[idx_val, "Close"] = patched["Close"]
                    if pd.isna(raw_hist_d.loc[idx_val, "Open"]) or float(raw_hist_d.loc[idx_val, "Open"] or 0) <= 0:
                        raw_hist_d.loc[idx_val, "Open"] = patched["Open"]
                    if pd.isna(raw_hist_d.loc[idx_val, "High"]) or float(raw_hist_d.loc[idx_val, "High"] or 0) <= 0:
                        raw_hist_d.loc[idx_val, "High"] = patched["High"]
                    else:
                        raw_hist_d.loc[idx_val, "High"] = max(float(raw_hist_d.loc[idx_val, "High"]), patched["Close"])
                    if pd.isna(raw_hist_d.loc[idx_val, "Low"]) or float(raw_hist_d.loc[idx_val, "Low"] or 0) <= 0:
                        raw_hist_d.loc[idx_val, "Low"] = patched["Low"]
                    else:
                        raw_hist_d.loc[idx_val, "Low"] = min(float(raw_hist_d.loc[idx_val, "Low"]), patched["Close"])
                    if pd.isna(raw_hist_d.loc[idx_val, "Volume"]) or float(raw_hist_d.loc[idx_val, "Volume"] or 0) <= 0:
                        raw_hist_d.loc[idx_val, "Volume"] = patched["Volume"]

        hist_d = raw_hist_d.dropna(subset=["Close"]).copy()
        if hist_d.empty:
            return out

        # 2) 若当日常规交易已开盘/收盘但 1D 表尚未生成当日行，则直接用 5m 常规时段合成当日日线行（盘前 08:30 因尚无 09:30+ K线不会误合成）
        if hist_5m is not None and not hist_5m.empty:
            existing_dates = {pd.Timestamp(x).date() for x in hist_d.index}
            min_existing = min(existing_dates)
            added_any = False
            for d_5m in sorted({ts.date() for ts in hist_5m.index}):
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
        tq = _TENCENT_US_CACHE.get(symbol.upper())
        if tq and tq.get("trade_date") == last_bar_date.isoformat() and tq.get("prev_close", 0) > 0:
            tq_prev = float(tq["prev_close"])
            if prev_close <= 0 or abs(prev_close - tq_prev) / tq_prev > 0.003:
                logger.warning("[%s] Yahoo prev_close=%.2f != exchange %.2f; auto-corrected!", symbol, prev_close, tq_prev)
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

        # 近 5 个交易日累计涨跌幅（识别连续资金流入趋势）
        chg_5d_pct: Optional[float] = None
        if len(closes) >= 6:
            base_5d = float(closes.iloc[-6])
            if base_5d > 0:
                chg_5d_pct = round(((reg_close - base_5d) / base_5d) * 100.0, 2)

        recent10_high = round(float(hist_d["High"].tail(10).max()), 2)
        recent10_low = round(float(hist_d["Low"].tail(10).min()), 2)
        ma60 = round(float(closes.tail(60).mean()), 2) if len(closes) >= 60 else None

        # Wilder ATR(14)、20日年化实现波动率与 Kaufman 20日趋势效率比 (Efficiency Ratio，识别杠杆ETF震荡磨损期)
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
                "ma60": ma60,
                "rsi14": rsi14,
                "atr14": atr14,
                "ann_vol_20d": ann_vol_20d,
                "er_20d": er_20d,
                "recent10_high": recent10_high,
                "recent10_low": recent10_low,
            }
        )

        if hist_5m is not None and not hist_5m.empty:
            latest_session_date = hist_5m.index[-1].date()
            day_bars = hist_5m[hist_5m.index.date == latest_session_date]

            pre_bars = day_bars[(day_bars.index.time >= dt.time(4, 0)) & (day_bars.index.time < dt.time(9, 30))]
            intra_bars = day_bars[(day_bars.index.time >= dt.time(9, 30)) & (day_bars.index.time < dt.time(16, 0))]
            post_bars = day_bars[day_bars.index.time >= dt.time(16, 0)]

            ref_prev_close = reg_close if (edition == "premarket" and last_bar_date < latest_session_date) else prev_close

            if not pre_bars.empty:
                pre_last = float(pre_bars["Close"].iloc[-1])
                pre_high = float(pre_bars["High"].max())
                pre_low = float(pre_bars["Low"].min())
                pre_vol = int(pre_bars["Volume"].sum())
                pre_chg = round(((pre_last - ref_prev_close) / ref_prev_close) * 100.0, 2) if ref_prev_close else None
                out.update(
                    {
                        "ext_session_date": latest_session_date.isoformat(),
                        "pre_price": round(pre_last, 2),
                        "pre_chg_pct": pre_chg,
                        "pre_high": round(pre_high, 2),
                        "pre_low": round(pre_low, 2),
                        "pre_vol": pre_vol,
                        "pre_time": pre_bars.index[-1].strftime("%H:%M ET"),
                    }
                )

            if not post_bars.empty:
                base_reg_close = reg_close if last_bar_date == latest_session_date else (
                    float(intra_bars["Close"].iloc[-1]) if not intra_bars.empty else reg_close
                )
                post_last = float(post_bars["Close"].iloc[-1])
                post_high = float(post_bars["High"].max())
                post_low = float(post_bars["Low"].min())
                post_vol = int(post_bars["Volume"].sum())
                post_chg = round(((post_last - base_reg_close) / base_reg_close) * 100.0, 2) if base_reg_close else None
                out.update(
                    {
                        "ext_session_date": latest_session_date.isoformat(),
                        "post_price": round(post_last, 2),
                        "post_chg_pct": post_chg,
                        "post_high": round(post_high, 2),
                        "post_low": round(post_low, 2),
                        "post_vol": post_vol,
                        "post_time": post_bars.index[-1].strftime("%H:%M ET"),
                    }
                )

            # 保存收盘日报专用的当日常规时段 5 分钟 VWAP 与量比序列（供《昨夜未盯盘买点复盘》使用）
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
                    bo = float(brow["Open"])
                    bh = float(brow["High"])
                    bl = float(brow["Low"])
                    bc = float(brow["Close"])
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
                    ts_bj_str = ts_idx.astimezone(BJ_TZ).strftime("%m-%d %H:%M")
                    bars_5m_list.append(
                        {
                            "ts_et": ts_idx.strftime("%Y-%m-%d %H:%M"),
                            "hm_et": ts_idx.strftime("%H:%M"),
                            "ts_bj": ts_bj_str,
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
            raw_news = ticker.news or []
            for item in raw_news[:4]:
                content = item.get("content") if isinstance(item, dict) else None
                if isinstance(content, dict):
                    title = (content.get("title") or "").strip()
                    pub = (content.get("pubDate") or content.get("displayTime") or "").strip()
                    summary = (content.get("summary") or "").strip()
                    if title:
                        parsed_news.append(
                            {
                                "symbol": symbol,
                                "title": title,
                                "pub_time": pub[:16].replace("T", " "),
                                "summary": summary[:160],
                            }
                        )
        out["news"] = parsed_news
    except Exception as exc:
        logger.warning("Failed fetching snapshot for %s: %s", symbol, exc)
    return out


def fetch_google_news_rss(query: str, max_items: int = 8) -> List[Dict[str, str]]:
    url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"
    results: List[Dict[str, str]] = []
    try:
        resp = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
        for item in root.findall(".//item")[:max_items]:
            title = (item.findtext("title") or "").strip()
            pub_date = (item.findtext("pubDate") or "").strip()
            if pub_date:
                try:
                    dt_obj = email.utils.parsedate_to_datetime(pub_date).astimezone(NY_TZ)
                    pub_date = dt_obj.strftime("%m-%d %H:%M ET")
                except Exception:
                    pub_date = pub_date[:22]
            if title:
                results.append({"title": title, "pub_time": pub_date})
    except Exception as exc:
        logger.warning("Google News RSS fetch failed (%s): %s", query, exc)
    return results


def fmt_pct(val: Optional[float]) -> str:
    if val is None:
        return "N/A"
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
        return "📈 连续吸筹走强"
    if (spy_chg is not None and spy_chg < -0.5) and active_chg > -0.1:
        return "🛡️ 逆势避险流入"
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


def fetch_war_room_panic_thermometer(vix_fallback: Optional[float] = None) -> Dict[str, Any]:
    """拉取作战室期权与波动率恐慌温度计：Cboe VIX / VIX3M 期限倒挂比 / VXN / Equity Put-Call / SqueezeMetrics DIX & GEX"""
    hdrs = {"User-Agent": "Mozilla/5.0 InvestmentWarRoom/2.0"}
    out: Dict[str, Any] = {
        "vix": vix_fallback,
        "vix3m": None,
        "vxn": None,
        "term_ratio": None,
        "pc_equity": None,
        "pc_index": None,
        "dix": None,
        "spx_gex_m": None,
        "obs_date": None,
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
        clues.append(f"VIX 突破恐慌线({vix:.2f}≥30)")
    if term and term >= 1.0:
        clues.append(f"VIX/VIX3M 期限结构倒挂({term:.2f}≥1.00，近端极度恐慌)")
    elif term and term >= 0.96:
        clues.append(f"VIX/VIX3M 逼近倒挂临界({term:.2f})")
    if vxn and vxn >= 31:
        clues.append(f"纳指波动率 VXN 显著高企({vxn:.2f})")
    if pce and pce >= 0.80:
        clues.append(f"Cboe 个股 Put/Call 看跌保护拥挤({pce:.2f}≥0.80)")
    if dix and dix >= 45.0:
        clues.append(f"暗池 DIX 买盘吸筹活跃({dix:.1f}%≥45%)")

    hard_cnt = sum([bool(vix and vix >= 28), bool(term and term >= 1.0), bool(pce and pce >= 0.80)])
    if hard_cnt >= 2:
        badge = "🟢 恐慌高赔率窗口（期权保护极度拥挤，关注盘中急杀收回 VWAP 右侧低吸）"
    elif hard_cnt == 1 or (vix and vix >= 22) or (vxn and vxn >= 29):
        badge = "🟡 波动抬升观察区（隐含波动率抬升但尚未全面出清，忌重仓死扛3X杠杆，只做急杀承接）"
    elif vix and vix <= 14.5 and (pce and pce <= 0.55):
        badge = "🔴 乐观过热警惕区（VIX 与 Put/Call 极低，追高 3X 杠杆性价比偏低）"
    else:
        badge = "⚪ 常态交易区间（未处极端恐慌，以板块与主线相对强弱择优为主）"

    out["badge"] = badge
    out["clues"] = clues
    return out


def build_leveraged_atr_markdown(snap_by_sym: Dict[str, Dict[str, Any]]) -> str:
    """生成 3X 杠杆工具波动磨损预警与底层 1.5x ATR 技术防守仓位表（按单笔承受总资金 1% 风险换算）"""
    pairs = [
        ("SOXL", "3倍做多半导体", "SOXX", 3.0, "LONG"),
        ("SOXS", "3倍做空半导体", "SOXX", 3.0, "SHORT"),
        ("GDXU", "3倍做多金矿", "GDX", 3.0, "LONG"),
        ("GDXD", "3倍做空金矿", "GDX", 3.0, "SHORT"),
    ]
    rows_md = [
        "### 🛡️ 3倍杠杆工具波动磨损灯 & 底层 1.5×ATR 技术防守位（按单笔 1% 总资金风险预算）",
        "| 杠杆代码 | 收盘价 | 底层锚点 | 20D趋势效率 / 年化波动 | 磨损环境定性 | 底层 1.5×ATR 防守位 | 映射3X参考止损 | 单笔1%风险建议仓位上限 |",
        "| :--- | :---: | :---: | :---: | :--- | :---: | :---: | :---: |",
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

        if er is not None and er < 0.20 and u_vol >= 26.0:
            drag_str = "🔴 **震荡绞肉期**（磨损剧烈·忌隔夜死拿）"
        elif er is not None and er >= 0.35:
            drag_str = "🟢 **单边顺风期**（趋势清晰·可拿小波段）"
        else:
            drag_str = "🟡 **温和震荡期**（仅逢支撑分批试仓）"

        u_stop_pct = 1.5 * (u_atr / u_px) if u_px > 0 else 0.03
        u_stop_px = round(u_px * (1.0 - u_stop_pct if direction == "LONG" else 1.0 + u_stop_pct), 2)
        l_stop_pct = min(0.45, max(0.03, u_stop_pct * lev))
        l_stop_px = round(l_px * (1.0 - l_stop_pct), 2)
        max_pos_pct = round(min(35.0, (1.0 / (l_stop_pct * 100.0)) * 100.0), 1)
        er_str = f"ER `{er:.2f}` / `{u_vol:.0f}%`" if er is not None else f"— / `{u_vol:.0f}%`"
        rows_md.append(
            f"| **`{l_sym}`** ({l_name}) | **{l_px:.2f}** | `{u_sym}` ({u_px:.2f}) | {er_str} | {drag_str} | "
            f"`{u_sym}` {'跌破' if direction == 'LONG' else '突破'} **{u_stop_px:.2f}** (-{u_stop_pct*100:.1f}%) | "
            f"**{l_stop_px:.2f}** (-{l_stop_pct*100:.1f}%) | **≤ {max_pos_pct:.1f}% 总仓位** |"
        )
    return "\n".join(rows_md)


def build_intraday_buypoints_markdown(
    snap_by_sym: Dict[str, Dict[str, Any]],
    panic_info: Dict[str, Any],
) -> str:
    """
    作战室夜间美股黑匣子：回溯当日常规时段 (09:30–16:00 ET) 5分钟 VWAP + 相对强弱差，
    识别未盯盘时段出现的多维数据共振买点，并用 16:00 收盘（及盘后最新价）诚实定性真假突破。
    """
    # (symbol, label, pillar, benchmark, leveraged_exec)
    targets: List[Tuple[str, str, str, str, str]] = [
        ("QQQ", "纳指100 ETF", "纳指核心", "SPY", "QQQ"),
        ("SOXX", "半导体ETF", "半导体", "SPY", "SOXL"),
        ("NVDA", "英伟达", "半导体", "SOXX", "NVDA"),
        ("AMD", "超威半导体", "半导体", "SOXX", "AMD"),
        ("AVGO", "博通", "半导体", "SOXX", "AVGO"),
        ("MRVL", "迈威尔科技", "半导体", "SOXX", "MRVL"),
        ("TSM", "台积电", "半导体", "SOXX", "TSM"),
        ("AMAT", "应用材料", "半导体", "SOXX", "AMAT"),
        ("MU", "美光科技", "存储芯片", "SOXX", "MU"),
        ("SNDK", "闪迪", "存储芯片", "SOXX", "SNDK"),
        ("WDC", "西部数据", "存储芯片", "SOXX", "WDC"),
        ("STX", "希捷科技", "存储芯片", "SOXX", "STX"),
        ("GDX", "金矿ETF", "黄金与金矿", "GLD", "GDXU"),
        ("NEM", "纽蒙特矿业", "黄金与金矿", "GDX", "NEM"),
        ("AEM", "伊格尔矿业", "黄金与金矿", "GDX", "AEM"),
        ("BRBR", "BellRing乳清蛋白", "乳清消费", "SPY", "BRBR"),
        ("SMPL", "Simply Good高蛋白", "乳清消费", "SPY", "SMPL"),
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
                tags = []
                if vxn_lvl and vxn_lvl >= 27 and pillar in ("半导体", "存储芯片"):
                    tags.append(f"VXN高波({vxn_lvl:.1f})")
                elif vix_lvl and vix_lvl >= 22:
                    tags.append(f"VIX抬升({vix_lvl:.1f})")
                if near_daily_sup:
                    tags.append("叠加日线支撑/超跌")
                tag_str = f"（{' · '.join(tags)}）" if tags else ""
                sc = 66.0 + min(18.0, b["vol_ratio"] * 5.0) + (8.0 if near_daily_sup else 0.0) + min(10.0, abs(b["drop_from_high_pct"]) * 2.0)
                candidates.append(
                    _evaluate_intraday_candidate(
                        sym, cn_name, pillar, bench_sym, exec_sym, i, s_bars, ts_maps.get(exec_sym) or {},
                        "恐慌急杀承接", b["running_low"], sc, snap.get("post_price"),
                        f"`{sym}` 盘中急杀至 {b['running_low']:.2f}（日内回撤 {b['drop_from_high_pct']:.1f}%）后，放量 {b['vol_ratio']:.1f}x 阳线重新站回日内 VWAP({b['vwap']:.2f}){tag_str}",
                    )
                )

            # 2) 相对强弱领涨确认 (RS Reversal)
            k2 = (sym, "RS")
            if sym != "QQQ" and i - cooldowns.get(k2, -99) >= 18:
                hi6 = max(x["close"] for x in s_bars[i - 6 : i])
                sibs = [
                    s2 for s2, _, p2, b2, _ in targets
                    if s2 != sym and p2 == pillar and b2 == bench_sym
                    and ((ts_maps.get(s2) or {}).get(b["ts_et"]) or {}).get("ret_pct", -99) - bench_ret >= 0.7
                ]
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
                    sib_txt = f"，且同板块 `{'/'.join(sibs[:2])}` 同步走强共振" if sibs else ""
                    stop_ref = min(x["low"] for x in s_bars[max(0, i - 4) : i + 1])
                    sc = 68.0 + min(18.0, rs_spread * 4.5) + min(10.0, b["vol_ratio"] * 4.0) + (8.0 if sibs else 0.0)
                    candidates.append(
                        _evaluate_intraday_candidate(
                            sym, cn_name, pillar, bench_sym, exec_sym, i, s_bars, ts_maps.get(exec_sym) or {},
                            "相对强弱领涨确认", stop_ref, sc, snap.get("post_price"),
                            f"基准 `{bench_sym}` 偏弱({bench_ret:+.2f}%)时，`{sym}` 拒绝跟跌并站稳 VWAP({b['vwap']:.2f})上方，相对 `{bench_sym}` 强弱差 30 分钟内拉大至 {rs_spread:+.2f}%（量比 {b['vol_ratio']:.1f}x）{sib_txt}",
                        )
                    )

            # 3) 日线支撑 + 盘中二次回踩抬高低点 (Higher Low)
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
                            "日线支撑二次确认", l2, sc, snap.get("post_price"),
                            f"`{sym}` 处于日线支撑/低RSI区，早盘探底 {l1:.2f} 后，盘中二次回踩 {l2:.2f} 抬高低点(Higher Low)并突破站上 VWAP({b['vwap']:.2f})",
                        )
                    )

    # 合并同一标的 15 分钟内叠加触发的多种形态，优选前 6 个代表性窗口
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
                merged[-1]["pattern"] += f" + {c['pattern']}"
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
        if len(picked) >= 6:
            break
    picked.sort(key=lambda x: x["ts_et"])

    md = ["## 六、 昨夜美股盘中买点复盘（未盯盘时段 5m VWAP + 相对强弱黑匣子回放）"]
    if not picked:
        spy_bars = (snap_by_sym.get("SPY") or {}).get("_intra_5m") or []
        spy_note = ""
        if spy_bars:
            above_pct = sum(1 for x in spy_bars if x["close"] >= x["vwap"]) / len(spy_bars) * 100.0
            spy_note = f"（`SPY` 全场 {above_pct:.0f}% 时间位于日内 VWAP 上方）"
        md.append(
            f"> **昨夜无合格多维共振买点**{spy_note}：核心标的在下半场未出现满足“急杀放量收回 VWAP”或“逆势强弱背离突破”的标准窗口，不熬夜盯盘未错过高赔率买点。"
        )
        return "\n".join(md)

    wins = sum(1 for x in picked if x["tag"] == "WIN")
    fades = sum(1 for x in picked if x["tag"] == "FADE")
    fails = sum(1 for x in picked if x["tag"] == "FAIL")
    md.append(
        f"> 夜间黑匣子共捕捉到 **{len(picked)} 个**盘中数据共振窗口（收盘确认有效 **{wins}** 个 ｜ 日内有效尾盘回吐 **{fades}** 个 ｜ 诱多破位证伪 **{fails}** 个）：\n"
    )
    md.append("| 北京时间 (美东) | 主线 / 标的 | 触发价 (3X映射) | 共振形态 | 至16:00收盘 | 盘中最高 / 最大回撤 | 收盘定性结论 |")
    md.append("| :--- | :--- | :---: | :--- | :---: | :---: | :--- |")
    for s in picked:
        ex_str = f"**{s['entry_px']:.2f}** (`{s['exec_sym']}`@{s['exec_px']:.2f})" if (s["exec_sym"] != s["symbol"] and s["exec_px"]) else f"**{s['entry_px']:.2f}**"
        md.append(
            f"| `{s['ts_bj']}` ({s['hm_et']} ET) | {s['pillar']} **`{s['symbol']}`** | {ex_str} | {s['pattern']} | "
            f"{fmt_pct(s['post_ret'])} | +{s['max_gain']:.2f}% / {s['max_dd']:.2f}% | **{s['label']}** |"
        )
    md.append("")
    for s in picked:
        md.append(f"- **北京时间 `{s['ts_bj']}`｜`{s['symbol']}` ({s['cn_name']}) · {s['pattern']}【{s['label']}】**")
        md.append(f"  - **触发依据**：{s['trigger_desc']}。")
        md.append(f"  - **后续检验**：{s['outcome_desc']}")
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

    ex_ret_note = ""
    if exec_px and exec_sym != sym:
        ex_end = exec_ts_map.get(last_b["ts_et"])
        if ex_end and exec_px > 0:
            ex_r = ((float(ex_end["close"]) / exec_px) - 1.0) * 100.0
            ex_ret_note = f"（对应 `{exec_sym}` 至收盘 `{ex_r:+.2f}%`）"

    ah_note = ""
    if after_hours_px and close_px > 0:
        ah_chg = ((after_hours_px / close_px) - 1.0) * 100.0
        if abs(ah_chg) >= 0.6:
            ah_note = f"；16:00后盘后最新 {after_hours_px:.2f}（盘后 `{ah_chg:+.2f}%`）"

    if not breached and post_ret >= 0.65 and close_px >= end_vwap * 0.998:
        tag, label = "WIN", "✅ 真买点 · 收盘确认"
        out_desc = f"触发后未破防守位 {stop_ref:.2f}，盘中最高冲至 +{max_gain:.2f}%，16:00 收于 {close_px:.2f}（较买点 `{post_ret:+.2f}%`）并稳守日终 VWAP 上方{ex_ret_note}{ah_note}。"
    elif max_gain >= 1.0 and (post_ret < 0.65 or close_px < end_vwap * 0.998):
        tag, label = "FADE", "⚠️ 日内有效 · 尾盘回吐"
        out_desc = f"触发后一度冲高 +{max_gain:.2f}%，但尾盘回吐至 {close_px:.2f}（较买点 `{post_ret:+.2f}%`），仅属日内短线脉冲窗口、非隔夜趋势买点{ah_note}。"
    elif breached or post_ret <= -0.5:
        tag, label = "FAIL", "❌ 诱多证伪 · 跌破防守"
        out_desc = f"触发后反抽仅 +{max_gain:.2f}%，随后跌破盘中防守位 {stop_ref:.2f}（最大回撤 {max_dd:.2f}%，至收盘 `{post_ret:+.2f}%`），弱势盘面单次收回 VWAP 属假突破{ah_note}。"
    else:
        tag, label = "FLAT", "➖ 窄幅整理 · 盈亏平衡"
        out_desc = f"触发后未破防守位 {stop_ref:.2f}，至收盘窄幅波动（最高 +{max_gain:.2f}%，收盘 `{post_ret:+.2f}%`）{ah_note}。"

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


def build_data_markdown(edition: str, now_ny: dt.datetime) -> Tuple[str, str]:
    """采集全量行情、全市场19大板块异动雷达与新闻，返回 (结构化数据面板 Markdown, 供 LLM 研判的完整上下文)"""
    _all_syms = [s for s, _ in MACRO_TICKERS] + [s for s, _, _ in CORE_TICKERS] + [s for s, _, _, _ in US_SECTOR_ETFS] + [s for s, _, _ in SOXX_WEIGHT_TICKERS] + [s for s, _ in GOLD_MINER_WEIGHTS] + [x[0] for x in globals().get("WAR_ROOM_EXTRA_TICKERS", [])]
    _preload_tencent_us_quotes(_all_syms)
    logger.info("Fetching macro & cross-asset indicators...")
    macro_snaps = [(sym, name, fetch_symbol_snapshot(sym, edition, fetch_news=False)) for sym, name in MACRO_TICKERS]
    spy_snap = next((s for sym, _, s in macro_snaps if sym == "SPY" and s.get("ok")), {})
    spy_ref_chg = (
        spy_snap.get("pre_chg_pct")
        if (edition == "premarket" and spy_snap.get("pre_chg_pct") is not None)
        else spy_snap.get("reg_chg_pct")
    )

    logger.info("Fetching core ETFs/ETNs (QQQ, SOXX, SOXL, SOXS, GDXU, GDXD)...")
    core_snaps = [(sym, name, tag, fetch_symbol_snapshot(sym, edition, fetch_news=True)) for sym, name, tag in CORE_TICKERS]

    logger.info("Fetching 19 US Sector & Thematic ETFs for capital rotation radar...")
    sector_rows: List[Dict[str, Any]] = []
    for sym, name, group, kw in US_SECTOR_ETFS:
        snap = fetch_symbol_snapshot(sym, edition, fetch_news=False)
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

    # 动态针对排名前 3 的异动领涨板块补充专项新闻抓取（发现新板块为什么涨！）
    top_anomaly_sectors = [r for r in sector_rows[:3] if (r["active_chg"] or 0) > -0.2]
    sector_specific_rss: List[Tuple[str, List[Dict[str, str]]]] = []
    for sr in top_anomaly_sectors:
        q = f"({sr['kw']}) when:1d"
        sector_specific_rss.append((f"{sr['name']}({sr['sym']})", fetch_google_news_rss(q, max_items=4)))

    sector_rotation_rss = fetch_google_news_rss(
        '("sector rotation" OR "stock market sectors" OR "S&P 500 sectors" OR "ETF inflows") when:2d',
        max_items=6,
    )

    logger.info("Fetching SOXX top weighted semiconductor stocks...")
    soxx_snaps = [(sym, name, weight, fetch_symbol_snapshot(sym, edition, fetch_news=True)) for sym, name, weight in SOXX_WEIGHT_TICKERS]

    logger.info("Fetching Gold Miners top holdings (NEM, AEM, WPM)...")
    miner_snaps = [(sym, name, fetch_symbol_snapshot(sym, edition, fetch_news=True)) for sym, name in GOLD_MINER_WEIGHTS]

    extra_war_room_snaps: List[Tuple[str, str, str, str, Dict[str, Any]]] = []
    panic_info: Dict[str, Any] = {}
    if edition == "postmarket":
        logger.info("Fetching War Room extra four-pillar tickers (GLD, MRVL, SNDK, WDC, STX, BRBR, SMPL) & Cboe Panic Thermometer...")
        extra_war_room_snaps = [
            (sym, name, pillar, bench, fetch_symbol_snapshot(sym, edition, fetch_news=False))
            for sym, name, pillar, bench in WAR_ROOM_EXTRA_TICKERS
        ]
        vix_snap = next((s for sym, _, s in macro_snaps if sym == "^VIX" and s.get("ok")), {})
        panic_info = fetch_war_room_panic_thermometer(vix_fallback=vix_snap.get("reg_close"))

    logger.info("Fetching real-time sector RSS news...")
    semi_rss = fetch_google_news_rss("(SOXX OR SOXL OR NVDA OR AMD OR AVGO OR Micron) stock when:1d", max_items=8)
    gold_rss = fetch_google_news_rss("(Gold Miners OR GDX OR GDXU OR Newmont OR gold price) when:1d", max_items=6)
    macro_rss = fetch_google_news_rss("(Nasdaq QQQ OR Federal Reserve OR Treasury yields) market when:1d", max_items=6)

    lines: List[str] = []

    # 一、宏观与跨市场风向标
    lines.append("## 一、 宏观与跨市场风向标")
    if edition == "premarket":
        lines.append("| 指标 | 代码 | 前收盘 | 最新/盘前 | 变动幅度 | RSI(14) |")
        lines.append("| :--- | :--- | :---: | :---: | :---: | :---: |")
        for sym, name, s in macro_snaps:
            if not s.get("ok"):
                continue
            cur_p = s.get("pre_price") or s.get("reg_close")
            cur_chg = s.get("pre_chg_pct") if s.get("pre_chg_pct") is not None else s.get("reg_chg_pct")
            lines.append(f"| {name} | `{sym}` | {s.get('prev_close')} | **{cur_p}** | {fmt_pct(cur_chg)} | {s.get('rsi14') or 'N/A'} |")
    else:
        lines.append("| 指标 | 代码 | 当日收盘 | 日内涨跌 | 盘后最新 | 盘后变动 | RSI(14) |")
        lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: |")
        for sym, name, s in macro_snaps:
            if not s.get("ok"):
                continue
            post_p = s.get("post_price") or "—"
            post_c = fmt_pct(s.get("post_chg_pct")) if s.get("post_chg_pct") is not None else "—"
            lines.append(f"| {name} | `{sym}` | **{s.get('reg_close')}** | {fmt_pct(s.get('reg_chg_pct'))} | {post_p} | {post_c} | {s.get('rsi14') or 'N/A'} |")

        if panic_info:
            lines.append("")
            lines.append(f"> 🌡️ **作战室期权与波动率恐慌温度计**：**{panic_info.get('badge', '')}**  ")
            p_metrics = [
                f"`VIX`: **{panic_info.get('vix') or '—'}**",
                f"`VIX/VIX3M 期限比`: **{panic_info.get('term_ratio') or '—'}** (>1.00倒挂)",
                f"`VXN(纳指波幅)`: **{panic_info.get('vxn') or '—'}**",
                f"`Equity Put/Call`: **{panic_info.get('pc_equity') or '—'}** (≥0.80拥挤)",
                f"`暗池 DIX`: **{str(panic_info['dix']) + '%' if panic_info.get('dix') is not None else '—'}**",
                f"`SPX GEX`: **{str(int(panic_info['spx_gex_m'])) + 'M' if panic_info.get('spx_gex_m') is not None else '—'}**",
            ]
            lines.append("> " + " ｜ ".join(p_metrics))
            if panic_info.get("clues"):
                lines.append(f"> ⚠️ **触发线索**：{' ； '.join(panic_info['clues'])}")

    lines.append("")

    # 二、美股全市场板块异动与资金流向雷达（新增！）
    lines.append("## 二、 美股全市场板块异动与新资金关注雷达（11大行业 + 8大热门赛道）")
    if edition == "premarket":
        lines.append("| 排名 | 板块名称 | ETF代码 | 分类 | 昨收 | 盘前价 | 盘前涨跌 | 相对SPY超额 | 近5日累计 | 盘前成交量 | 资金异动信号 |")
        lines.append("| :---: | :--- | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |")
        for rank_i, r in enumerate(sector_rows, 1):
            s = r["snap"]
            pre_p = f"**{s.get('pre_price')}**" if s.get("pre_price") else f"{s.get('reg_close')}(昨)"
            rel_s = f"{r['rel_spy']:+.2f}%" if r["rel_spy"] is not None else "—"
            c5_s = f"{s['chg_5d_pct']:+.2f}%" if s.get("chg_5d_pct") is not None else "—"
            pv_s = f"{s.get('pre_vol', 0):,}" if s.get("pre_vol") else "—"
            lines.append(
                f"| {rank_i} | **{r['name']}** | `{r['sym']}` | {r['group']} | {s.get('reg_close')} | {pre_p} | "
                f"{fmt_pct(r['active_chg'])} | {rel_s} | {c5_s} | {pv_s} | {r['signal']} |"
            )
    else:
        lines.append("| 排名 | 板块名称 | ETF代码 | 分类 | 收盘价 | 当日涨跌 | 相对SPY超额 | 量比(20D) | 近5日累计 | 盘后涨跌 | RSI(14) | 资金异动信号 |")
        lines.append("| :---: | :--- | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |")
        for rank_i, r in enumerate(sector_rows, 1):
            s = r["snap"]
            rel_s = f"{r['rel_spy']:+.2f}%" if r["rel_spy"] is not None else "—"
            vr_s = f"**{s.get('vol_ratio')}x**" if (s.get("vol_ratio") or 0) >= 1.15 else (f"{s.get('vol_ratio')}x" if s.get("vol_ratio") else "—")
            c5_s = f"{s['chg_5d_pct']:+.2f}%" if s.get("chg_5d_pct") is not None else "—"
            post_c = fmt_pct(s.get("post_chg_pct")) if s.get("post_chg_pct") is not None else "—"
            lines.append(
                f"| {rank_i} | **{r['name']}** | `{r['sym']}` | {r['group']} | **{s.get('reg_close')}** | {fmt_pct(s.get('reg_chg_pct'))} | "
                f"{rel_s} | {vr_s} | {c5_s} | {post_c} | {s.get('rsi14')} | {r['signal']} |"
            )

    lines.append("")

    # 三、核心关注标的（QQQ / SOXX / SOXL / SOXS / GDXU / GDXD）
    lines.append("## 三、 核心交易标的行情矩阵（QQQ · 半导体3X · 金矿3X）")
    if edition == "premarket":
        lines.append("| 类别 | 代码 | 名称 | 昨收 | 盘前最新 | 盘前涨跌 | 盘前区间(低~高) | 盘前量 | MA5 / MA20 | RSI(14) | 近10日低~高 |")
        lines.append("| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for sym, name, tag, s in core_snaps:
            if not s.get("ok"):
                continue
            ref_close = s.get("reg_close")
            pre_p = s.get("pre_price") or "未出价"
            pre_c = fmt_pct(s.get("pre_chg_pct")) if s.get("pre_chg_pct") is not None else "—"
            pre_rng = f"{s.get('pre_low')}~{s.get('pre_high')}" if s.get("pre_low") else "—"
            pre_v = f"{s.get('pre_vol', 0):,}" if s.get("pre_vol") else "—"
            lines.append(
                f"| {tag} | **`{sym}`** | {name} | {ref_close} | **{pre_p}** | {pre_c} | {pre_rng} | {pre_v} | {s.get('ma5')}/{s.get('ma20')} | {s.get('rsi14')} | {s.get('recent10_low')}~{s.get('recent10_high')} |"
            )
    else:
        lines.append("| 类别 | 代码 | 当日收盘 | 盘中涨跌 | 日内区间(低~高) | 振幅 | 量比 | 盘后最新(18:00前) | 盘后涨跌 | MA5 / MA20 | RSI(14) |")
        lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for sym, name, tag, s in core_snaps:
            if not s.get("ok"):
                continue
            post_p = f"**{s.get('post_price')}**" if s.get("post_price") else "—"
            post_c = fmt_pct(s.get("post_chg_pct")) if s.get("post_chg_pct") is not None else "—"
            vr = f"{s.get('vol_ratio')}x" if s.get("vol_ratio") else "—"
            lines.append(
                f"| {tag} | **`{sym}`** | **{s.get('reg_close')}** | {fmt_pct(s.get('reg_chg_pct'))} | {s.get('reg_low')}~{s.get('reg_high')} | {s.get('amplitude_pct')}% | {vr} | {post_p} | {post_c} | {s.get('ma5')}/{s.get('ma20')} | {s.get('rsi14')} |"
            )

    lines.append("")

    # 四、SOXX 核心权重成分股追踪表
    lines.append("## 四、 SOXX 半导体核心权重股共振追踪")
    weighted_move = 0.0
    total_w = 0.0
    if edition == "premarket":
        lines.append("| 代码 | 名称 | SOXX权重 | 昨收 | 盘前价 | 盘前涨跌 | 盘前量 | MA5 / MA20 | RSI(14) |")
        lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for sym, name, w, s in soxx_snaps:
            if not s.get("ok"):
                continue
            pre_p = s.get("pre_price") or "—"
            chg = s.get("pre_chg_pct")
            if w > 0 and chg is not None:
                weighted_move += w * chg
                total_w += w
            w_str = f"{w:.1f}%" if w > 0 else "联动参考"
            pv_str = f"{s.get('pre_vol', 0):,}" if s.get("pre_vol") else "—"
            lines.append(
                f"| **`{sym}`** | {name} | {w_str} | {s.get('reg_close')} | **{pre_p}** | {fmt_pct(chg)} | {pv_str} | {s.get('ma5')}/{s.get('ma20')} | {s.get('rsi14')} |"
            )
        if total_w > 0:
            est = weighted_move / total_w
            lines.append(f"\n> 📌 **前十大权重盘前加权风向估算**：`{est:+.2f}%`（理论映射 `SOXL` 约 `{est*3:+.2f}%` / `SOXS` 约 `{-est*3:+.2f}%`）")
    else:
        lines.append("| 代码 | 名称 | SOXX权重 | 收盘价 | 盘中涨跌 | 量比 | 盘后最新 | 盘后涨跌 | RSI(14) |")
        lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for sym, name, w, s in soxx_snaps:
            if not s.get("ok"):
                continue
            chg = s.get("reg_chg_pct")
            post_chg = s.get("post_chg_pct")
            if w > 0 and post_chg is not None:
                weighted_move += w * post_chg
                total_w += w
            w_str = f"{w:.1f}%" if w > 0 else "联动参考"
            vr = f"{s.get('vol_ratio')}x" if s.get("vol_ratio") else "—"
            post_p = f"**{s.get('post_price')}**" if s.get("post_price") else "—"
            lines.append(
                f"| **`{sym}`** | {name} | {w_str} | **{s.get('reg_close')}** | {fmt_pct(chg)} | {vr} | {post_p} | {fmt_pct(post_chg)} | {s.get('rsi14')} |"
            )
        if total_w > 0:
            est = weighted_move / total_w
            lines.append(f"\n> 📌 **前十大权重盘后加权异动估算**：`{est:+.2f}%`（理论映射次日/夜盘 `SOXL` 约 `{est*3:+.2f}%` / `SOXS` 约 `{-est*3:+.2f}%`）")

    lines.append("")

    # 五、金矿核心成分股对照
    lines.append("## 五、 金矿龙头成分股对照（GDXU / GDXD 底层驱动）")
    if edition == "premarket":
        lines.append("| 代码 | 名称 | 昨收 | 盘前价 | 盘前涨跌 | MA5 / MA20 | RSI(14) |")
        lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: |")
        for sym, name, s in miner_snaps:
            if not s.get("ok"):
                continue
            lines.append(
                f"| **`{sym}`** | {name} | {s.get('reg_close')} | **{s.get('pre_price') or '—'}** | {fmt_pct(s.get('pre_chg_pct'))} | {s.get('ma5')}/{s.get('ma20')} | {s.get('rsi14')} |"
            )
    else:
        lines.append("| 代码 | 名称 | 收盘价 | 盘中涨跌 | 量比 | 盘后价 | 盘后涨跌 | RSI(14) |")
        lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |")
        for sym, name, s in miner_snaps:
            if not s.get("ok"):
                continue
            vr = f"{s.get('vol_ratio')}x" if s.get("vol_ratio") else "—"
            lines.append(
                f"| **`{sym}`** | {name} | **{s.get('reg_close')}** | {fmt_pct(s.get('reg_chg_pct'))} | {vr} | {s.get('post_price') or '—'} | {fmt_pct(s.get('post_chg_pct'))} | {s.get('rsi14')} |"
            )

    if edition == "postmarket":
        snap_lookup: Dict[str, Dict[str, Any]] = {}
        for sym, _, s in macro_snaps:
            if s.get("ok"):
                snap_lookup[sym] = s
        for sym, _, _, s in core_snaps:
            if s.get("ok"):
                snap_lookup[sym] = s
        for sym, _, _, s in soxx_snaps:
            if s.get("ok"):
                snap_lookup[sym] = s
        for sym, _, s in miner_snaps:
            if s.get("ok"):
                snap_lookup[sym] = s
        for sym, _, _, _, s in extra_war_room_snaps:
            if s.get("ok"):
                snap_lookup[sym] = s

        lines.append("")
        lines.append(build_leveraged_atr_markdown(snap_lookup))
        lines.append("")
        lines.append(build_intraday_buypoints_markdown(snap_lookup, panic_info))

    data_tables_md = "\n".join(lines)

    # 汇总去重新闻供 LLM 提炼（增加板块轮动与领涨异动板块新闻！）
    seen_titles = set()
    news_digest_lines: List[str] = []
    news_buckets: List[Tuple[str, List[Dict[str, str]]]] = [
        ("美股板块轮动与资金流向资讯", sector_rotation_rss),
        *[(f"今日异动领涨板块【{label}】专项资讯", items) for label, items in sector_specific_rss],
        ("宏观与纳指资讯", macro_rss),
        ("半导体与SOXX资讯", semi_rss),
        ("黄金与金矿资讯", gold_rss),
    ]
    for bucket_name, items in news_buckets:
        if not items:
            continue
        news_digest_lines.append(f"### {bucket_name}")
        for it in items:
            t = it["title"]
            if t not in seen_titles:
                seen_titles.add(t)
                news_digest_lines.append(f"- [{it.get('pub_time', '')}] {t}")

    news_digest_lines.append("### 核心个股直连快讯 (Yahoo Finance)")
    for group in (core_snaps, soxx_snaps, miner_snaps):
        for tup in group:
            snap = tup[-1]
            for n in (snap.get("news") or [])[:2]:
                t = n["title"]
                if t not in seen_titles:
                    seen_titles.add(t)
                    news_digest_lines.append(f"- [{n['symbol']} | {n['pub_time']}] {t} — {n['summary']}")

    llm_context = f"{data_tables_md}\n\n## 实时采集新闻池\n" + "\n".join(news_digest_lines[:60])
    return data_tables_md, llm_context


def call_llm_analysis(edition: str, date_str: str, llm_context: str) -> str:
    cfg = get_config()
    primary_model = cfg.litellm_model or "gemini/gemini-4-hydrogen"
    fallbacks = list(cfg.litellm_fallback_models or ["gemini/gemini-3.8-flash", "gemini/gemini-3.6-flash", "gemini/gemini-3.5-flash-lite"])
    models_to_try = [primary_model] + [m for m in fallbacks if m != primary_model]
    api_key = os.getenv("GEMINI_API_KEY") or cfg.gemini_api_key

    if edition == "premarket":
        role_desc = (
            f"你是一位专注美股全市场板块轮动与高倍杠杆ETF的华尔街资深策略师。当前是美东时间 {date_str} 盘前时段（08:00 ET，开盘前 1.5 小时），"
            "请基于以下刚刚采集的【盘前实时行情、全市场19大行业与主题板块异动矩阵、SOXX权重股盘前矩阵及隔夜/盘前新闻】，撰写《美股盘前日报》的深度研判部分。"
        )
        sections_req = """请严格按以下 Markdown 章节输出（中文，直接给干货数据与点位，严禁空话套话）：

### 🎯 一、 盘前核心结论与多空风向速览
- 用 3~4 条要点定调今日开盘环境（纳指/标普期货、美债/美元/VIX、风险偏好是进攻还是防御）。
- 给出今日开盘初段倾向评分（0~100）：`QQQ`、`SOXX（决定 SOXL vs SOXS）`、`金矿（决定 GDXU vs GDXD）`。

### 🧭 二、 全市场板块异动与新资金风口雷达（重点发现新机会！）
- 基于【11大GICS行业 + 8大热门赛道盘前矩阵】与【板块专项资讯】，明确回答：**当前盘前有没有新的板块开始获得增量资金关注或异动领涨？**
- 点评资金流向结构：资金是在抱团大科技（`XLK`/`XLC`），还是在切向新进攻风口（如AI软件 `IGV`、生物医药 `XBI`、核电电力 `URA`/`XLU`、军工航天 `ITA`、加密 `IBIT`、中小盘 `IWM`、中概 `KWEB`），抑或躲进传统周期/防御避风港（能源 `XLE`、金融 `XLF`、医疗 `XLV`、必选消费 `XLP`、长债 `TLT`）？结合相关板块新闻说明背后的催化原因。

### 🔬 三、 半导体板块（SOXX / SOXL / SOXS）及核心权重盘前拆解
- **权重股共振诊断**：点名盘前领涨/领跌的 SOXX 核心权重股（AMD、AVGO、MU、NVDA、INTC、TXN、QCOM 等及 TSM/AMAT 联动）。
- **SOXX / SOXL / SOXS 开盘交易预案**：给出今日开盘观察位、做多（`SOXL`）或做空（`SOXS`）触发条件与止损纪律。

### 🥇 四、 三倍金矿（GDXU / GDXD）盘前策略拆解
- 分析黄金期货（`GC=F`）、美元/美债利率与金矿龙头（`NEM`/`AEM`/`WPM`）盘前联动，给出 `GDXU` / `GDXD` 开盘关键位。

### 📈 五、 QQQ 纳指开盘关键位与盘前重点新闻精要
- 给出 `QQQ` 今日核心支撑/阻力位，并提炼 6~8 条最关键的隔夜/盘前新闻（含全市场新异动板块新闻、半导体及黄金消息，中译精要并标注影响标的）。"""
    else:
        role_desc = (
            f"你是一位专注美股全市场板块轮动与高倍杠杆ETF的华尔街资深策略师。当前是美东时间 {date_str} 收盘后 2 小时（18:00 ET），"
            "请基于以下刚刚采集的【当日盘中完整K线 + 16:00~18:00 盘后2小时实时异动 + 全市场19大板块资金异动雷达 + SOXX权重股表现 + 当日盘中/盘后新闻】，撰写《美股收盘日报》的深度复盘部分。"
        )
        sections_req = """请严格按以下 Markdown 章节输出（中文，直接给干货数据与点位，严禁空话套话）：

### 🎯 一、 当日盘中定调与盘后 2 小时异动警报
- 总结今日美股常规时段主线逻辑，并**重点高亮 16:00~18:00 盘后 2 小时内是否有显著跳空异动**（特别是 `QQQ`、`SOXX`/`SOXL`/`SOXS`、`GDXU`/`GDXD` 或异常跳空的行业板块）。

### 🧭 二、 全市场板块异动与增量资金风口追踪（重点挖掘新资金方向！）
- 基于【19大板块矩阵的当日涨跌、相对SPY超额、20日量比、近5日累计涨幅及资金异动信号】：
  1. **新资金关注信号**：重点点名今日出现 **`🔥 放量抢筹`（跑赢SPY且量比≥1.15x）**、**`📈 连续吸筹走强`（5日趋势领跑）** 或 **`🛡️ 逆势避险流入`** 的板块（不管是能源 `XLE`、金融 `XLF`、电力核电 `XLU`/`URA`、软件 `IGV`、生物医药 `XBI`/`XLV`、军工 `ITA`、中小盘 `IWM` 还是中概 `KWEB`），结合新闻深挖**为什么资金开始流入这些板块，是一日游还是新主线萌芽**？
  2. **资金撤离警示**：点名放量流出或持续跑输大盘的弱势板块，看清全场资金大搬家的真实路径。

### 🔬 三、 半导体（SOXX / SOXL / SOXS）盘中复盘与盘后追踪
- **SOXX 权重贡献拆解**：复盘今日盘中哪些权重股主导涨跌、量比特征，以及盘后2小时哪些成分股出现异动。
- **SOXL / SOXS 趋势与次日预案**：结合收盘均线、RSI(14) 与盘后最新价，给出隔夜风险评估及明日关键支撑/压力位。

### 🥇 四、 三倍金矿（GDXU / GDXD）盘中与盘后复盘
- 复盘黄金期货（`GC=F`）、美元/美债与金矿股（`GDX`/`NEM`/`AEM`/`WPM`）表现，给出 `GDXU` / `GDXD` 次日关键位。

### 📈 五、 QQQ 趋势分水岭与当日重点新闻梳理（含板块异动新闻）
- 给出 `QQQ` 下一交易日多空分水岭点位，并提炼 6~8 条当日盘中及盘后核心催化新闻（涵盖今日新崛起板块的驱动新闻、半导体、宏观与黄金消息，中译精要并点明映射ETF/个股）。

### ⏱️ 六、 昨夜未盯盘时段盘中买点复盘与期权恐慌/磨损诊断（重点复盘！）
- 基于数据表中的【作战室期权与波动率恐慌温度计（VIX/VIX3M期限比、VXN、Equity Put/Call、DIX）】、【3倍杠杆工具波动磨损灯 & 底层1.5×ATR防守位】以及【第六节：昨夜美股盘中买点复盘（5m VWAP + 相对强弱黑匣子）】：
  1. **未盯盘买点成败复盘**：逐一点评昨晚下半场捕捉到的 `✅ 真买点` 为什么能稳守 VWAP 走出来，而 `⚠️ 尾盘回吐` 或 `❌ 诱多证伪` 为什么失败（是受制于大盘/板块逆风、还是高波动震荡绞肉环境？）；如果昨夜无合格买点，明确告诉读者“不熬夜未错过标准机会”。
  2. **期权情绪与杠杆仓位纪律**：结合当前 VIX/VIX3M 是否倒挂、Put/Call 拥挤度及 `SOXL`/`GDXU` 当前属于“单边顺风期”还是“震荡绞肉期”，给出下一交易日高倍杠杆工具的持仓时间窗口建议与底层 `1.5×ATR` 硬止损纪律。"""

    prompt = f"{role_desc}\n\n{sections_req}\n\n---\n以下为实时抓取的市场数据与新闻池：\n\n{llm_context}"

    litellm.drop_params = True
    last_err: Optional[Exception] = None
    for model_name in models_to_try:
        try:
            logger.info("Calling LLM model: %s ...", model_name)
            resp = litellm.completion(
                model=model_name,
                messages=[{"role": "user", "content": prompt}],
                api_key=api_key,
            )
            content = (resp.choices[0].message.content or "").strip()
            if content:
                return content + f"\n\n---\n*🤖 分析生成模型：`{model_name}` | 免责声明：本报告仅供量化与投研辅助参考，3倍杠杆 ETF/ETN（SOXL/SOXS/GDXU/GDXD）存在高波动与日内复利损耗风险，不构成投资建议。*"
        except Exception as exc:
            logger.warning("Model %s failed: %s", model_name, exc)
            last_err = exc
    raise RuntimeError(f"All configured LLM models failed. Last error: {last_err}")


def is_email_already_delivered(subject: str, min_sent_utc: dt.datetime) -> bool:
    """检查 Gmail 收件箱是否已在当期有效时段内收到相同主题日报，彻底杜绝多触发源重复发信（异常时自动放行确保必达）"""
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
    parser = argparse.ArgumentParser(description="US Stock Premarket & Postmarket Daily Report")
    parser.add_argument("--edition", choices=["premarket", "postmarket"], required=True, help="premarket=盘前日报, postmarket=收盘日报")
    parser.add_argument("--force-run", action="store_true", help="跳过交易日与美东小时门控强制运行")
    parser.add_argument("--allow-duplicate", action="store_true", help="允许在同一交易时段重复发送相同主题邮件")
    parser.add_argument("--check-ny-hour", type=int, default=None, help="仅当美东当前小时匹配时执行（用于兼容夏令时/冬令时双cron）")
    args = parser.parse_args()

    now_ny = dt.datetime.now(NY_TZ)
    now_bj = dt.datetime.now(BJ_TZ)
    # 若收盘日报因云端定时队列延迟跨过美东午夜（00:00~06:59 ET），自动归属刚收盘的前一美股交易日
    if args.edition == "postmarket" and now_ny.hour < 7:
        session_date = (now_ny - dt.timedelta(hours=8)).date()
    else:
        session_date = now_ny.date()
    ny_date_str = session_date.strftime("%Y-%m-%d")

    if not args.force_run:
        if args.check_ny_hour is not None and now_ny.hour != args.check_ny_hour:
            logger.info(
                "Skipping run: current NY hour is %02d (expected %02d for DST-safe cron).",
                now_ny.hour,
                args.check_ny_hour,
            )
            return 0
        if args.edition == "premarket" and not (4 <= now_ny.hour < 12):
            logger.warning(
                "Skipping stale delayed premarket run: current NY time %s is outside 04:00-11:59 ET window.",
                now_ny.strftime("%Y-%m-%d %H:%M %Z"),
            )
            return 0
        if args.edition == "postmarket" and (7 <= now_ny.hour < 16):
            logger.warning(
                "Skipping stale delayed postmarket run: current NY time %s is outside 16:00-06:59 ET window.",
                now_ny.strftime("%Y-%m-%d %H:%M %Z"),
            )
            return 0
        if not is_us_trading_day(session_date):
            logger.info("Skipping run: %s is not a NYSE trading session.", ny_date_str)
            return 0

    edition_cn = "盘前日报" if args.edition == "premarket" else "收盘日报"
    edition_icon = "🌅" if args.edition == "premarket" else "🌙"
    sub_desc = "北京冬令时 21:00 / 夏令时 20:00（美东 08:00）· 盘前行情 + 全市场板块异动与情报" if args.edition == "premarket" else "收盘后 2 小时（美东 18:00）· 盘中复盘 + 盘后异动 + 全市场板块资金雷达"
    subject = f"{edition_icon} {edition_cn} | 美股板块异动雷达 · QQQ · 半导体(SOXL/SOXS) · 金矿(GDXU/GDXD) - {ny_date_str}"
    anchor_hour_ny = 4 if args.edition == "premarket" else 16
    min_sent_utc = dt.datetime.combine(session_date, dt.time(anchor_hour_ny, 0), tzinfo=NY_TZ).astimezone(dt.timezone.utc)

    if not args.allow_duplicate and is_email_already_delivered(subject, min_sent_utc):
        return 0

    logger.info("Starting %s (%s)...", edition_cn, ny_date_str)
    data_tables_md, llm_context = build_data_markdown(args.edition, now_ny)
    ai_analysis_md = call_llm_analysis(args.edition, ny_date_str, llm_context)

    extra_scope = " ｜ 昨夜未盯盘 5m 买点复盘 ｜ 期权恐慌温度计 & 3X 磨损防守位" if args.edition == "postmarket" else ""
    header_md = (
        f"# {edition_icon} 美股{edition_cn}（{ny_date_str}）\n\n"
        f"> **报告版本**：**{edition_cn}**（{sub_desc}）  \n"
        f"> **生成时间**：美东 `{now_ny.strftime('%Y-%m-%d %H:%M %Z')}` ｜ 北京 `{now_bj.strftime('%Y-%m-%d %H:%M')}`  \n"
        f"> **覆盖范围**：全市场 19 大行业/热门赛道资金异动雷达 ｜ `QQQ` ｜ 半导体 `SOXX`/`SOXL`/`SOXS` 及十大权重 ｜ 金矿 `GDXU`/`GDXD`{extra_scope}\n\n"
        f"---\n\n"
    )

    full_report_md = f"{header_md}{ai_analysis_md}\n\n---\n\n{data_tables_md}\n"

    reports_dir = Path("reports")
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_file = reports_dir / f"us_{args.edition}_{session_date.strftime('%Y%m%d')}.md"
    report_file.write_text(full_report_md, encoding="utf-8")
    logger.info("Saved report to %s", report_file)

    cfg = get_config()
    sender = EmailSender(cfg)
    if sender._is_email_configured():
        if not args.allow_duplicate and is_email_already_delivered(subject, min_sent_utc):
            return 0
        ok = sender.send_to_email(content=full_report_md, subject=subject)
        if not ok:
            logger.error("Failed to send %s email!", edition_cn)
            return 1
        logger.info("Successfully sent email with subject: %s", subject)
    else:
        logger.warning("Email not configured; report saved locally only.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
