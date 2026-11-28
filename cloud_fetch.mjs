// 云端抓取：GitHub Actions(美国机房)直连体彩官网接口会被 EdgeOne WAF 按
// 浏览器指纹拦截(HTTP 567)，用 Playwright 真实 Chromium(有头 + stealth 反指纹)
// 先访问官网种 cookie，再用浏览器上下文请求接口即可通过。
// 方法参考公开仓库 devpenn/lottery-data 的实践(2026-11 验证有效)。
//
// 用法: xvfb-run -a node cloud_fetch.mjs     # GitHub Actions 无显示器，用 xvfb 有头模式
// 产出: latest.json  [{lotteryDrawNum, lotteryDrawTime, lotteryDrawResult} x 30]

import { chromium } from 'playwright-extra';
import stealth from 'puppeteer-extra-plugin-stealth';
import fs from 'node:fs/promises';

chromium.use(stealth());

const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36';
const WARMUP = 'https://www.sporttery.cn/';
const API = 'https://webapi.sporttery.cn/gateway/lottery/getHistoryPageListV1.qry?gameNo=85&provinceId=0&pageSize=30&isVerify=1&pageNo=1';
// 有 xvfb(DISPLAY 存在)时用有头模式，骗过 headless 指纹检测
const HEADED = process.env.HEADED === '1' || Boolean(process.env.DISPLAY);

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
  // 先访问官网，让 WAF 的 JS 挑战执行完、种下可信 cookie
  const warm = await page.goto(WARMUP, { waitUntil: 'domcontentloaded', timeout: 60000 });
  console.log(`warmup: HTTP ${warm ? warm.status() : '?'} 标题:「${await page.title()}」`);
  await page.waitForTimeout(3000);

  let rows = null;
  let lastErr = null;
  for (let attempt = 1; attempt <= 3; attempt++) {
    try {
      const resp = await ctx.request.get(API, {
        headers: { Referer: WARMUP },
        timeout: 60000,
      });
      if (!resp.ok()) throw new Error(`HTTP ${resp.status()}`);
      const body = await resp.json();
      const list = body && body.value && body.value.list;
      if (!Array.isArray(list)) throw new Error(`结构异常: ${JSON.stringify(body).slice(0, 200)}`);
      rows = list
        .filter((it) => it.lotteryDrawNum && it.lotteryDrawResult)
        .map((it) => ({
          lotteryDrawNum: String(it.lotteryDrawNum),
          lotteryDrawTime: String(it.lotteryDrawTime || ''),
          lotteryDrawResult: String(it.lotteryDrawResult),
        }));
      break;
    } catch (e) {
      lastErr = e;
      console.log(`第${attempt}次请求失败: ${e.message}`);
      await page.reload({ waitUntil: 'domcontentloaded', timeout: 60000 }).catch(() => {});
      await page.waitForTimeout(4000);
    }
  }
  if (!rows || rows.length === 0) throw lastErr || new Error('未抓到任何开奖记录');
  await fs.writeFile('latest.json', JSON.stringify(rows, null, 2) + '\n');
  console.log(`OK: ${rows.length} 期, 最新 第${rows[0].lotteryDrawNum}期 ${rows[0].lotteryDrawTime} ${rows[0].lotteryDrawResult}`);
  await page.close();
  await ctx.close();
} finally {
  await browser.close();
}
