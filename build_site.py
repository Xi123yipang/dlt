# -*- coding: utf-8 -*-
"""云端构建脚本：刷新开奖数据 → 生成手机页面的推荐号码 JSON。

由 GitHub Actions 定时运行（每周一/三/六开奖后自动执行），
把结果提交回仓库，GitHub Pages 上的手机页面直接读取，无需任何服务器常驻。

两种数据来源：
  1. 云端(GitHub Actions)：工作流先用 Playwright 真实浏览器抓取最新 30 期
     写入 latest.json（体彩接口对海外云机房按指纹拦截，普通 HTTP 会 567），
     本脚本把 latest.json 合并进 dltData.json；
  2. 本地（国内网络）：直接走 DLTTJ_v3 的增量刷新。

本地也可手动运行预览：
    python build_site.py
"""
from __future__ import annotations

import json
import math
import random
import sys
from datetime import datetime
from pathlib import Path

import DLTTJ_v3 as dlt

HERE = Path(__file__).resolve().parent
DATA_FILE = HERE / "dltData.json"
LATEST_FILE = HERE / "latest.json"
SITE_DIR = HERE / "docs"
PICKS_FILE = SITE_DIR / "picks.json"
GROUP_COUNT = 30            # 预生成 30 组，手机端"换一组"在本地轮换，无需请求后端


def update_data() -> bool:
    """刷新数据。返回 True 表示有可用数据，False 表示无数据可用。"""
    if LATEST_FILE.exists():
        # 云端模式：合并 Playwright 抓取的最新记录
        try:
            rows = json.loads(LATEST_FILE.read_text(encoding="utf-8"))
            if rows:
                saved = dlt.merge_and_save(rows, DATA_FILE)
                print(f"[构建] 已合并云端抓取的 {len(rows)} 条记录 -> {saved}")
            LATEST_FILE.unlink(missing_ok=True)  # 一次性使用，防止下次沿用旧数据
        except Exception as exc:  # noqa: BLE001
            print(f"[构建] 云端数据合并失败: {exc}", file=sys.stderr)
    else:
        # 本地/直连模式：走官方接口增量刷新（国内网络可用）
        try:
            result = dlt.refresh(DATA_FILE, verbose=True)
            print(f"[构建] 数据更新完成：新增 {result['added']} 期，"
                  f"本地共 {result['total']} 期")
        except Exception as exc:  # noqa: BLE001
            print(f"[构建] 直接刷新失败: {exc}", file=sys.stderr)

    if DATA_FILE.exists():
        try:
            dlt.load_draws(DATA_FILE)
            return True
        except Exception:  # noqa: BLE001
            pass
    print("[构建] 本地无可用数据且刷新失败", file=sys.stderr)
    return False


