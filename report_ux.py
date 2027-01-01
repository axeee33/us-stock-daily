#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
日报排版美化与跨日新闻记忆共享模块 (report_ux.py)
适用于：美股盘前日报、美股收盘日报、A股收盘日报、周一早报

核心功能：
1. 跨日新闻历史追踪 (news_history.json)：
   - 自动记录近 14 天实际推送日报中的核心新闻（中英文标题指纹、涉及标的、首次出现日期）
   - 新一期采集新闻时自动与往日已报新闻做语义词根/二元词组比对，命中往日事件自动打标 `[🔁 往日已报·首见MM-DD]`
   - 生成近 7 日已报事件精简记忆清单注入 LLM 上下文，辅助大模型识别异词同义的持续发酵事件并点明“今日增量/盘面反应”
2. 视觉减负后处理 (polish_ai_markdown)：
   - 剥离普通数字、涨跌幅、量比、价格、引用时间戳上的反引号灰底方块（仅保留股票/指数代码灰底标签）
   - 长句分号（`；`）自动断行拆分为缩进子要点（自动跳过括号/书名号/引号内部的分号，绝不破坏语法）
3. 邮件 HTML 呼吸感排版增强 (install_readable_email_css)：
   - 升级行高 (1.68)、列表间距、二级子列表缩进与柔和蓝灰代码标签样式
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import markdown2

logger = logging.getLogger("report_ux")

# 英文通用行情套话停用词（防止“美股三大指数收跌”这类每日例行综述跨日误判为同一事件）
_EN_STOPWORDS: Set[str] = {
    "the", "and", "for", "with", "that", "this", "from", "into", "over", "under",
    "amid", "amidst", "after", "before", "while", "where", "when", "what", "why",
    "how", "here", "are", "was", "were", "has", "have", "had", "will", "would",
    "could", "should", "may", "might", "its", "their", "his", "her", "our", "your",
    "than", "then", "also", "just", "more", "most", "less", "very", "much", "many",
    "some", "any", "all", "new", "now", "out", "off", "per", "via", "says", "said",
    "say", "see", "sees", "seen", "amid", "near", "back", "down", "higher", "lower",
    "stock", "stocks", "share", "shares", "market", "markets", "wall", "street",
    "nasdaq", "dow", "jones", "index", "indices", "etf", "etfs", "fund", "funds",
    "today", "yesterday", "tomorrow", "monday", "tuesday", "wednesday", "thursday",
    "friday", "saturday", "sunday", "week", "weekly", "month", "monthly", "year",
    "years", "annual", "daily", "close", "closes", "closed", "closing", "open",
    "opens", "opened", "opening", "session", "trading", "trade", "trades", "trader",
    "traders", "investor", "investors", "analyst", "analysts", "price", "prices",
    "gain", "gains", "gained", "fall", "falls", "fell", "drop", "drops", "dropped",
    "rise", "rises", "rose", "jump", "jumps", "jumped", "slide", "slides", "slid",
    "surge", "surges", "surged", "sink", "sinks", "sank", "rally", "rallies",
    "dip", "dips", "edge", "edges", "move", "moves", "moving", "watch", "watching",
    "report", "reports", "reported", "news", "update", "updates", "alert", "sector",
    "sectors", "bull", "bulls", "bullish", "bear", "bears", "bearish", "buy", "sell",
    "hold", "top", "best", "worst", "big", "biggest", "key", "ahead", "wrap", "recap",
    "2025", "2026", "2027", "usd", "billion", "million", "pct", "percent",
}

# 中文通用行情套话清洗词（剥离后再提取事件特征二元词组）
_ZH_BOILERPLATE_RE = re.compile(
    r"(今日|昨日|盘前|盘中|盘后|早盘|午盘|尾盘|收盘|开盘|美股|A股|三大指数|沪深|两市|"
    r"板块|概念|行业|个股|异动|拉升|走强|走弱|走低|走高|大涨|大跌|收涨|收跌|上涨|下跌|"
    r"涨停|跌停|震荡|反弹|回落|回调|突破|失守|主力|资金|净流入|净流出|成交额|消息|快讯|"
    r"电报|报道|表示|指出|认为|分析|预计|市场|关注|影响|催化|映射|利好|利空|单一非权威源|"
    r"单一媒体源|单一小源|待权威确认|待确认|今日增量|今日反应|盘面反应|新催化|往日延续|延续)"
)

