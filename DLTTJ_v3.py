# -*- coding: utf-8 -*-
"""大乐透（超级大乐透）历史开奖数据抓取与号码统计（v3 优化版）。

纯标准库实现（不依赖 numpy / requests），可直接用任意 Python 3.8+ 运行。

v3 相对 v2 的主要优化：
  1. 推荐引擎升级：候选号从"纯随机采样"改为"按历史频率加权采样"，
     再用多维评分（和值偏离、区间形态常见度、冷热覆盖、遗漏回补、
     与上期重号数）挑选"分布最贴合历史"的一注，而非纯随机碰运气；
  2. 分析维度扩充：新增近 N 期趋势（默认 30 期）、尾数统计、
     前区和值分布直方图、后区热门组合统计；
  3. 性能：所有统计一次算好、全局复用（Analysis 上下文），
     全量抓取支持多线程并发（--jobs）；
  4. 导出：--csv 明细增加近 N 期/趋势列，新增 --history-out 导出全部历史开奖；
  5. 完全兼容 v2 的命令行参数与数据文件格式。

用法示例：
    python DLTTJ_v3.py                        # 自动增量更新 + 分析 + 推荐 1 注（默认行为）
    python DLTTJ_v3.py --no-fetch             # 离线：只用本地数据，不联网
    python DLTTJ_v3.py --full                 # 强制全量重抓（默认 3 线程并发）
    python DLTTJ_v3.py --full --jobs 6        # 全量抓取用 6 线程
    python DLTTJ_v3.py --watch                # 常驻监听，出新一期自动更新并提示
    python DLTTJ_v3.py --pick 5               # 推荐 5 组
    python DLTTJ_v3.py --pick 0               # 只分析不推荐
    python DLTTJ_v3.py --pick 1 --seed 42     # 固定随机种子，结果可复现
    python DLTTJ_v3.py --pick 1 --pick-out 推荐号码.csv
    python DLTTJ_v3.py --json other.json --top 10
    python DLTTJ_v3.py --csv dlt_stats.csv    # 导出统计明细
    python DLTTJ_v3.py --history-out dlt_history.csv   # 导出全部历史开奖
    python DLTTJ_v3.py --recent 50            # 近期趋势窗口改为 50 期

数据来源：中国体彩网 webapi（gameNo=85 即超级大乐透）。
"""
from __future__ import annotations

import argparse
import csv
import http.client
import itertools
import json
import math
import os
import random
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Sequence

FRONT_COUNT, FRONT_MAX = 5, 35
BACK_COUNT, BACK_MAX = 2, 12
# 前区常用的五个区间，结构统计和选号共用
ZONES = ((1, 7), (8, 14), (15, 21), (22, 28), (29, 35))
DEFAULT_JSON = "dltData.json"

API_URL = "https://webapi.sporttery.cn/gateway/lottery/getHistoryPageListV1.qry"
GAME_NO = "85"          # 85 = 超级大乐透
PAGE_SIZE = 100         # 接口单页上限（传更大也只会返回 100）
MAX_RETRY = 3
NUMBER_RE = re.compile(r"\d+")

BIG_BOUNDARY = 18       # 大小号分界：18 及以上算"大号"
DEFAULT_RECENT = 30     # 近期趋势默认窗口（期数）
DEFAULT_JOBS = 3        # 全量抓取默认并发线程数
HOT_SIZE = 8            # 冷/热号集合大小
BIN_WIDTH = 5           # 和值直方图分档宽度


class DataError(Exception):
    """数据文件格式错误。"""


# --------------------------------------------------------------------------- #
# 数据模型
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Draw:
    """一期开奖记录。"""

    num: str                 # 期号，如 "25009"
    date: str                # 开奖日期，如 "2025-01-20"
    front: tuple[int, ...]   # 前区号码（升序）
    back: tuple[int, ...]    # 后区号码（升序）

    @property
    def sort_key(self) -> int:
        return int(self.num) if self.num.isdigit() else -1


@dataclass
class AreaStats:
    """一个号码区（前区/后区）的统计结果。"""

    name: str
    max_number: int
    per_draw: int                    # 每期从该区取几个号（前区 5、后区 2）
    draw_count: int
    counts: dict[int, int]
    omission: dict[int, int]        # 当前遗漏：距最近一次出现的期数
    max_omission: dict[int, int]    # 区间内最大遗漏

    @property
    def expected(self) -> float:
        """理论出现次数 = 期数 × 每期取号个数 / 号码总数。"""
        return self.draw_count * self.per_draw / self.max_number

    def rate(self, number: int) -> float:
        return self.counts[number] / self.draw_count if self.draw_count else 0.0


@dataclass(frozen=True)
class Analysis:
    """一次算好的全局分析上下文，所有统计/选号函数共享，避免重复扫描。

    draws 按期号倒序（最新在前）。
    """

    draws: tuple[Draw, ...]
    recent_window: int
    front: AreaStats
    back: AreaStats
    recent_front: AreaStats | None      # 近 N 期统计（--recent 0 时为 None）
    recent_back: AreaStats | None
    sums: tuple[int, ...]               # 每期前区和值（升序）
    sum_q25: int
    sum_median: int
    sum_q75: int
    odd_counts: Counter[int]            # 前区奇号个数分布
    big_counts: Counter[int]            # 前区大号个数分布
    zone_patterns: Counter[tuple[int, ...]]
    top_patterns: frozenset[tuple[int, ...]]
    hot_front: frozenset[int]
    cold_front: frozenset[int]
    back_sums: tuple[int, ...]          # 每期后区和值（升序）
    back_median: int
    back_pair_counts: Counter[tuple[int, ...]]
    span_mean: float
    consecutive_times: int
    max_consecutive: int
    repeat_counts: Counter[int]         # 与上期重号个数分布


# --------------------------------------------------------------------------- #
# 解析与加载
# --------------------------------------------------------------------------- #
def parse_numbers(raw: str, *, front: bool = True) -> tuple[int, ...]:
    """把 "03 19 21 30 32 06 09" 解析成 5+2 个号码，并做合法性校验。"""
    if not raw:
        raise ValueError("开奖号码为空")
    nums = [int(item) for item in NUMBER_RE.findall(raw)]
    expected = FRONT_COUNT + BACK_COUNT
    if len(nums) != expected:
        raise ValueError(f"号码个数应为 {expected} 个，实际 {len(nums)} 个: {raw!r}")
    part, max_number, count = (nums[:FRONT_COUNT], FRONT_MAX, FRONT_COUNT) if front \
        else (nums[FRONT_COUNT:], BACK_MAX, BACK_COUNT)
    if any(not 1 <= n <= max_number for n in part):
        raise ValueError(f"号码超出 1-{max_number} 范围: {raw!r}")
    if len(set(part)) != count:
        raise ValueError(f"号码重复: {raw!r}")
    return tuple(sorted(part))


