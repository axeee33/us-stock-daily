#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
美股专属双版本日报生成器（盘前日报 & 收盘日报）
- 盘前日报 (premarket): 美股开盘前 1 小时 (08:30 ET) 运行，聚焦隔夜/盘前行情、期货跨资产、SOXX 权重股盘前共振与盘前新闻。
- 收盘日报 (postmarket): 美股收盘后 2 小时 (18:00 ET) 运行，聚焦当日盘中全场表现 + 16:00-18:00 盘后异动、权重股贡献度与盘中/盘后新闻。
"""
from __future__ import annotations

import argparse
import datetime as dt
import email.utils
import logging
import os
import sys
import xml.etree.ElementTree as ET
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

# 3. SOXX 前十大核心权重股（合计占比约 61%）+ 关键晶圆/设备风向标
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

# 4. 金矿底层核心龙头（驱动 GDX / GDXU / GDXD）
GOLD_MINER_WEIGHTS: List[Tuple[str, str]] = [
    ("NEM", "纽蒙特矿业(GDX第一权重)"),
    ("AEM", "伊格尔矿业(GDX第二权重)"),
    ("WPM", "惠顿贵金属(GDX第三权重)"),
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


def fetch_symbol_snapshot(symbol: str, edition: str) -> Dict[str, Any]:
    """拉取日线技术指标 + 5分钟级盘前/盘中/盘后分时精确切分"""
    out: Dict[str, Any] = {"symbol": symbol, "ok": False}
    try:
        ticker = yf.Ticker(symbol)
        hist_d = ticker.history(period="2mo", interval="1d", auto_adjust=False)
        if hist_d is None or hist_d.empty:
            return out

        hist_d = hist_d.dropna(subset=["Close"])
        if hist_d.empty:
            return out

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
        reg_chg_pct = round(((reg_close - prev_close) / prev_close) * 100.0, 2) if prev_close else 0.0
        amplitude_pct = round(((reg_high - reg_low) / prev_close) * 100.0, 2) if prev_close else 0.0
        vol_ratio = round(reg_vol / avg_vol20, 2) if avg_vol20 > 0 else None

        # 近10日高低点作为短线关键支撑/阻力参考
        recent10_high = round(float(hist_d["High"].tail(10).max()), 2)
        recent10_low = round(float(hist_d["Low"].tail(10).min()), 2)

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
                "amplitude_pct": amplitude_pct,
                "reg_vol": reg_vol,
                "vol_ratio": vol_ratio,
                "ma5": ma5,
                "ma10": ma10,
                "ma20": ma20,
                "rsi14": rsi14,
                "recent10_high": recent10_high,
                "recent10_low": recent10_low,
            }
        )

        # 拉取包含盘前盘后的 5 分钟 K 线 (prepost=True)
        hist_5m = ticker.history(period="5d", interval="5m", prepost=True, auto_adjust=False)
        if hist_5m is not None and not hist_5m.empty:
            idx_ny = hist_5m.index.tz_convert(NY_TZ)
            hist_5m = hist_5m.copy()
            hist_5m.index = idx_ny
            latest_session_date = hist_5m.index[-1].date()
            day_bars = hist_5m[hist_5m.index.date == latest_session_date]

            # 盘前时段: 04:00 <= time < 09:30 ET
            pre_bars = day_bars[(day_bars.index.time >= dt.time(4, 0)) & (day_bars.index.time < dt.time(9, 30))]
            # 常规盘中: 09:30 <= time < 16:00 ET
            intra_bars = day_bars[(day_bars.index.time >= dt.time(9, 30)) & (day_bars.index.time < dt.time(16, 0))]
            # 盘后时段: 16:00 <= time <= 20:00 ET
            post_bars = day_bars[day_bars.index.time >= dt.time(16, 0)]

            # 基准昨收：若盘前运行且日线尚未生成今日bar，则 reg_close 即昨收；若已生成今日bar则用 prev_close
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
                base_reg_close = float(intra_bars["Close"].iloc[-1]) if not intra_bars.empty else reg_close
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

        # 采集个股 Yahoo Finance 最新新闻
        raw_news = ticker.news or []
        parsed_news: List[Dict[str, str]] = []
        for item in raw_news[:5]:
            content = item.get("content") if isinstance(item, dict) else None
            if isinstance(content, dict):
                title = (content.get("title") or "").strip()
                pub = (content.get("pubDate") or content.get("displayTime") or "").strip()
                summary = (content.get("summary") or "").strip()
                provider = ""
                if isinstance(content.get("provider"), dict):
                    provider = content["provider"].get("displayName", "")
                if title:
                    parsed_news.append(
                        {
                            "symbol": symbol,
                            "title": title,
                            "pub_time": pub[:16].replace("T", " "),
                            "provider": provider,
                            "summary": summary[:180],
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


def build_data_markdown(edition: str, now_ny: dt.datetime) -> Tuple[str, str]:
    """采集全量行情与新闻，返回 (结构化数据面板 Markdown, 供 LLM 研判的完整上下文)"""
    logger.info("Fetching macro & cross-asset indicators...")
    macro_snaps = [(sym, name, fetch_symbol_snapshot(sym, edition)) for sym, name in MACRO_TICKERS]

    logger.info("Fetching core ETFs/ETNs (QQQ, SOXX, SOXL, SOXS, GDXU, GDXD)...")
    core_snaps = [(sym, name, tag, fetch_symbol_snapshot(sym, edition)) for sym, name, tag in CORE_TICKERS]

    logger.info("Fetching SOXX top weighted semiconductor stocks...")
    soxx_snaps = [(sym, name, weight, fetch_symbol_snapshot(sym, edition)) for sym, name, weight in SOXX_WEIGHT_TICKERS]

    logger.info("Fetching Gold Miners top holdings (NEM, AEM, WPM)...")
    miner_snaps = [(sym, name, fetch_symbol_snapshot(sym, edition)) for sym, name in GOLD_MINER_WEIGHTS]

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

    lines.append("")

    # 二、核心关注标的（QQQ / SOXX / SOXL / SOXS / GDXU / GDXD）
    lines.append("## 二、 核心交易标的行情矩阵")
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

    # 三、SOXX 核心权重成分股追踪表
    lines.append("## 三、 SOXX 半导体核心权重股共振追踪")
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

    # 四、金矿核心成分股对照（驱动 GDXU / GDXD）
    lines.append("## 四、 金矿龙头成分股对照（GDXU / GDXD 底层驱动）")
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

    data_tables_md = "\n".join(lines)

    # 汇总去重新闻供 LLM 提炼
    seen_titles = set()
    news_digest_lines: List[str] = []
    for bucket_name, items in [("宏观与纳指资讯", macro_rss), ("半导体与SOXX资讯", semi_rss), ("黄金与金矿资讯", gold_rss)]:
        news_digest_lines.append(f"### {bucket_name}")
        for it in items:
            t = it["title"]
            if t not in seen_titles:
                seen_titles.add(t)
                news_digest_lines.append(f"- [{it.get('pub_time', '')}] {t}")

    news_digest_lines.append("### 个股直连最新快讯 (Yahoo Finance)")
    for group in (core_snaps, soxx_snaps, miner_snaps):
        for tup in group:
            snap = tup[-1]
            for n in (snap.get("news") or [])[:2]:
                t = n["title"]
                if t not in seen_titles:
                    seen_titles.add(t)
                    news_digest_lines.append(f"- [{n['symbol']} | {n['pub_time']}] {t} — {n['summary']}")

    llm_context = f"{data_tables_md}\n\n## 实时采集新闻池\n" + "\n".join(news_digest_lines[:45])
    return data_tables_md, llm_context


def call_llm_analysis(edition: str, date_str: str, llm_context: str) -> str:
    cfg = get_config()
    primary_model = cfg.litellm_model or "gemini/gemini-4-hydrogen"
    fallbacks = list(cfg.litellm_fallback_models or ["gemini/gemini-3.8-flash", "gemini/gemini-3.6-flash", "gemini/gemini-3.5-flash-lite"])
    models_to_try = [primary_model] + [m for m in fallbacks if m != primary_model]

    deployment_params: Dict[str, Dict[str, Any]] = {}
    for entry in (cfg.llm_model_list or []):
        m_name = entry.get("model_name")
        if m_name and isinstance(entry.get("litellm_params"), dict):
            deployment_params[m_name] = dict(entry["litellm_params"])

    api_key = os.getenv("GEMINI_API_KEY") or cfg.gemini_api_key

    if edition == "premarket":
        role_desc = (
            f"你是一位专注美股科技与大宗杠杆ETF的华尔街资深交易策略师。当前是美东时间 {date_str} 开盘前 1 小时（08:30 ET），"
            "请基于以下刚刚采集的【盘前实时行情、期货跨资产指标、SOXX权重股盘前矩阵及隔夜/盘前新闻】，撰写《盘前日报》的深度研判部分。"
        )
        sections_req = """请严格按以下 Markdown 章节输出（中文，直接给干货数据与点位，严禁空话套话）：