_KNOWN_SHORT_TICKERS: Set[str] = {"mu", "gm", "ge", "ai", "ev", "jd", "li", "bp", "gs", "ms"}


def install_readable_email_css() -> None:
    """动态升级邮件 HTML 渲染样式，增大行距与列表呼吸感，柔化股票代码标签底色。"""
    def _readable_markdown_to_html_document(markdown_text: str) -> str:
        html_content = markdown2.markdown(
            markdown_text,
            extras=["tables", "fenced-code-blocks", "break-on-newline", "cuddled-lists"],
        )
        css_style = """
            body {
                font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Segoe UI", Helvetica, Arial, sans-serif;
                line-height: 1.72;
                color: #1f2328;
                font-size: 14.5px;
                padding: 16px;
                max-width: 900px;
                margin: 0 auto;
                letter-spacing: 0.01em;
            }
            h1 {
                font-size: 20px;
                border-bottom: 1px solid #e5e8ec;
                padding-bottom: 0.35em;
                margin-top: 1.1em;
                margin-bottom: 0.8em;
                color: #0969da;
            }
            h2 {
                font-size: 17.5px;
                border-bottom: 1px solid #eaeef2;
                padding-bottom: 0.3em;
                margin-top: 1.2em;
                margin-bottom: 0.65em;
                color: #1f2328;
            }
            h3 {
                font-size: 15.5px;
                margin-top: 1.15em;
                margin-bottom: 0.55em;
                padding-bottom: 0.22em;
                border-bottom: 1px dashed #e5e8ec;
                color: #0f3d75;
            }
            h4 {
                font-size: 14.5px;
                margin-top: 0.75em;
                margin-bottom: 0.35em;
                color: #32383f;
            }
            p {
                margin-top: 0;
                margin-bottom: 9px;
            }
            table {
                border-collapse: collapse;
                width: 100%;
                margin: 12px 0;
                display: block;
                overflow-x: auto;
                font-size: 13px;
                line-height: 1.5;
            }
            th, td {
                border: 1px solid #dfe2e5;
                padding: 6px 10px;
                text-align: left;
            }
            th {
                background-color: #f6f8fa;
                font-weight: 600;
            }
            tr:nth-child(2n) {
                background-color: #fafbfc;
            }
            blockquote {
                color: #57606a;
                border-left: 0.25em solid #d0d7de;
                padding: 2px 1em;
                margin: 0 0 12px 0;
                background-color: #f8fafc;
                border-radius: 0 4px 4px 0;
            }
            code {
                padding: 0.12em 0.38em;
                margin: 0 1px;
                font-size: 86%;
                background-color: #f0f4f9;
                color: #0a4a8f;
                border-radius: 4px;
                font-family: SFMono-Regular, Consolas, "Liberation Mono", Menlo, monospace;
            }
            pre {
                padding: 12px;
                overflow: auto;
                line-height: 1.48;
                background-color: #f6f8fa;
                border-radius: 4px;
                margin-bottom: 10px;
            }
            hr {
                height: 1px;
                padding: 0;
                margin: 18px 0;
                background-color: #e1e4e8;
                border: 0;
            }
            ul, ol {
                padding-left: 20px;
                margin-top: 4px;
                margin-bottom: 12px;
            }
            li {
                margin: 7px 0;
                line-height: 1.72;
            }
            li > ul, li > ol {
                margin-top: 4px;
                margin-bottom: 6px;
                padding-left: 18px;
            }
            li > ul > li, li > ol > li {
                margin: 4px 0;
                color: #2c333a;
            }
        """
        return (
            "<!DOCTYPE html>\n<html>\n<head>\n<meta charset=\"utf-8\">\n"
            f"<style>{css_style}</style>\n</head>\n<body>\n{html_content}\n</body>\n</html>"
        )

    try:
        import src.formatters as _fmt
        _fmt.markdown_to_html_document = _readable_markdown_to_html_document
    except Exception as exc:
        logger.debug("Patch src.formatters skipped: %s", exc)

    try:
        import src.notification_sender.email_sender as _es
        _es.markdown_to_html_document = _readable_markdown_to_html_document
    except Exception as exc:
        logger.debug("Patch email_sender skipped: %s", exc)


