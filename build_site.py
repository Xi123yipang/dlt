# -*- coding: utf-8 -*-
"""云端构建脚本：刷新开奖数据 → 生成手机页面的推荐号码 JSON。

由 GitHub Actions 定时运行（每周一/三/六开奖后自动执行），
把结果提交回仓库，GitHub Pages 上的手机页面直接读取，无需任何服务器常驻。

本地也可手动运行预览：
    python build_site.py
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import DLTTJ_v3 as dlt

HERE = Path(__file__).resolve().parent
DATA_FILE = HERE / "dltData.json"
SITE_DIR = HERE / "site"
PICKS_FILE = SITE_DIR / "picks.json"
GROUP_COUNT = 30            # 预生成 30 组，手机端"换一组"在本地轮换，无需请求后端


def main() -> int:
    dlt._reconfigure_stdio()

    # 1) 增量刷新数据（首次运行时本地无数据，会自动全量抓取）
    try:
        result = dlt.refresh(DATA_FILE, verbose=True)
        print(f"[构建] 数据更新完成：新增 {result['added']} 期，"
              f"本地共 {result['total']} 期")
    except Exception as exc:
        if not DATA_FILE.exists():
            print(f"[构建] 数据刷新失败且无本地数据: {exc}", file=sys.stderr)
            return 1
        print(f"[构建] 数据刷新失败，沿用仓库中已有数据: {exc}", file=sys.stderr)

    # 2) 构建分析，预生成 30 组推荐（与 DLTTJ_v3 的选号引擎完全一致）
    draws = dlt.load_draws(DATA_FILE)
    analysis = dlt.build_analysis(draws, recent_window=dlt.DEFAULT_RECENT)
    newest = analysis.draws[0]
    # 以最新期号做种子：同一期开奖期间号码稳定，开新期后整批号码自动更新
    seed = int(newest.num) if newest.num.isdigit() else 1
    groups, relaxed = dlt.pick_groups(analysis, count=GROUP_COUNT, seed=seed)

    payload = {
        "ok": True,
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "num": newest.num,
        "date": newest.date,
        "total_draws": len(analysis.draws),
        "total_groups": len(groups),
        "groups": [{"front": list(f), "back": list(b)} for f, b in groups],
    }
    SITE_DIR.mkdir(parents=True, exist_ok=True)
    PICKS_FILE.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    print(f"[构建] 已生成 {len(groups)} 组号码"
          f"（其中 {relaxed} 组放宽了结构约束），"
          f"数据截止 {newest.num} {newest.date} -> {PICKS_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