### 🎯 一、 盘前核心结论与多空风向速览
- 用 3~4 条要点一句话定调今日开盘环境（纳指期货、美债/美元/VIX、半导体盘前强弱、黄金期货与金矿盘前方向）。
- 给出今日开盘初段倾向评分（0~100）：`QQQ`、`SOXX（决定 SOXL vs SOXS）`、`金矿（决定 GDXU vs GDXD）`。

### 🔬 二、 半导体板块（SOXX / SOXL / SOXS）及核心权重盘前拆解
- **权重股共振诊断**：点名盘前领涨/领跌的 SOXX 核心权重股（如 AMD、AVGO、MU、NVDA、INTC、TXN、QCOM 等及 TSM/AMAT 联动），判断是全面共振还是个别财报/消息分化。
- **SOXX / SOXL / SOXS 开盘交易预案**：结合昨收、盘前价、MA5/MA20 及近10日高低点，给出今日开盘观察位、顺势做多（`SOXL`）或对冲做空（`SOXS`）的触发条件与日内止损纪律（提醒3倍ETF日内波动损耗）。

### 🥇 三、 三倍金矿（GDXU / GDXD）盘前策略拆解
- 分析 COMEX 黄金期货（`GC=F`）、美元指数（`DXY`）、10Y美债收益率与金矿龙头（`NEM`/`AEM`/`WPM`）盘前联动。
- 给出 `GDXU`（3倍做多金矿）与 `GDXD`（3倍做空金矿）的开盘关键位与操作应对。

