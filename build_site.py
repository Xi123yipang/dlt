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