def main() -> int:
    dlt._reconfigure_stdio()
    if not update_data():
        return 1

    # 构建分析，预生成 30 组推荐（与 DLTTJ_v3 的选号引擎完全一致）
    draws = dlt.load_draws(DATA_FILE)
    analysis = dlt.build_analysis(draws, recent_window=dlt.DEFAULT_RECENT)
    newest = analysis.draws[0]
    # 以最新期号做种子：同一期开奖期间号码稳定，开新期后整批号码自动更新
    seed = int(newest.num) if newest.num.isdigit() else 1
    groups, relaxed = dlt.pick_groups(analysis, count=GROUP_COUNT, seed=seed)

    # ---- 复式 6+3 精选 ----
    # ① 第 1-5 组的前区/后区各自并集去重 -> 池一(M1+N1)
    # ② 第 6-10 组同样处理 -> 池二(M2+N2)
    # ③ 从两池合并中按"历史热度 + 近30期趋势 + 遗漏回补"评分取前 6 前区 / 前 3 后区 -> 6+3
    def union_zone(batch, part):
        return sorted({n for g in batch for n in g[part]})

    pool_a_front = union_zone(groups[:5], 0)
    pool_a_back = union_zone(groups[:5], 1)
    pool_b_front = union_zone(groups[5:10], 0)
    pool_b_back = union_zone(groups[5:10], 1)
    front_pool = sorted(set(pool_a_front) | set(pool_b_front))
    back_pool = sorted(set(pool_a_back) | set(pool_b_back))

    def number_score(n, stats, recent):
        s = 1.0 + 0.7 * stats.counts[n] / max(stats.expected, 1.0)
        if recent is not None and recent.draw_count:
            s += 0.4 * recent.counts[n] / max(recent.expected, 1.0)
        s += 0.25 * min(stats.omission[n] / max(stats.expected, 1.0), 2.0)
        return s

    compound_front = sorted(front_pool,
                            key=lambda n: (-number_score(n, analysis.front, analysis.recent_front), n))[:6]
    compound_back = sorted(back_pool,
                           key=lambda n: (-number_score(n, analysis.back, analysis.recent_back), n))[:3]
    # 兜底：池子不足时按热度从全号码池补足
    if len(compound_front) < dlt.FRONT_COUNT + 1:
        extra = [n for n in sorted(range(1, dlt.FRONT_MAX + 1),
                                   key=lambda n: (-number_score(n, analysis.front, analysis.recent_front), n))
                 if n not in compound_front]
        compound_front += extra[:dlt.FRONT_COUNT + 1 - len(compound_front)]
        compound_front.sort()
    if len(compound_back) < dlt.BACK_COUNT + 1:
        extra = [n for n in sorted(range(1, dlt.BACK_MAX + 1),
                                   key=lambda n: (-number_score(n, analysis.back, analysis.recent_back), n))
                 if n not in compound_back]
        compound_back += extra[:dlt.BACK_COUNT + 1 - len(compound_back)]
    compound_front.sort()
    compound_back.sort()
    bet_count = math.comb(len(compound_front), dlt.FRONT_COUNT) * math.comb(len(compound_back), dlt.BACK_COUNT)

    # ---- 6+3 候选组:第 1 组为纯热度精选,其余按热度权重随机生成(同一期结果稳定) ----
    front_scores = {n: number_score(n, analysis.front, analysis.recent_front) for n in front_pool}
    back_scores = {n: number_score(n, analysis.back, analysis.recent_back) for n in back_pool}
    COMPOUND_OPTIONS = 10

    rng = random.Random(seed + 20261206)  # 固定种子:同一天多次构建结果一致,开新期自动换新

    def weighted_pick(pool, scores, k):
        pool = list(pool)
        chosen = []
        for _ in range(k):
            w = [max(scores[n], 1e-6) for n in pool]
            n = rng.choices(pool, w, k=1)[0]
            chosen.append(n)
            pool.remove(n)
        return sorted(chosen)

    options = [(tuple(compound_front), tuple(compound_back))]
    attempts = 0
    while len(options) < COMPOUND_OPTIONS and attempts < 500:
        attempts += 1
        f = tuple(weighted_pick(front_pool, front_scores, dlt.FRONT_COUNT + 1))
        b = tuple(weighted_pick(back_pool, back_scores, dlt.BACK_COUNT + 1))
        if (f, b) in options:
            continue
        # 组间保持差异:与已有候选的前区重叠不超过 4 个
        if any(len(set(f) & set(o[0])) > 4 for o in options):
            continue
        options.append((f, b))

    payload = {
        "ok": True,
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "num": newest.num,
        "date": newest.date,
        "total_draws": len(analysis.draws),
        "total_groups": len(groups),
        "groups": [{"front": list(f), "back": list(b)} for f, b in groups],
        # 两组 M+N 并集池（M≤35、N≤12，去重）
        "pools": [
            {"label": "池一(第1-5组并集)", "front": pool_a_front, "back": pool_a_back},
            {"label": "池二(第6-10组并集)", "front": pool_b_front, "back": pool_b_back},
        ],
        # 6+3 复式精选(前区 6 个、后区 3 个)+ 候选组(前端可"换一组"切换)
        "compound": {
            "front": compound_front,
            "back": compound_back,
            "bet_count": bet_count,
            "cost": bet_count * 2,
            "options": [{"front": list(f), "back": list(b)} for f, b in options],
        },
    }
    SITE_DIR.mkdir(parents=True, exist_ok=True)
    PICKS_FILE.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    print(f"[构建] 已生成 {len(groups)} 组号码"
          f"（其中 {relaxed} 组放宽了结构约束），"
          f"数据截止 {newest.num} {newest.date} -> {PICKS_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