### 📈 四、 QQQ 纳指大盘开盘关键位
- 结合 `NQ=F` 与权重科技股盘前表现，给出 `QQQ` 今日核心支撑位、阻力位与开盘前30分钟观察要点。

### 📰 五、 隔夜与盘前核心新闻催化提炼（中译精要）
- 从新闻池中提炼最关键的 5~8 条盘前市场/半导体/黄金消息（翻译成简洁中文并注明对哪个标的偏利好/利空）。"""
    else:
        role_desc = (
            f"你是一位专注美股科技与大宗杠杆ETF的华尔街资深交易策略师。当前是美东时间 {date_str} 收盘后 2 小时（18:00 ET），"
            "请基于以下刚刚采集的【当日盘中完整K线指标 + 16:00~18:00 盘后2小时实时异动 + SOXX权重股表现 + 当日盘中/盘后新闻】，撰写《收盘日报》的深度复盘部分。"
        )
        sections_req = """请严格按以下 Markdown 章节输出（中文，直接给干货数据与点位，严禁空话套话）：

### 🎯 一、 当日盘中定调与盘后 2 小时异动警报
- 总结今日美股常规时段主线逻辑，并**重点高亮 16:00~18:00 盘后 2 小时内是否有显著跳空异动**（特别是 `QQQ`、`SOXX`/`SOXL`/`SOXS`、`GDXU`/`GDXD` 或权重股盘后财报/消息冲击）。

### 🔬 二、 半导体（SOXX / SOXL / SOXS）盘中复盘与盘后追踪
- **SOXX 权重贡献拆解**：复盘今日盘中哪些权重股（AMD、AVGO、MU、NVDA、INTC、TXN、QCOM 等）主导涨跌、量比是否放大，以及盘后2小时哪些成分股出现异动。
- **SOXL / SOXS 趋势与次日预案**：结合收盘均线位置（MA5/MA20）、RSI(14) 与盘后最新价，给出隔夜风险评估及明日关键支撑/压力位。

### 🥇 三、 三倍金矿（GDXU / GDXD）盘中与盘后复盘
- 复盘黄金期货（`GC=F`）、美元/美债利率与金矿股（`GDX`/`NEM`/`AEM`/`WPM`）今日表现是否背离或共振，评估 `GDXU` / `GDXD` 当前技术位置与次日关注点。

### 📈 四、 QQQ 纳指趋势结构与次日观察点
- 评估 `QQQ` 日内振幅、量比与盘后表现，给出下一交易日多空分水岭点位。