def _extract_en_tokens(text: str) -> Set[str]:
    words = re.findall(r"[A-Za-z][A-Za-z0-9.-]{1,18}|\b\d{2,4}(?:B|M|bn|mn)\b", text.lower())
    out: Set[str] = set()
    for w in words:
        w_clean = w.strip(".-")
        if not w_clean or w_clean in _EN_STOPWORDS:
            continue
        if len(w_clean) >= 3 or w_clean in _KNOWN_SHORT_TICKERS:
            out.add(w_clean)
    return out


def _extract_zh_features(text: str) -> Set[str]:
    cleaned = re.sub(r"\[[^\]]*\]", " ", text)
    cleaned = _ZH_BOILERPLATE_RE.sub(" ", cleaned)
    cjk_chunks = re.findall(r"[\u4e00-\u9fff]{2,}", cleaned)
    feats: Set[str] = set()
    for chunk in cjk_chunks:
        for i in range(len(chunk) - 1):
            feats.add(chunk[i : i + 2])
    # 同时保留大写代码或关键数字（如 157、OpenAI、AVGO、NVDA、600519）
    for tok in re.findall(r"\b[A-Z]{2,6}\b|\b\d{2,6}\b", cleaned):
        if tok not in {"2025", "2026", "2027", "ET", "BJ", "EST", "EDT"}:
            feats.add(tok.upper())
    return feats


def _extract_tickers(text: str) -> Set[str]:
    ignore = {
        "ET", "BJ", "EST", "EDT", "UTC", "CST", "CEO", "CFO", "CPI", "PPI", "GDP",
        "PCE", "FED", "FOMC", "SEC", "CFTC", "COT", "ETF", "IPO", "AI", "EV", "US",
        "CN", "UK", "EU", "MA", "RSI", "ATR", "OI", "PCR", "VWAP", "DTE", "NYSE",
    }
    found: Set[str] = set()
    for m in re.findall(r"\b[A-Z]{2,5}\b|\b\d{6}\b", text):
        if m not in ignore:
            found.add(m)
    return found


def _texts_describe_same_event(text_a: str, text_b: str) -> Tuple[bool, float]:
    if not text_a or not text_b:
        return False, 0.0
    norm_a = re.sub(r"\W+", "", text_a.lower())
    norm_b = re.sub(r"\W+", "", text_b.lower())
    if len(norm_a) >= 14 and norm_a == norm_b:
        return True, 1.0

    # 1. 英文词根相似度
    en_a = _extract_en_tokens(text_a)
    en_b = _extract_en_tokens(text_b)
    best_score = 0.0
    if len(en_a) >= 3 and len(en_b) >= 3:
        inter = en_a & en_b
        if len(inter) >= 3:
            dice = (2.0 * len(inter)) / (len(en_a) + len(en_b))
            contain = len(inter) / min(len(en_a), len(en_b))
            best_score = max(best_score, dice, contain * 0.9)
            if dice >= 0.44 or (len(inter) >= 4 and contain >= 0.56):
                return True, best_score

    # 2. 中文二元词组 + 实体代码相似度
    zh_a = _extract_zh_features(text_a)
    zh_b = _extract_zh_features(text_b)
    if len(zh_a) >= 5 and len(zh_b) >= 5:
        inter_z = zh_a & zh_b
        if len(inter_z) >= 5:
            dice_z = (2.0 * len(inter_z)) / (len(zh_a) + len(zh_b))
            contain_z = len(inter_z) / min(len(zh_a), len(zh_b))
            best_score = max(best_score, dice_z, contain_z * 0.9)
            if dice_z >= 0.45 or (len(inter_z) >= 6 and contain_z >= 0.58):
                return True, best_score

    return False, best_score


