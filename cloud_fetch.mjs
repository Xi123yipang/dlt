// 云端抓取：GitHub Actions(美国机房)访问体彩官网会被 EdgeOne WAF 按指纹拦截(567)。
// 双重方案：
//   1) Playwright 真实 Chromium(有头 + stealth)访问官方接口；
//   2) 回退 500.com 的 newinc 路径纯 HTTP 抓取(实测 2026-11 海外云机房可用)。
// 方法参考公开仓库 devpenn/lottery-data 的实践。
//
// 用法: xvfb-run -a node cloud_fetch.mjs
// 产出: latest.json  [{lotteryDrawNum, lotteryDrawTime, lotteryDrawResult} x 30]

import { chromium } from 'playwright-extra';
import stealth from 'puppeteer-extra-plugin-stealth';
import fs from 'node:fs/promises';

chromium.use(stealth());

const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36';
const WARMUP = 'https://www.sporttery.cn/';
const API = 'https://webapi.sporttery.cn/gateway/lottery/getHistoryPageListV1.qry?gameNo=85&provinceId=0&pageSize=30&isVerify=1&pageNo=1';
const FALLBACK = 'https://datachart.500.com/dlt/history/newinc/history.php?limit=30&sort=0';
const HEADED = process.env.HEADED === '1' || Boolean(process.env.DISPLAY);

// ---------------- 方案 1：官方接口(真实浏览器) ----------------
async function tryOfficial() {
  const browser = await chromium.launch({
    headless: !HEADED,
    args: ['--no-sandbox', '--disable-blink-features=AutomationControlled'],
  });
  try {
    const ctx = await browser.newContext({
      userAgent: UA,
      locale: 'zh-CN',
      timezoneId: 'Asia/Shanghai',
      viewport: { width: 1280, height: 800 },
    });
    const page = await ctx.newPage();
    const warm = await page.goto(WARMUP, { waitUntil: 'domcontentloaded', timeout: 60000 });
    console.log(`warmup: HTTP ${warm ? warm.status() : '?'} 标题:「${await page.title()}」`);
    await page.waitForTimeout(3000);

    let rows = null;
    for (let attempt = 1; attempt <= 3; attempt++) {
      try {
        const resp = await ctx.request.get(API, { headers: { Referer: WARMUP }, timeout: 60000 });
        if (!resp.ok()) throw new Error(`HTTP ${resp.status()}`);
        const body = await resp.json();
        const list = body && body.value && body.value.list;
        if (!Array.isArray(list)) throw new Error('结构异常');
        rows = list
          .filter((it) => it.lotteryDrawNum && it.lotteryDrawResult)
          .map((it) => ({
            lotteryDrawNum: String(it.lotteryDrawNum),
            lotteryDrawTime: String(it.lotteryDrawTime || ''),
            lotteryDrawResult: String(it.lotteryDrawResult),
          }));
        break;
      } catch (e) {
        console.log(`官方第${attempt}次请求失败: ${e.message}`);
        await page.reload({ waitUntil: 'domcontentloaded', timeout: 60000 }).catch(() => {});
        await page.waitForTimeout(4000);
      }
    }
    await page.close();
    await ctx.close();
    return rows;
  } finally {
    await browser.close();
  }
}

// ---------------- 方案 2：500.com 纯 HTTP 回退 ----------------
const ROW_RE = /<tr\s+class="t_tr1">([\s\S]*?)<\/tr>/g;
const TD_RE = /<td[^>]*>([\s\S]*?)<\/td>/g;

async function try500com() {
  const resp = await fetch(FALLBACK, { headers: { 'User-Agent': UA } });
  if (!resp.ok) throw new Error(`500.com HTTP ${resp.status}`);
  const buf = new Uint8Array(await resp.arrayBuffer());
  let html = new TextDecoder('utf-8').decode(buf);
  if (html.includes('\uFFFD')) html = new TextDecoder('gbk').decode(buf);

  const rows = [];
  const seen = new Set();
  for (const row of html.matchAll(ROW_RE)) {
    const cells = [...row[1].matchAll(TD_RE)]
      .map((t) => t[1].replace(/<[^>]+>/g, '').replace(/&nbsp;/g, '').trim());
    const date = cells.filter((c) => /^\d{4}-\d{2}-\d{2}$/.test(c)).pop();
    if (!date) continue;
    const idx = cells.findIndex((c) => c.length >= 4 && c.length <= 7 && /^\d+$/.test(c));
    if (idx < 0) continue;
    const issue = cells[idx];
    if (seen.has(issue)) continue;
    // 期号后固定取 7 个两位数：前区 5 + 后区 2
    const balls = cells.slice(idx + 1)
      .filter((c) => c.length === 2 && /^\d+$/.test(c))
      .slice(0, 7)
      .map(Number);
    if (balls.length !== 7) continue;
    if (balls.some((n) => n < 1 || n > 35)) continue;
    seen.add(issue);
    rows.push({
      lotteryDrawNum: issue,
      lotteryDrawTime: date,
      lotteryDrawResult: balls.map((n) => String(n).padStart(2, '0')).join(' '),
    });
    if (rows.length >= 30) break;
  }
  if (rows.length === 0) throw new Error('500.com 解析结果为空');
  return rows;
}

// ---------------- 主流程 ----------------
let rows = null;
try {
  rows = await tryOfficial();
  console.log('官方源抓取成功');
} catch (e) {
  console.log(`官方源失败(${e.message})，回退 500.com`);
}
if (!rows) {
  rows = await try500com();
  console.log('500.com 回退源抓取成功');
}

rows.sort((a, b) => (a.lotteryDrawNum < b.lotteryDrawNum ? 1 : -1));
await fs.writeFile('latest.json', JSON.stringify(rows, null, 2) + '\n');
console.log(`OK: ${rows.length} 期, 最新 第${rows[0].lotteryDrawNum}期 ${rows[0].lotteryDrawTime} ${rows[0].lotteryDrawResult}`);