def load_draws(path: str | Path = DEFAULT_JSON) -> list[Draw]:
    """读取体彩网 json 并返回按期号倒序（最新在前）的开奖列表。

    会自动去重（同期号只保留一条）、跳过解析失败的脏数据。
    """
    file = Path(path)
    if not file.exists():
        raise DataError(f"数据文件不存在: {file}（可加 --fetch 先抓取）")
    try:
        payload = json.loads(file.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise DataError(f"数据文件不是合法 JSON: {file} -> {exc}") from exc

    rows = (payload.get("value") or {}).get("list") or []
    draws: dict[str, Draw] = {}
    skipped = 0
    for row in rows:
        num = str(row.get("lotteryDrawNum") or "").strip()
        raw = str(row.get("lotteryDrawResult") or "")
        if not num or num in draws:
            continue
        try:
            front = parse_numbers(raw, front=True)
            back = parse_numbers(raw, front=False)
        except ValueError:
            skipped += 1
            continue
        draws[num] = Draw(num, str(row.get("lotteryDrawTime") or ""), front, back)

    if skipped:
        print(f"[警告] 跳过 {skipped} 条无法解析的开奖记录", file=sys.stderr)
    if not draws:
        raise DataError(f"未解析到任何有效开奖记录: {file}")

    total = (payload.get("value") or {}).get("total")
    if isinstance(total, int) and total > len(rows):
        print(f"[提示] 文件里只有 {len(rows)} 条，接口显示共 {total} 期，"
              f"建议加 --fetch 补全", file=sys.stderr)

    return sorted(draws.values(), key=lambda d: d.sort_key, reverse=True)


# --------------------------------------------------------------------------- #
# 统计（一次算好，全局复用）
# --------------------------------------------------------------------------- #
def compute_area_stats(draws: Sequence[Draw], *, front: bool = True) -> AreaStats:
    """一次遍历算出出现次数、当前遗漏、最大遗漏。复杂度 O(期数 × 号码总数)。"""
    max_number = FRONT_MAX if front else BACK_MAX
    counts = Counter(n for d in draws for n in (d.front if front else d.back))

    omission = dict.fromkeys(range(1, max_number + 1), 0)
    max_omission = dict.fromkeys(range(1, max_number + 1), 0)
    for draw in reversed(draws):  # 由早到晚遍历，逆序列表需先翻转
        hit = set(draw.front if front else draw.back)
        for n in range(1, max_number + 1):
            if n in hit:
                omission[n] = 0
            else:
                omission[n] += 1
                if omission[n] > max_omission[n]:
                    max_omission[n] = omission[n]

    return AreaStats(
        name="前区" if front else "后区",
        max_number=max_number,
        per_draw=FRONT_COUNT if front else BACK_COUNT,
        draw_count=len(draws),
        counts={n: counts[n] for n in range(1, max_number + 1)},
        omission=omission,
        max_omission=max_omission,
    )


def build_one_hot(draws: Sequence[Draw], *, front: bool = True) -> list[list[int]]:
    """返回 One-Hot 矩阵（行=期次，列=号码），兼容原脚本的矩阵用法。"""
    max_number = FRONT_MAX if front else BACK_MAX
    matrix = [[0] * max_number for _ in draws]
    for i, draw in enumerate(draws):
        row = matrix[i]
        for n in (draw.front if front else draw.back):
            row[n - 1] = 1
    return matrix


def zone_pattern(front: Sequence[int]) -> tuple[int, ...]:
    """前区号码在五个区间里的分布形态，如 (1, 1, 1, 1, 1)。"""
    return tuple(sum(1 for n in front if lo <= n <= hi) for lo, hi in ZONES)


def zone_coverage(front: Sequence[int]) -> int:
    """前区号码覆盖了几个区间（1~5）。"""
    return sum(1 for lo, hi in ZONES if any(lo <= n <= hi for n in front))


def build_analysis(draws: Sequence[Draw], *,
                   recent_window: int = DEFAULT_RECENT,
                   hot_size: int = HOT_SIZE) -> Analysis:
    """把分析所需的所有统计一次性算好，供展示与选号共用。"""
    if not draws:
        raise DataError("没有可用于分析的开奖数据")
    ds = tuple(draws)
    front = compute_area_stats(ds, front=True)
    back = compute_area_stats(ds, front=False)

    recent = min(recent_window, len(ds)) if recent_window else 0
    recent_front = compute_area_stats(ds[:recent], front=True) if recent else None
    recent_back = compute_area_stats(ds[:recent], front=False) if recent else None

    sums = tuple(sorted(sum(d.front) for d in ds))
    odd_counts = Counter(sum(1 for n in d.front if n % 2) for d in ds)
    big_counts = Counter(sum(1 for n in d.front if n >= BIG_BOUNDARY) for d in ds)
    zone_patterns = Counter(zone_pattern(d.front) for d in ds)
    top_patterns = frozenset(p for p, _ in zone_patterns.most_common(6))

    hot_front = frozenset(sorted(range(1, FRONT_MAX + 1),
                                 key=lambda n: (-front.counts[n], n))[:hot_size])
    cold_front = frozenset(sorted(range(1, FRONT_MAX + 1),
                                  key=lambda n: (front.counts[n], n))[:hot_size])

    back_sums = tuple(sorted(sum(d.back) for d in ds))
    back_pair_counts = Counter(tuple(sorted(d.back)) for d in ds)

    span_mean = sum(max(d.front) - min(d.front) for d in ds) / len(ds)

    consecutive_times = 0
    max_consecutive = 0
    for d in ds:
        run_len = best = 1
        for prev, cur in zip(d.front, d.front[1:]):
            if cur == prev + 1:
                run_len += 1
                best = max(best, run_len)
            else:
                run_len = 1
        if best >= 2:
            consecutive_times += 1
        max_consecutive = max(max_consecutive, best)

    repeat_counts: Counter[int] = Counter()
    for newer, older in zip(ds, ds[1:]):
        repeat_counts[len(set(newer.front) & set(older.front))] += 1

    return Analysis(
        draws=ds,
        recent_window=recent_window,
        front=front,
        back=back,
        recent_front=recent_front,
        recent_back=recent_back,
        sums=sums,
        sum_q25=sums[len(sums) // 4],
        sum_median=sums[len(sums) // 2],
        sum_q75=sums[len(sums) * 3 // 4],
        odd_counts=odd_counts,
        big_counts=big_counts,
        zone_patterns=zone_patterns,
        top_patterns=top_patterns,
        hot_front=hot_front,
        cold_front=cold_front,
        back_sums=back_sums,
        back_median=back_sums[len(back_sums) // 2],
        back_pair_counts=back_pair_counts,
        span_mean=span_mean,
        consecutive_times=consecutive_times,
        max_consecutive=max_consecutive,
        repeat_counts=repeat_counts,
    )


def sum_histogram(values: Sequence[int], bin_width: int = BIN_WIDTH) -> list[tuple[int, int, int]]:
    """把和值序列按 bin_width 分档计数，返回 [(档起点, 档终点, 期数), ...]。"""
    if not values:
        return []
    lo = min(values) // bin_width * bin_width
    hi = (max(values) // bin_width + 1) * bin_width
    counts = Counter(v // bin_width * bin_width for v in values)
    return [(s, s + bin_width - 1, counts[s]) for s in range(lo, hi, bin_width)]


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #
def _width(text: str) -> int:
    """按终端显示宽度计算（中文占 2 列）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _pad(text: str, width: int, align: str = ">") -> str:
    space = " " * max(width - _width(text), 0)
    return space + text if align == ">" else text + space


def trend_symbol(rate: float, recent_rate: float) -> str:
    """近 N 期相对全历史的冷热走势：↑升温 / ↓降温 / →平稳。"""
    if not rate:
        return "→" if not recent_rate else "↑"
    if recent_rate >= rate * 1.15:
        return "↑"
    if recent_rate <= rate * 0.85:
        return "↓"
    return "→"


def trend_text(rate: float, recent_rate: float) -> str:
    """CSV 用的趋势文字（避免箭头字体问题）。"""
    symbol = trend_symbol(rate, recent_rate)
    return {"↑": "升", "↓": "降", "→": "平"}[symbol]


def print_area_table(stats: AreaStats, top: int = 3,
                     recent: AreaStats | None = None, window: int = 0) -> None:
    print(f"\n【{stats.name} 1-{stats.max_number}】共 {stats.draw_count} 期，"
          f"理论出现次数 {stats.expected:.1f} 次")

    headers = ["号码", "出现", "出现率", "偏差"]
    aligns = [">", ">", ">", ">"]
    if recent is not None:
        headers += [f"近{window}期", "趋势"]
        aligns += [">", ">"]
    headers += ["当前遗漏", "最大遗漏"]
    aligns += [">", ">"]
    widths = [max(_width(h), 6) for h in headers]

    print("  ".join(_pad(h, w, a) for h, w, a in zip(headers, widths, aligns)))
    print("-" * (sum(widths) + 2 * (len(widths) - 1)))
    for n in range(1, stats.max_number + 1):
        count = stats.counts[n]
        cells = [str(n), str(count), f"{stats.rate(n):.1%}",
                 f"{count - stats.expected:+.1f}"]
        if recent is not None:
            cells.append(str(recent.counts[n]))
            cells.append(trend_symbol(stats.rate(n),
                                      recent.rate(n) if recent.draw_count else 0.0))
        cells += [str(stats.omission[n]), str(stats.max_omission[n])]
        print("  ".join(_pad(c, w, a) for c, w, a in zip(cells, widths, aligns)))

    hot = sorted(stats.counts, key=lambda n: (-stats.counts[n], n))[:top]
    cold = sorted(stats.counts, key=lambda n: (stats.counts[n], n))[:top]
    print("最热: " + "、".join(f"{n:02d}({stats.counts[n]}次)" for n in hot))
    print("最冷: " + "、".join(f"{n:02d}({stats.counts[n]}次)" for n in cold))
    stale = sorted(stats.counts, key=lambda n: (-stats.omission[n], n))[:top]
    print("遗漏最久: " + "、".join(f"{n:02d}({stats.omission[n]}期)" for n in stale))
    if recent is not None and recent.draw_count:
        recent_hot = sorted(recent.counts, key=lambda n: (-recent.counts[n], n))[:top]
        print(f"近{window}期最热: " + "、".join(f"{n:02d}({recent.counts[n]}次)"
                                                for n in recent_hot))


def print_histogram(items: Sequence[tuple[int, int, int]], bar_width: int = 24) -> None:
    """打印 ASCII 直方图。"""
    items = [it for it in items if it[2]]
    if not items:
        return
    max_count = max(c for _, _, c in items)
    for lo, hi, cnt in items:
        bar = "█" * max(1, round(cnt / max_count * bar_width))
        print(f"  {lo:3d}-{hi:3d}  {bar} {cnt}期")


def print_structural(a: Analysis) -> None:
    n = len(a.draws)
    print("\n【前区结构特征】")
    print(f"和值    平均 {sum(a.sums) / n:.1f}，中位 {a.sum_median}，"
          f"最小 {a.sums[0]}，最大 {a.sums[-1]}")
    print(f"跨度    平均 {a.span_mean:.1f}")
    odd = "、".join(f"{k}奇{FRONT_COUNT - k}偶 {v}期({v / n:.1%})"
                    for k, v in sorted(a.odd_counts.items(), reverse=True))
    print(f"奇偶比  {odd}")
    big = "、".join(f"{k}大{FRONT_COUNT - k}小 {v}期({v / n:.1%})"
                    for k, v in sorted(a.big_counts.items(), reverse=True))
    print(f"大小比  {big}")
    zones = "  ".join(f"{lo}-{hi}:{sum(1 for d in a.draws for x in d.front if lo <= x <= hi)}"
                      for lo, hi in ZONES)
    print(f"区间分布 {zones}")
    print(f"连号    出现 {a.consecutive_times} 期（{a.consecutive_times / n:.1%}），"
          f"最长 {a.max_consecutive} 连")
    repeat = "、".join(f"重{k}个 {v}期" for k, v in sorted(a.repeat_counts.items()))
    print(f"与上期重号 {repeat}")
    tails = Counter(x % 10 for d in a.draws for x in d.front)
    print(f"尾数    最热 " + "、".join(f"尾{k}({v}次)" for k, v in tails.most_common(5)))
    print("和值分布（每 5 分一档）:")
    print_histogram(sum_histogram(a.sums))

    back_odd = Counter(sum(1 for x in d.back if x % 2) for d in a.draws)
    print("\n【后区结构特征】")
    print(f"后区和值 平均 {sum(a.back_sums) / n:.1f}，中位 {a.back_median}")
    b_odd = "、".join(f"{k}奇{2 - k}偶 {v}期({v / n:.1%})"
                      for k, v in sorted(back_odd.items(), reverse=True))
    print(f"后区奇偶 {b_odd}")
    pairs_top = "、".join(f"{p[0]:02d}-{p[1]:02d}({c}期)"
                          for p, c in a.back_pair_counts.most_common(5))
    print(f"热门组合 {pairs_top}")


def export_csv(front: AreaStats, back: AreaStats, path: str | Path,
               recent_front: AreaStats | None = None,
               recent_back: AreaStats | None = None,
               window: int = 0) -> Path:
    """导出统计明细，utf-8-sig 便于 Excel 直接打开。"""
    out = Path(path)
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        header = ["区域", "号码", "出现次数", "出现率", "理论次数", "偏差",
                  "当前遗漏", "最大遗漏"]
        if recent_front is not None:
            header += [f"近{window}期出现", "趋势"]
        writer.writerow(header)
        for stats, recent in ((front, recent_front), (back, recent_back)):
            for n in range(1, stats.max_number + 1):
                row = [stats.name, n, stats.counts[n], f"{stats.rate(n):.4f}",
                       f"{stats.expected:.2f}",
                       f"{stats.counts[n] - stats.expected:+.2f}",
                       stats.omission[n], stats.max_omission[n]]
                if recent is not None:
                    row += [recent.counts[n],
                            trend_text(stats.rate(n),
                                       recent.rate(n) if recent.draw_count else 0.0)]
                writer.writerow(row)
    return out


def export_history(draws: Sequence[Draw], path: str | Path) -> Path:
    """导出全部历史开奖（期号、日期、前区、后区、结构特征）。"""
    out = Path(path)
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["期号", "开奖日期", "前区1", "前区2", "前区3", "前区4", "前区5",
                         "后区1", "后区2", "和值", "跨度", "奇偶比", "大小比", "区间形态"])
        for d in draws:
            odd = sum(1 for n in d.front if n % 2)
            big = sum(1 for n in d.front if n >= BIG_BOUNDARY)
            zones = "-".join(str(c) for c in zone_pattern(d.front))
            writer.writerow([
                d.num, d.date, *[f"{n:02d}" for n in d.front],
                *[f"{n:02d}" for n in d.back], sum(d.front),
                max(d.front) - min(d.front), f"{odd}:{FRONT_COUNT - odd}",
                f"{big}:{FRONT_COUNT - big}", zones,
            ])
    return out


# --------------------------------------------------------------------------- #
# 结构化选号（形态筛选 + 频率加权，不构成预测）
# --------------------------------------------------------------------------- #
def front_number_weights(a: Analysis) -> dict[int, float]:
    """前区号码的采样权重：历史频率为主、近 N 期趋势为辅、遗漏适度回补。

    权重越高的号码被抽进候选的概率越大，从而使推荐"分布贴近历史"。
    """
    weights: dict[int, float] = {}
    for n in range(1, FRONT_MAX + 1):
        w = 1.0
        w += 0.7 * a.front.counts[n] / a.front.expected
        if a.recent_front is not None and a.recent_front.draw_count:
            w += 0.4 * a.recent_front.counts[n] / a.recent_front.expected
        w += 0.25 * min(a.front.omission[n] / max(a.front.expected, 1.0), 2.0)
        weights[n] = max(w, 0.05)
    return weights


def weighted_sample(rng: random.Random, weights: dict[int, float], k: int) -> tuple[int, ...]:
    """按权重不放回抽 k 个号码，返回升序元组。"""
    pool = list(weights)
    chosen: list[int] = []
    for _ in range(k):
        w = [weights[n] for n in pool]
        n = rng.choices(pool, w, k=1)[0]
        chosen.append(n)
        pool.remove(n)
    return tuple(sorted(chosen))


def evaluate_front(front: Sequence[int], a: Analysis, weights: dict[int, float]) -> tuple[int, float]:
    """评估一组前区号码：(结构违规数, 贴合度评分)。

    评分越低越贴合历史：和值偏离中位数、区间形态是否常见、与上期重号数、
    冷热号覆盖、号码加权分（权重越高代表越贴合历史分布）。
    """
    total = sum(front)
    odd = sum(1 for n in front if n % 2)
    big = sum(1 for n in front if n >= BIG_BOUNDARY)
    violations = 0
    if not a.sum_q25 <= total <= a.sum_q75:
        violations += 1
    if odd not in (2, 3):
        violations += 1
    if big not in (2, 3):
        violations += 1
    if zone_coverage(front) < 3:
        violations += 1
    overlap = len(set(front) & set(a.draws[0].front))
    if overlap > 1:
        violations += 1

    score = abs(total - a.sum_median) / 8.0
    if zone_pattern(front) not in a.top_patterns:
        score += 2.0
    score += 0.5 * overlap
    fs = set(front)
    score -= 0.6 * len(fs & a.hot_front)     # 覆盖热号加分
    score -= 0.2 * len(fs & a.cold_front)    # 少量补冷号加分
    score -= (sum(weights[n] for n in front) / FRONT_COUNT) * 1.5
    return violations, score


def back_pair_score(pair: tuple[int, ...], a: Analysis) -> float:
    """后区组合评分：和值接近中位数 + 历史出现过的组合 + 成员热度。越低越好。"""
    s = abs(sum(pair) - a.back_median) / 2.0
    s -= a.back_pair_counts.get(pair, 0) * 0.4
    min_rate = min(a.back.counts[n] / max(a.back.expected, 1e-9) for n in pair)
    s -= min_rate * 0.6
    return s


def make_back(rng: random.Random, a: Analysis,
              used: set[tuple[int, ...]]) -> tuple[int, ...]:
    """按评分挑后区组合；在最好的一档里随机取，保证每次有变化。"""
    pairs = [tuple(sorted(p)) for p in itertools.combinations(range(1, BACK_MAX + 1), BACK_COUNT)]
    pool = [p for p in pairs if p not in used] or pairs
    scored = {p: back_pair_score(p, a) for p in pool}
    ordered = sorted(pool, key=lambda p: scored[p])
    best = scored[ordered[0]]
    tier = [p for p in ordered if scored[p] <= best + 0.6]
    return rng.choice(tier)


def recommend_one(a: Analysis, seed: int | None = None,
                  candidates: int = 6000) -> tuple[tuple[int, ...], tuple[int, ...], bool]:
    """推荐一注：加权采样生成候选，取结构违规最少、评分最优的一组。

    返回 (前区, 后区, 是否放宽了结构约束)。
    """
    rng = random.Random(seed)
    weights = front_number_weights(a)

    best: tuple[int, float, tuple[int, ...]] | None = None
    for _ in range(candidates):
        front = weighted_sample(rng, weights, FRONT_COUNT)
        v, s = evaluate_front(front, a, weights)
        if best is None or (v, s) < (best[0], best[1]):
            best = (v, s, front)

    if best is None:  # 极端兜底
        front = tuple(sorted(rng.sample(range(1, FRONT_MAX + 1), FRONT_COUNT)))
        relaxed = True
    else:
        violations, _score, front = best
        relaxed = violations > 0

    latest_back = tuple(sorted(a.draws[0].back))
    back = make_back(rng, a, used={latest_back})
    return front, back, relaxed


def print_recommendation(front: Sequence[int], back: Sequence[int],
                         a: Analysis, seed: int | None = None,
                         relaxed: bool = False) -> None:
    """打印单注推荐及依据。"""
    total = sum(front)
    odd = sum(1 for n in front if n % 2)
    big = sum(1 for n in front if n >= BIG_BOUNDARY)
    pattern = zone_pattern(front)
    overlap = len(set(front) & set(a.draws[0].front))
    n = len(a.draws)

    hot = sorted(front, key=lambda x: -a.front.counts[x])[:1]
    cold = sorted(front, key=lambda x: a.front.counts[x])[:1]
    pair = tuple(sorted(back))

    print("\n" + "=" * 60)
    print("【推荐 1 注】")
    print("   前区 " + " ".join(f"{x:02d}" for x in front)
          + "    后区 " + " ".join(f"{x:02d}" for x in back))
    print("=" * 60)
    print(f"依据（{n} 期历史统计，截止 {a.draws[0].num} {a.draws[0].date}）：")
    print(f"  和值 {total}，历史中位 {a.sum_median}，常见区间 {a.sum_q25}-{a.sum_q75}")
    print(f"  区间形态 {'-'.join(map(str, pattern))}"
          f"，历史出现 {a.zone_patterns[pattern]} 期（{a.zone_patterns[pattern] / n:.1%}）")
    print(f"  奇偶 {odd}:{FRONT_COUNT - odd}，历史占比 {a.odd_counts[odd] / n:.1%}"
          f"；大小 {big}:{FRONT_COUNT - big}，历史占比 {a.big_counts[big] / n:.1%}")
    print(f"  与上期 {a.draws[0].num} 重号 {overlap} 个，覆盖区间 {zone_coverage(front)} 个")
    if a.recent_front is not None:
        detail = "  ".join(
            f"{x:02d}({a.front.counts[x]}次/近{a.recent_front.draw_count}期"
            f"{a.recent_front.counts[x]}次/遗漏{a.front.omission[x]})" for x in front)
    else:
        detail = "  ".join(f"{x:02d}({a.front.counts[x]}次/遗漏{a.front.omission[x]})"
                           for x in front)
    print("  前区热度 " + detail)
    print(f"  含热号 {hot[0]:02d}（{a.front.counts[hot[0]]} 次）"
          f"、冷号 {cold[0]:02d}（{a.front.counts[cold[0]]} 次）")
    print(f"  后区 {back[0]:02d} {back[1]:02d}，和值 {sum(back)}（历史中位 {a.back_median}），"
          f"该组合历史出现 {a.back_pair_counts.get(pair, 0)} 次，避开上期组合")
    if relaxed:
        print("  （候选未能全部满足结构约束，已给出最接近历史的一组）")
    if seed is not None:
        print(f"（随机种子 {seed}，加 --seed {seed} 可复现）")
    print("提醒：共 21,425,712 种组合、概率完全相同，本推荐仅形态贴近历史，不提高中奖率。")


def pick_groups(a: Analysis, count: int = 5, seed: int | None = None,
                attempts_per_group: int = 2500) -> tuple[list[tuple[tuple[int, ...], tuple[int, ...]]], int]:
    """按历史结构形态 + 频率加权筛选多组号码。

    约束：和值落在历史 25%~75% 分位；奇偶、大小均为 3:2 或 2:3；前区至少覆盖 3 个区间；
    与最新一期最多重 1 个号；组间前区重叠不超过 2 个号、整批单号复用有上限。
    这只是形态筛选，中奖概率与机选完全相同。

    返回 (组合列表, 放宽条件的组数)。
    """
    rng = random.Random(seed)
    weights = front_number_weights(a)
    latest_back = tuple(sorted(a.draws[0].back))

    groups: list[tuple[tuple[int, ...], tuple[int, ...]]] = []
    relaxed = 0
    usage = Counter()                     # 每个前区号码在整批里被用到的次数
    reuse_limit = max(2, math.ceil(count * 0.6))
    used_backs = {latest_back}

    while len(groups) < count:
        best: tuple[int, float, tuple[int, ...], tuple[int, ...]] | None = None
        for _ in range(attempts_per_group):
            front = weighted_sample(rng, weights, FRONT_COUNT)
            if any(front == g[0] for g in groups):
                continue
            v, s = evaluate_front(front, a, weights)
            if any(len(set(front) & set(g[0])) > 2 for g in groups):
                v += 2
            if any(usage[n] >= reuse_limit for n in front):
                v += 1
            if best is not None and (v, s) >= (best[0], best[1]):
                continue
            back = make_back(rng, a, used_backs)
            best = (v, s, front, back)

        if best is None:  # 极端兜底：只保证去重
            while True:
                front = tuple(sorted(rng.sample(range(1, FRONT_MAX + 1), FRONT_COUNT)))
                if not any(front == g[0] for g in groups):
                    break
            back = make_back(rng, a, used_backs)
            best = (9, 0.0, front, back)

        violations, _score, front, back = best
        if violations:
            relaxed += 1
        groups.append((front, back))
        usage.update(front)
        used_backs.add(tuple(sorted(back)))
    return groups, relaxed


def print_picked(groups: Sequence[tuple[tuple[int, ...], tuple[int, ...]]],
                 a: Analysis, relaxed: int = 0, seed: int | None = None) -> None:
    total_combo = math.comb(FRONT_MAX, FRONT_COUNT) * math.comb(BACK_MAX, BACK_COUNT)
    print("\n【结构化选号】按历史形态筛选，不代表概率提升")
    print(f"共 {total_combo:,} 种组合，任一组合中奖概率相同；每注 2 元")
    latest_front = set(a.draws[0].front)
    for i, (front, back) in enumerate(groups, 1):
        total = sum(front)
        odd = sum(1 for n in front if n % 2)
        big = sum(1 for n in front if n >= BIG_BOUNDARY)
        zones = "".join(str(c) for c in zone_pattern(front))
        print(f"{i:2d}. 前区 {' '.join(f'{n:02d}' for n in front)}"
              f"  后区 {' '.join(f'{n:02d}' for n in back)}"
              f"    和值 {total}  奇偶 {odd}:{FRONT_COUNT - odd}"
              f"  大小 {big}:{FRONT_COUNT - big}  区间 {zones}"
              f"  与上期重 {len(set(front) & latest_front)}")
    if seed is not None:
        print(f"（随机种子 {seed}，加 --seed {seed} 可复现同一批号码）")
    if relaxed:
        print(f"（其中 {relaxed} 组因组合数受限放宽了结构条件）")


def export_picks(groups: Sequence[tuple[tuple[int, ...], tuple[int, ...]]],
                 draws: Sequence[Draw], path: str | Path) -> Path:
    """把选号结果写进 CSV（utf-8-sig，Excel 可直接打开）。"""
    out = Path(path)
    latest_front = set(draws[0].front)
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["组号", "前区", "后区", "和值", "奇偶比", "大小比",
                         "区间分布", "与上期重号", "数据截止期号", "开奖日期"])
        for i, (front, back) in enumerate(groups, 1):
            odd = sum(1 for n in front if n % 2)
            big = sum(1 for n in front if n >= BIG_BOUNDARY)
            zones = "-".join(str(c) for c in zone_pattern(front))
            writer.writerow([
                i,
                " ".join(f"{n:02d}" for n in front),
                " ".join(f"{n:02d}" for n in back),
                sum(front),
                f"{odd}:{FRONT_COUNT - odd}",
                f"{big}:{FRONT_COUNT - big}",
                zones,
                len(set(front) & latest_front),
                draws[0].num,
                draws[0].date,
            ])
    return out


def render_picks(a: Analysis, count: int, seed: int | None = None,
                 pick_out: str | Path | None = None) -> None:
    """统一的选号输出：1 组走单注推荐，多组走批量筛选。"""
    seed = seed if seed is not None else random.randrange(1_000_000)
    if count == 1:
        rec_front, rec_back, relaxed = recommend_one(a, seed=seed)
        print_recommendation(rec_front, rec_back, a, seed=seed, relaxed=relaxed)
        groups: list[tuple[tuple[int, ...], tuple[int, ...]]] = [(rec_front, rec_back)]
    else:
        groups, relaxed = pick_groups(a, count=count, seed=seed)
        print_picked(groups, a, relaxed=relaxed, seed=seed)
    if pick_out:
        out = export_picks(groups, a.draws, pick_out)
        print(f"[完成] 选号结果已写入: {out}")


# --------------------------------------------------------------------------- #
# 抓取
# --------------------------------------------------------------------------- #
def _request_page(page_no: int, timeout: int = 15) -> dict:
    """请求单页，失败按指数退避重试。"""
    query = urllib.parse.urlencode({
        "gameNo": GAME_NO, "provinceId": "0",
        "pageSize": str(PAGE_SIZE), "isVerify": "1", "pageNo": str(page_no),
    })
    req = urllib.request.Request(
        f"{API_URL}?{query}",
        headers={
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
            "Referer": "https://www.lottery.gov.cn/",
            "Accept": "application/json, text/plain, */*",
        },
    )
    last_error: Exception | None = None
    for attempt in range(MAX_RETRY):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if not payload.get("success"):
                raise DataError(f"接口返回失败: {payload.get('errorMessage')}")
            return payload["value"]
        except (urllib.error.URLError, http.client.HTTPException, OSError,
                TimeoutError, json.JSONDecodeError, ValueError, DataError) as exc:
            last_error = exc
            if attempt < MAX_RETRY - 1:
                time.sleep(0.5 * 2 ** attempt)
    raise DataError(f"第 {page_no} 页抓取失败: {last_error}")


def _fetch_page(page_no: int) -> dict:
    """并发抓取用：请求前轻量限速，避免多线程同时打接口。"""
    time.sleep(0.3)
    return _request_page(page_no)


def fetch_history(limit: int | None = None, verbose: bool = True,
                  first: dict | None = None, jobs: int = DEFAULT_JOBS) -> list[dict]:
    """全量抓取历史开奖（自动翻页，因为接口单页最多 100 期）。

    `first` 可传入已经请求到的第 1 页结果，避免重复请求。
    `jobs` 为并发线程数（1 表示串行，与 v2 行为一致）。
    """
    first = first or _request_page(1)
    effective_size = int(first.get("pageSize") or PAGE_SIZE)
    total = int(first.get("total") or 0)
    pages = (total + effective_size - 1) // effective_size if total else 1
    if limit:
        pages = min(pages, (limit + effective_size - 1) // effective_size)

    rows: list[dict] = list(first.get("list") or [])
    page_nos = list(range(2, pages + 1))
    workers = max(1, min(jobs, len(page_nos))) if page_nos else 0
    if verbose:
        print(f"[抓取] 共 {total} 期 / {pages} 页 (每页 {effective_size} 条, "
              f"{workers} 线程并发)", file=sys.stderr)

    if page_nos:
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(_fetch_page, p): p for p in page_nos}
                done = 0
                for fut in as_completed(futures):
                    rows.extend((fut.result() or {}).get("list") or [])
                    done += 1
                    if verbose and (done % 10 == 0 or done == len(page_nos)):
                        print(f"[抓取] {done}/{len(page_nos)} 页完成，累计 {len(rows)} 条",
                              file=sys.stderr)
        else:
            for i, page in enumerate(page_nos, 1):
                rows.extend(_fetch_page(page).get("list") or [])
                if verbose and (i % 10 == 0 or i == len(page_nos)):
                    print(f"[抓取] {i}/{len(page_nos)} 页完成，累计 {len(rows)} 条",
                          file=sys.stderr)

    unique: dict[str, dict] = {}
    for row in rows:
        key = str(row.get("lotteryDrawNum") or "")
        if key:
            unique.setdefault(key, row)
    if limit:
        items = sorted(unique.values(),
                       key=lambda r: int(r["lotteryDrawNum"])
                       if str(r["lotteryDrawNum"]).isdigit() else -1, reverse=True)
        return items[:limit]
    return list(unique.values())


def merge_and_save(rows: Iterable[dict], path: str | Path = DEFAULT_JSON) -> Path:
    """与已有文件按“期号”合并，新数据覆盖旧数据，原子写入避免写坏文件。"""
    out = Path(path)
    existing: dict = {}
    if out.exists():
        try:
            existing = json.loads(out.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError:
            print(f"[警告] {out} 已损坏，将重新生成", file=sys.stderr)
            existing = {}

    old_value = existing.get("value") or {}
    merged: dict[str, dict] = {}
    for row in [*old_value.get("list", []), *rows]:
        num = str(row.get("lotteryDrawNum") or "")
        if num:
            merged[num] = row  # 后写入的（新抓取）优先

    ordered = sorted(merged.values(),
                     key=lambda r: int(r["lotteryDrawNum"])
                     if str(r["lotteryDrawNum"]).isdigit() else -1, reverse=True)
    payload = {
        **{k: v for k, v in existing.items() if k != "value"},
        "success": True,
        "value": {
            **old_value,
            "total": len(ordered),
            "pageSize": len(ordered),
            "pageNo": 1,
            "pages": 1,
            "list": ordered,
        },
    }

    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, out)
    return out


def read_local_rows(path: str | Path = DEFAULT_JSON) -> list[dict]:
    """读取本地文件里的开奖原始记录，文件不存在或损坏时返回空列表。"""
    file = Path(path)
    if not file.exists():
        return []
    try:
        payload = json.loads(file.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, OSError):
        return []
    return (payload.get("value") or {}).get("list") or []


def refresh(path: str | Path = DEFAULT_JSON, *, full: bool = False,
            limit: int | None = None, verbose: bool = True,
            jobs: int = DEFAULT_JOBS) -> dict:
    """增量刷新：只抓第 1 页（最新 100 期）就够，全量仅在必要时才做。

    判断逻辑：本地期数明显少于接口 total（不足一页以上）时，才会触发全量翻页。
    返回 {"added": 新增期数, "new_rows": 新增记录, "full": 是否全量, "total": 本地总期数}
    """
    first = _request_page(1)
    remote_total = int(first.get("total") or 0)
    local_rows = read_local_rows(path)
    local_nums = {str(r.get("lotteryDrawNum") or "") for r in local_rows}

    need_full = full or not local_rows or len(local_rows) < remote_total - PAGE_SIZE
    rows = fetch_history(limit=limit, verbose=verbose, first=first, jobs=jobs) if need_full \
        else list(first.get("list") or [])

    new_rows = [r for r in rows if str(r.get("lotteryDrawNum") or "") not in local_nums]
    saved = merge_and_save(rows, path)

    # 按新到旧排序，方便调用方直接展示“最新一期”
    new_rows.sort(key=lambda r: int(r["lotteryDrawNum"])
                  if str(r["lotteryDrawNum"]).isdigit() else -1, reverse=True)
    total = len(read_local_rows(saved))
    return {
        "added": len(new_rows),
        "new_rows": new_rows,
        "full": need_full,
        "total": total,
        "path": saved,
        "remote_total": remote_total,
    }


# --------------------------------------------------------------------------- #
# 实时监听
# --------------------------------------------------------------------------- #
DRAW_WEEKDAYS = (0, 2, 5)          # 大乐透每周一、三、六开奖（datetime.weekday 编码）
DRAW_WINDOW = (20 * 60, 22 * 60)   # 开奖窗口 20:30 起，按 20:00-22:00 加密轮询


def next_interval(base: int, now: datetime | None = None) -> int:
    """开奖窗口内缩短轮询间隔，其余时间按基础间隔。"""
    now = now or datetime.now()
    if now.weekday() in DRAW_WEEKDAYS:
        minutes = now.hour * 60 + now.minute
        if DRAW_WINDOW[0] <= minutes <= DRAW_WINDOW[1]:
            return min(base, 60)
    return base


def _format_row(row: dict) -> str:
    """把一条原始记录格式化成一行简表。"""
    num = str(row.get("lotteryDrawNum") or "")
    date = str(row.get("lotteryDrawTime") or "")
    result = str(row.get("lotteryDrawResult") or "").split()
    front = " ".join(result[:FRONT_COUNT])
    back = " ".join(result[FRONT_COUNT:FRONT_COUNT + BACK_COUNT])
    return f"{num}  {date}   前区 {front}   后区 {back}"


def watch(path: str | Path = DEFAULT_JSON, interval: int = 300,
          max_cycles: int | None = None, show_stats: bool = False,
          pick: int = 0, recent: int = DEFAULT_RECENT) -> int:
    """常驻监听：周期性增量刷新，发现新一期就打印并可选地重算统计/选号。

    Ctrl+C 退出。返回退出码。
    """
    print(f"[监听] 每 {interval} 秒检查一次（开奖日 20:00-22:00 自动缩短到 60 秒），Ctrl+C 退出")
    cycles = 0
    failures = 0
    while True:
        cycles += 1
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            result = refresh(path, verbose=False)
            failures = 0
            if result["added"]:
                print(f"\n[{stamp}] 发现 {result['added']} 期新开奖（本地共 {result['total']} 期）")
                for row in result["new_rows"]:
                    print("  + " + _format_row(row))
                if show_stats or pick:
                    draws = load_draws(path)
                    a = build_analysis(draws, recent_window=recent)
                    if show_stats:
                        print_area_table(a.front, top=3, recent=a.recent_front, window=recent)
                        print_area_table(a.back, top=3, recent=a.recent_back, window=recent)
                        print_structural(a)
                    if pick:
                        render_picks(a, pick)
                sys.stdout.flush()
            else:
                latest = read_local_rows(path)
                latest_num = str(latest[0].get("lotteryDrawNum") or "") if latest else "无"
                msg = f"[{stamp}] 无新开奖，最新 {latest_num}"
                print(msg.ljust(64), end="\r", flush=True)
        except (DataError, OSError) as exc:
            failures += 1
            print(f"\n[{stamp}] 刷新失败（第 {failures} 次）: {exc}", file=sys.stderr)
            if failures >= 5:
                print("[监听] 连续失败过多，已退出", file=sys.stderr)
                return 1

        if max_cycles is not None and cycles >= max_cycles:
            print(f"\n[监听] 已完成 {cycles} 轮检查，退出")
            return 0
        time.sleep(next_interval(interval))


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="大乐透历史开奖抓取与号码统计")
    parser.add_argument("--json", default=DEFAULT_JSON, help="数据文件路径")
    parser.add_argument("--no-fetch", action="store_true",
                        help="跳过开跑前的自动增量更新，只用本地数据（离线模式）")
    parser.add_argument("--fetch", action="store_true",
                        help="兼容旧用法；现在默认就会自动增量更新，无需显式指定")
    parser.add_argument("--full", action="store_true",
                        help="强制全量重新抓取（默认 3 线程并发），数据缺页时用")
    parser.add_argument("--watch", type=int, nargs="?", const=300, default=None,
                        metavar="秒", help="常驻监听，每隔 N 秒检查新开奖（默认 300）")
    parser.add_argument("--limit", type=int, default=None, help="抓取时只保留最近 N 期")
    parser.add_argument("--top", type=int, default=3, help="冷热/遗漏展示条数")
    parser.add_argument("--csv", default=None, help="导出统计明细到 CSV")
    parser.add_argument("--history-out", default=None, metavar="路径",
                        help="导出全部历史开奖到 CSV")
    parser.add_argument("--no-detail", action="store_true", help="只打印摘要，不打印逐号表格")
    parser.add_argument("--pick", type=int, default=1, metavar="N",
                        help="生成 N 组号码，默认 1 组；0 表示不推荐")
    parser.add_argument("--seed", type=int, default=None, help="选号随机种子，便于复现")
    parser.add_argument("--pick-out", default=None, metavar="路径",
                        help="把选号结果写入 CSV（配合 --pick 使用）")
    parser.add_argument("--recent", type=int, default=DEFAULT_RECENT, metavar="N",
                        help="近期趋势窗口：统计近 N 期冷热（默认 30，0 表示关闭）")
    parser.add_argument("--jobs", type=int, default=DEFAULT_JOBS, metavar="N",
                        help="全量抓取并发线程数（默认 3，1 表示串行）")
    return parser.parse_args(argv)


def _reconfigure_stdio() -> None:
    """把 stdout/stderr 统一为 UTF-8，避免中文 Windows（GBK 控制台/重定向）下乱码。

    对真实控制台无副作用（Windows 控制台走 WriteConsoleW 宽字符通道）。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except (AttributeError, ValueError):
            pass  # 非常老的 Python 或不可重配置的流：保持默认


def main(argv: Sequence[str] | None = None) -> int:
    _reconfigure_stdio()
    args = parse_args(argv)

    if args.watch is not None:
        # 监听模式下先刷新一次，再进入循环；版本/统计信息不重复打印
        try:
            result = refresh(args.json, full=args.full, limit=args.limit, jobs=args.jobs)
            if result["added"]:
                print(f"[刷新] 新增 {result['added']} 期，本地共 {result['total']} 期")
                for row in result["new_rows"]:
                    print("  + " + _format_row(row))
            else:
                print(f"[刷新] 无新开奖，本地共 {result['total']} 期")
        except (DataError, OSError) as exc:
            print(f"[警告] 首次刷新失败: {exc}", file=sys.stderr)
        return watch(args.json, interval=args.watch, show_stats=not args.no_detail,
                     pick=args.pick, recent=args.recent)

    update_status = "已跳过（--no-fetch）"
    if not args.no_fetch and args.watch is None:
        # 默认每次运行都做一次增量更新，保证数据和官网同步
        started = time.perf_counter()
        try:
            result = refresh(args.json, full=args.full, limit=args.limit, jobs=args.jobs)
            mode = "全量" if result["full"] else "增量"
            update_status = (f"{mode}更新成功，新增 {result['added']} 期，"
                             f"耗时 {time.perf_counter() - started:.1f}s")
            for row in result["new_rows"]:
                print("  + " + _format_row(row))
        except (DataError, OSError) as exc:
            update_status = f"更新失败（{exc}），改用本地已有数据"
            print(f"[警告] {update_status}", file=sys.stderr)

    draws = load_draws(args.json)
    a = build_analysis(draws, recent_window=args.recent)
    newest, oldest = a.draws[0], a.draws[-1]
    print("=" * 60)
    print(f"大乐透号码统计    {args.json}")
    print(f"期数 {len(a.draws)} 期（{oldest.num} {oldest.date} ~ {newest.num} {newest.date}）")
    print(f"数据状态 {update_status}")
    print(f"近期窗口 近 {args.recent} 期" if args.recent else "近期窗口 关闭")
    print(f"生成时间 {datetime.now():%Y-%m-%d %H:%M:%S}")
    print("=" * 60)

    if not args.no_detail:
        print_area_table(a.front, top=args.top, recent=a.recent_front, window=args.recent)
        print_area_table(a.back, top=args.top, recent=a.recent_back, window=args.recent)
    print_structural(a)

    print("\n【最新一期】")
    print(f"{newest.num}  {newest.date}   前区 "
          + " ".join(f"{n:02d}" for n in newest.front)
          + "   后区 " + " ".join(f"{n:02d}" for n in newest.back))
    if not args.no_detail:
        print(f"前区最热 {max(a.front.counts, key=lambda n: (a.front.counts[n], -n)):02d}"
              f"（{max(a.front.counts.values())} 次），"
              f"后区最热 {max(a.back.counts, key=lambda n: (a.back.counts[n], -n)):02d}"
              f"（{max(a.back.counts.values())} 次）")

    if args.pick > 0:
        render_picks(a, args.pick, seed=args.seed, pick_out=args.pick_out)
    elif args.pick_out:
        print("[提示] --pick-out 需要配合 --pick N 一起使用", file=sys.stderr)

    if args.csv:
        out = export_csv(a.front, a.back, args.csv,
                         recent_front=a.recent_front, recent_back=a.recent_back,
                         window=args.recent)
        print(f"[完成] 统计明细已导出: {out}")
    if args.history_out:
        out = export_history(a.draws, args.history_out)
        print(f"[完成] 历史开奖已导出: {out}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except DataError as err:
        print(f"[错误] {err}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n[中断] 已退出", file=sys.stderr)
        sys.exit(130)