class NewsHistoryTracker:
    """轻量级跨日新闻记忆库（读写 news_history.json，保留最近 14 天上榜重点新闻）。"""

    def __init__(self, path: Optional[Path] = None, retention_days: int = 14) -> None:
        self.path = path or Path("news_history.json")
        self.retention_days = retention_days
        self.items: List[Dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            self.items = []
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            raw_items = data.get("items") if isinstance(data, dict) else None
            if isinstance(raw_items, list):
                self.items = [x for x in raw_items if isinstance(x, dict) and x.get("first_date")]
        except Exception as exc:
            logger.warning("Failed to load %s (starting fresh): %s", self.path, exc)
            self.items = []

    def save(self, ref_date: Optional[dt.date] = None) -> None:
        anchor = ref_date or dt.date.today()
        cutoff_str = (anchor - dt.timedelta(days=self.retention_days)).isoformat()
        kept = [
            it for it in self.items
            if str(it.get("last_date") or it.get("first_date") or "") >= cutoff_str
        ]
        kept.sort(key=lambda x: (str(x.get("first_date", "")), str(x.get("market", "")), str(x.get("summary", ""))[:30]))
        self.items = kept[-260:]
        payload = {
            "version": 1,
            "updated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "items": self.items,
        }
        try:
            self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except Exception as exc:
            logger.warning("Failed to save %s: %s", self.path, exc)

    def find_prior_match(
        self,
        candidate_text: str,
        current_date: dt.date,
        markets: Iterable[str] = ("us",),
    ) -> Optional[Dict[str, Any]]:
        """在历史库中查找严格早于 current_date 的同一新闻事件，返回最早首次出现的记录。"""
        cur_str = current_date.isoformat()
        mkt_set = set(markets)
        best_entry: Optional[Dict[str, Any]] = None
        best_score = 0.0
        for it in self.items:
            if it.get("market") not in mkt_set:
                continue
            f_date = str(it.get("first_date") or "")
            if not f_date or f_date >= cur_str:
                continue
            candidates = [str(it.get("summary") or "")] + [str(t) for t in (it.get("raw_titles") or [])]
            for ref_txt in candidates:
                matched, score = _texts_describe_same_event(candidate_text, ref_txt)
                if matched:
                    if (
                        best_entry is None
                        or score > best_score + 0.08
                        or (abs(score - best_score) <= 0.08 and f_date < str(best_entry.get("first_date", "")))
                    ):
                        best_entry = it
                        best_score = score
        return best_entry

    def annotate_news_lines(
        self,
        lines: List[str],
        current_date: dt.date,
        markets: Iterable[str] = ("us",),
    ) -> List[str]:
        """对采集到的原始新闻行列表自动比对历史库，命中往日已报事件时插入 `[🔁 往日已报·首见MM-DD]` 标记。"""
        out: List[str] = []
        matched_count = 0
        for line in lines:
            stripped = line.strip()
            if not stripped.startswith("- "):
                out.append(line)
                continue
            m = re.match(r"^(-\s*\[[^\]]+\])\s*(.+)$", stripped)
            if m:
                prefix, body = m.group(1), m.group(2)
            else:
                prefix, body = "-", stripped[2:].strip()
            hit = self.find_prior_match(body, current_date, markets=markets)
            if hit:
                mm_dd = str(hit["first_date"])[5:]
                prev_sum = str(hit.get("summary") or "")[:36]
                hint = f"：{prev_sum}" if prev_sum else ""
                out.append(f"{prefix} [🔁 往日已报·首见{mm_dd}{hint}] {body}")
                matched_count += 1
            else:
                out.append(line)
        if matched_count:
            logger.info("NewsHistoryTracker: tagged %d recurring prior-day news items.", matched_count)
        return out

    def build_recent_memory_markdown(
        self,
        current_date: dt.date,
        markets: Iterable[str] = ("us",),
        max_days: int = 7,
        max_items: int = 24,
    ) -> str:
        """构造近 7 日已推送重点事件摘要块，供大模型识别跨语种/异词同义的往日延续事件。"""
        cur_str = current_date.isoformat()
        min_str = (current_date - dt.timedelta(days=max_days)).isoformat()
        mkt_set = set(markets)
        eligible = [
            it for it in self.items
            if it.get("market") in mkt_set and min_str <= str(it.get("first_date") or "") < cur_str
        ]
        if not eligible:
            return ""
        eligible.sort(key=lambda x: (str(x.get("last_date") or x.get("first_date")), str(x.get("first_date"))), reverse=True)
        lines = [
            "## 📌 近7日日报已出现过的重点事件记忆库（用于识别跨日延续新闻，严禁编造库外首见日期）"
        ]
        for it in eligible[:max_items]:
            mm_dd = str(it["first_date"])[5:]
            tks = ",".join((it.get("tickers") or [])[:4])
            tk_part = f" | {tks}" if tks else ""
            summary = str(it.get("summary") or "").strip()
            if summary:
                lines.append(f"- [首见 {mm_dd}{tk_part}] {summary[:85]}")
        return "\n".join(lines)

    def record_report_news(
        self,
        ai_markdown: str,
        raw_news_lines: Iterable[str],
        current_date: dt.date,
        market: str,
        edition: str = "",
    ) -> int:
        """从已生成的日报正文中提取上榜催化新闻（并关联原始英文/中文标题）持久化至 news_history.json。"""
        cur_str = current_date.isoformat()
        raw_parsed: List[Tuple[str, str]] = []
        for rl in raw_news_lines:
            s = rl.strip()
            if not s.startswith("-"):
                continue
            m = re.match(r"^-\s*\[([^\]]+)\]\s*(?:\[🔁[^\]]+\]\s*)?(.+)$", s)
            if m:
                raw_parsed.append((m.group(1).strip(), m.group(2).strip()))

        extracted: List[Dict[str, Any]] = []
        lead_news_re = re.compile(
            r"^[-*]\s*(?:\*\*)?\s*(?:(?:🆕|🔁)\s*)?(?:\*\*)?\s*\[([^\]]*(?:\d{2}-\d{2}|新催化|延续)[^\]]*)\]"
        )
        for line in ai_markdown.splitlines():
            s = line.strip()
            m_lead = lead_news_re.match(s)
            if not m_lead:
                continue

            # 提取显式首见日期（若命中历史库）
            explicit_first_mmdd = None
            m_first = re.search(r"首见\s*(\d{2}-\d{2})", s)
            if m_first:
                explicit_first_mmdd = m_first.group(1)

            # 提取时间与来源 tag
            tag_str = ""
            m_tag = re.search(r"\[([^\]]*\d{2}-\d{2}[^\]]*\|[^\]]+)\]", s)
            if m_tag:
                tag_str = m_tag.group(1).strip()

            # 清理成纯事件摘要
            clean = re.sub(r"^[-*]\s*", "", s)
            clean = re.sub(r"\*\*", "", clean)
            clean = re.sub(r"^(?:🆕|🔁)\s*", "", clean)
            clean = re.sub(r"^\[[^\]]+\]\s*", "", clean)
            clean = re.sub(r"→\s*(?:映射|【利[好空]).*$", "", clean)
            clean = re.sub(r"→\s*今日(?:增量|反应|新变化).*$", "", clean)
            clean = clean.strip(" ；;。，,")
            if len(clean) < 10:
                continue

            tickers = sorted(_extract_tickers(s))
            matched_raws: List[str] = []
            # 通过时间戳+来源或词根匹配关联原始英文/中文标题
            hm_match = re.search(r"(\d{2}-\d{2}\s+\d{1,2}:\d{2})", tag_str)
            hm_key = hm_match.group(1) if hm_match else ""
            for r_tag, r_body in raw_parsed:
                if hm_key and hm_key in r_tag:
                    matched_raws.append(r_body)
                else:
                    ok_ev, _ = _texts_describe_same_event(clean, r_body)
                    if ok_ev:
                        matched_raws.append(r_body)

            extracted.append(
                {
                    "summary": clean[:140],
                    "source_tag": tag_str,
                    "tickers": tickers[:6],
                    "raw_titles": matched_raws[:3],
                    "explicit_mmdd": explicit_first_mmdd,
                }
            )

        if not extracted:
            return 0

        added_or_updated = 0
        for ext in extracted:
            existing_hit: Optional[Dict[str, Any]] = None
            for it in self.items:
                if it.get("market") != market:
                    continue
                ref_texts = [str(it.get("summary") or "")] + [str(t) for t in (it.get("raw_titles") or [])]
                check_texts = [ext["summary"]] + ext["raw_titles"]
                found = False
                for ct in check_texts:
                    for rt in ref_texts:
                        ok_m, _ = _texts_describe_same_event(ct, rt)
                        if ok_m:
                            found = True
                            break
                    if found:
                        break
                if found:
                    existing_hit = it
                    break

            if existing_hit is not None:
                if cur_str < str(existing_hit.get("first_date", cur_str)):
                    existing_hit["first_date"] = cur_str
                if cur_str >= str(existing_hit.get("last_date", "")):
                    existing_hit["last_date"] = cur_str
                merged_raws = list(dict.fromkeys((existing_hit.get("raw_titles") or []) + ext["raw_titles"]))
                existing_hit["raw_titles"] = merged_raws[:4]
                merged_tks = sorted(set(existing_hit.get("tickers") or []) | set(ext["tickers"]))
                existing_hit["tickers"] = merged_tks[:6]
                added_or_updated += 1
            else:
                first_date_str = cur_str
                if ext["explicit_mmdd"]:
                    # 仅当同市场存在该首见日期或跨年合理日期时采用
                    cand_year = current_date.year
                    m_num = int(ext["explicit_mmdd"][:2])
                    if m_num > current_date.month + 1:
                        cand_year -= 1
                    cand_iso = f"{cand_year:04d}-{ext['explicit_mmdd']}"
                    if cand_iso < cur_str:
                        first_date_str = cand_iso
                self.items.append(
                    {
                        "market": market,
                        "first_date": first_date_str,
                        "last_date": cur_str,
                        "edition": edition,
                        "source_tag": ext["source_tag"],
                        "summary": ext["summary"],
                        "raw_titles": ext["raw_titles"],
                        "tickers": ext["tickers"],
                    }
                )
                added_or_updated += 1

        self.save(ref_date=current_date)
        logger.info("NewsHistoryTracker: recorded/updated %d featured news items for %s (%s).", added_or_updated, market, cur_str)
        return added_or_updated


def _split_top_level_semicolons(text: str) -> List[str]:
    """仅在括号、中括号、书名号、引号和反引号之外的顶层中文分号 `；` 处断句。"""
    clauses: List[str] = []
    buf: List[str] = []
    paren_depth = 0
    quote_depth = 0
    in_backtick = False
    open_chars = set("（([【《")
    close_chars = set("）)]】》")

    for ch in text:
        if ch == "`":
            in_backtick = not in_backtick
            buf.append(ch)
            continue
        if not in_backtick:
            if ch in open_chars:
                paren_depth += 1
            elif ch in close_chars:
                paren_depth = max(0, paren_depth - 1)
            elif ch == "“":
                quote_depth += 1
            elif ch == "”":
                quote_depth = max(0, quote_depth - 1)
            elif ch == "；" and paren_depth == 0 and quote_depth == 0:
                buf.append(ch)
                seg = "".join(buf).strip()
                if seg:
                    clauses.append(seg)
                buf = []
                continue
        buf.append(ch)

    tail = "".join(buf).strip()
    if tail:
        clauses.append(tail)
    return clauses


def _strip_noisy_backticks(line: str) -> str:
    """
    剥离普通数值、涨跌幅、量比、金额和时间戳出处上的灰底反引号，
    仅保留股票/指数/期货/期权代码（如 `SOXX`、`NVDA`、`^TNX`、`GC=F`、`002268`、`660P`）。
    """
    # 1. 时间与媒体出处：`[12-31 13:03 ET | Barron's]` -> *[12-31 13:03 ET | Barron's]*
    line = re.sub(r"`(\[[^`\]]*\d{2}-\d{2}[^`\]]*\])`", r"*\1*", line)
    # 2. 带正负号的涨跌幅或数值：`+1.32%`、`-0.65%`、`+230.6%`
    line = re.sub(r"`([+-]\d+(?:,\d{3})*(?:\.\d+)?(?:%|x|X|倍|亿|万|bp|bps|点|分)?)`", r"\1", line)
    # 3. 含小数点的价格/量比/百分比/美元价：`135.67`、`0.58x`、`5.2%`、`$4,500.5`
    line = re.sub(r"`(\$?\d+(?:,\d{3})*\.\d+(?:%|x|X|倍|亿|万|bp|bps|点|分)?)`", r"\1", line)
    # 4. 带货币符号或单位/百分号/倍数的整数：`$157`、`5%`、`10x`、`85分`、`50亿`
    line = re.sub(r"`(\$\d+(?:,\d{3})*(?:亿|万|B|M)?)`", r"\1", line)
    line = re.sub(r"`(\d+(?:,\d{3})*(?:%|x|X|倍|亿|万|bp|bps|点|分))`", r"\1", line)
    # 5. 1~4位纯整数（如期权行权价 `130`、`660`、`670`、年份 `2026`；A股6位代码 `002268` 保留不动）
    line = re.sub(r"`(\d{1,4})`", r"\1", line)
    return line


def polish_ai_markdown(md_text: str) -> str:
    """对大模型生成的复盘正文执行确定性排版减负：去数字灰底块 + 顶层分号长句自动断行。"""
    if not md_text:
        return md_text

    out_lines: List[str] = []
    in_code_block = False
    in_decision_card = False

    for raw_line in md_text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_code_block = not in_code_block
            out_lines.append(raw_line)
            continue
        if in_code_block:
            out_lines.append(raw_line)
            continue

        if stripped.startswith("### "):
            in_decision_card = "决策卡" in stripped
            out_lines.append(_strip_noisy_backticks(raw_line))
            continue

        # 跳过标题、表格行、分割线、引用块和底部模型签名
        if (
            not stripped
            or stripped.startswith(("#", "|", ">", "---"))
            or stripped.startswith("*🤖")
        ):
            out_lines.append(raw_line)
            continue

        cleaned_line = _strip_noisy_backticks(raw_line)

        # 顶部 30 秒决策卡仅在单行超 115 字且含顶层分号时断行；正文章节单行超 56 字遇顶层分号即断行
        min_split_len = 115 if in_decision_card else 56
        if "；" in cleaned_line and len(cleaned_line.strip()) >= min_split_len:
            m_bullet = re.match(r"^(\s*)([-*])\s+(.+)$", cleaned_line)
            if m_bullet:
                indent, marker, body = m_bullet.group(1), m_bullet.group(2), m_bullet.group(3)
                clauses = _split_top_level_semicolons(body)
                if len(clauses) >= 2 and all(len(c) >= 8 for c in clauses):
                    out_lines.append(f"{indent}{marker} {clauses[0]}")
                    sub_indent = indent + "  " if len(indent) < 2 else indent
                    for c in clauses[1:]:
                        out_lines.append(f"{sub_indent}- {c.lstrip()}")
                    continue
            elif not in_decision_card and len(cleaned_line.strip()) >= 80:
                # 普通无列表长段落（如第三节若未用列表）遇顶层分号自动转为清爽列表
                clauses = _split_top_level_semicolons(cleaned_line.strip())
                if len(clauses) >= 2 and all(len(c) >= 10 for c in clauses):
                    for c in clauses:
                        out_lines.append(f"- {c.lstrip()}")
                    continue

        out_lines.append(cleaned_line)

    return "\n".join(out_lines)


# 供四份日报共用的排版与新闻打标写作规范提示词片段
READABLE_STYLE_RULES = """4. **清爽呼吸感排版（严禁文字墙与灰底方块泛滥）**：
   - **遇分号换行、多层拆子项**：除【⚡ 30秒一屏决策卡】外，正文任何单条要点严禁超过 2 句话或把多层逻辑用分号 `；` 挤在同一行！凡涉及“指数与均线 / 权重股拆解 / 盘后异动 / 次日关键位”等多层信息，**必须拆成 2~4 条缩进二级子列表（`  - **小标签**：...`）**，每行干脆利落。
   - **反引号极简降噪**：**仅限股票/指数/期货代码**（如 `SOXX`、`NVDA`、`QQQ`、`600519`）使用反引号 `` ` ``；**所有价格、涨跌幅、量比、均线值、点位、日期出处严禁使用反引号**（关键涨跌幅或关键防线直接用 **加粗** 如 **-2.61%**，正文引用出处用斜体如 *[12-31 13:03 ET | Barron's]*）。"""