### 📰 五、 当日盘中与盘后重点新闻梳理（中译精要）
- 从新闻池中提炼最核心的 5~8 条当日盘中及盘后催化事件（翻译成简洁中文并点明受影响标的）。"""

    prompt = f"{role_desc}\n\n{sections_req}\n\n---\n以下为实时抓取的市场数据与新闻池：\n\n{llm_context}"

    litellm.drop_params = True
    last_err: Optional[Exception] = None
    for model_name in models_to_try:
        try:
            kwargs: Dict[str, Any] = {
                "model": model_name,
                "messages": [{"role": "user", "content": prompt}],
                "api_key": api_key,
            }
            if model_name in deployment_params and "reasoning_effort" in deployment_params[model_name]:
                kwargs["reasoning_effort"] = deployment_params[model_name]["reasoning_effort"]
            logger.info("Calling LLM model: %s ...", model_name)
            resp = litellm.completion(**kwargs)
            content = (resp.choices[0].message.content or "").strip()
            if content:
                return content + f"\n\n---\n*🤖 分析生成模型：`{model_name}` | 免责声明：本报告仅供量化与投研辅助参考，3倍杠杆 ETF/ETN（SOXL/SOXS/GDXU/GDXD）存在高波动与日内复利损耗风险，不构成投资建议。*"
        except Exception as exc:
            logger.warning("Model %s failed: %s", model_name, exc)
            last_err = exc
    raise RuntimeError(f"All configured LLM models failed. Last error: {last_err}")


def main() -> int:
    parser = argparse.ArgumentParser(description="US Stock Premarket & Postmarket Daily Report")
    parser.add_argument("--edition", choices=["premarket", "postmarket"], required=True, help="premarket=盘前日报, postmarket=收盘日报")
    parser.add_argument("--force-run", action="store_true", help="跳过交易日与美东小时门控强制运行")
    parser.add_argument("--check-ny-hour", type=int, default=None, help="仅当美东当前小时匹配时执行（用于兼容夏令时/冬令时双cron）")
    args = parser.parse_args()

    now_ny = dt.datetime.now(NY_TZ)
    now_bj = dt.datetime.now(BJ_TZ)
    ny_date_str = now_ny.strftime("%Y-%m-%d")

    if not args.force_run:
        if args.check_ny_hour is not None and now_ny.hour != args.check_ny_hour:
            logger.info(
                "Skipping run: current NY hour is %02d (expected %02d for DST-safe cron).",
                now_ny.hour,
                args.check_ny_hour,
            )
            return 0
        if not is_us_trading_day(now_ny.date()):
            logger.info("Skipping run: %s is not a NYSE trading session.", ny_date_str)
            return 0

    edition_cn = "盘前日报" if args.edition == "premarket" else "收盘日报"
    edition_icon = "🌅" if args.edition == "premarket" else "🌙"
    sub_desc = "开盘前 1 小时 · 隔夜与盘前情报汇总" if args.edition == "premarket" else "收盘后 2 小时 · 当日盘中复盘与盘后异动追踪"

    logger.info("Starting %s (%s)...", edition_cn, ny_date_str)
    data_tables_md, llm_context = build_data_markdown(args.edition, now_ny)
    ai_analysis_md = call_llm_analysis(args.edition, ny_date_str, llm_context)

    header_md = (
        f"# {edition_icon} 美股{edition_cn}（{ny_date_str}）\n\n"
        f"> **报告版本**：**{edition_cn}**（{sub_desc}）  \n"
        f"> **生成时间**：美东 `{now_ny.strftime('%Y-%m-%d %H:%M %Z')}` ｜ 北京 `{now_bj.strftime('%Y-%m-%d %H:%M')}`  \n"
        f"> **覆盖标的**：`QQQ` ｜ 半导体 `SOXX` / `SOXL`(3X多) / `SOXS`(3X空) 及前十大权重股 ｜ 金矿 `GDXU`(3X多) / `GDXD`(3X空)\n\n"
        f"---\n\n"
    )

    full_report_md = f"{header_md}{ai_analysis_md}\n\n---\n\n{data_tables_md}\n"

    reports_dir = Path("reports")
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_file = reports_dir / f"us_{args.edition}_{now_ny.strftime('%Y%m%d')}.md"
    report_file.write_text(full_report_md, encoding="utf-8")
    logger.info("Saved report to %s", report_file)

    cfg = get_config()
    sender = EmailSender(cfg)
    subject = f"{edition_icon} {edition_cn} | 美股 QQQ · 半导体(SOXX/SOXL/SOXS) · 金矿(GDXU/GDXD) - {ny_date_str}"
    if sender._is_email_configured():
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
