// 云端抓取：GitHub Actions(美国机房)访问体彩官方接口会被 EdgeOne WAF 拦截(567)，
// 但 500.com 的 newinc 数据页(腾讯 CDN 未对该路径做指纹拦截)纯 HTTP 即可访问，
// 实测 2026-11 从 GitHub 云机房抓取成功。方法参考公开仓库 devpenn/lottery-data。
//
// 用法: node cloud_fetch.mjs
// 产出: latest.json  [{lotteryDrawNum, lotteryDrawTime, lotteryDrawResult} x 30]
// 无需任何 npm 依赖(仅用 Node 20+ 内置 fetch)。

import fs from 'node:fs/promises';

const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36';
const URL_500 = 'https://datachart.500.com/dlt/history/newinc/history.php?limit=30&sort=0';

const ROW_RE = /<tr\s+class="t_tr1">([\s\S]*?)<\/tr>/g;
const TD_RE = /<td[^>]*>([\s\S]*?)<\/td>/g;

const resp = await fetch(URL_500, { headers: { 'User-Agent': UA } });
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

rows.sort((a, b) => (a.lotteryDrawNum < b.lotteryDrawNum ? 1 : -1));
await fs.writeFile('latest.json', JSON.stringify(rows, null, 2) + '\n');
console.log(`OK: ${rows.length} 期, 最新 第${rows[0].lotteryDrawNum}期 ${rows[0].lotteryDrawTime} ${rows[0].lotteryDrawResult}`);
