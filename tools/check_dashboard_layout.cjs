// Kiểm tra bằng Edge headless; mọi HTTP/WS đều bị cô lập khỏi backend thật.
const { chromium } = require('../test-tmp/ui-check/node_modules/playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '..');
(async () => {
  const browser = await chromium.launch({channel:'msedge', headless:true});
  try {
    const context = await browser.newContext();
    await context.routeWebSocket('**/*', ws => ws.close());
    await context.route('**/*', async route => {
      const pathname = new URL(route.request().url()).pathname;
      if (pathname === '/api/tariff') return route.fulfill({json:{current:{unit:'HOUR',price_vnd:5000,version_id:1,effective_at:'2026-10-25T08:00:00+07:00'},presets:{HOUR:5000,DAY:20000,WEEK:100000,MONTH:300000},history:[]}});
      if (pathname.startsWith('/api/')) return route.fulfill({json:{sessions:[],vehicles:[]}});
      const file = path.resolve(root, 'dashboard', '.' + (pathname === '/' ? '/index.html' : pathname));
      if (!file.startsWith(path.join(root,'dashboard') + path.sep) || !fs.existsSync(file)) return route.abort();
      return route.fulfill({path:file});
    });
    const page = await context.newPage();
    const output = path.join(root,'tests','artifacts','layout');
    fs.mkdirSync(output,{recursive:true});
    for (const width of [390,768,1024,1300,1920]) {
      await page.setViewportSize({width,height:900});
      await page.goto('http://dashboard.test/');
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth),false,`Trang bị tràn ở ${width}px`);
      await page.screenshot({path:path.join(output,`overview-${width}.png`),fullPage:true});
      await page.locator('#tariff-open').click();
      await page.locator('#tariff-save').waitFor({state:'visible'});
      const result = await page.evaluate(() => {
        const panel = document.querySelector('#tariff-modal>div').getBoundingClientRect();
        const button = document.querySelector('#tariff-save').getBoundingClientRect();
        const hit = document.elementFromPoint(button.x+button.width/2,button.y+button.height/2);
        return {width:innerWidth,overflow:document.documentElement.scrollWidth>innerWidth,
          panelFits:panel.x>=0 && panel.right<=innerWidth,
          saveVisible:!!hit?.closest('#tariff-save')};
      });
      assert.equal(result.overflow,false,JSON.stringify(result));
      assert.ok(result.panelFits && result.saveVisible,JSON.stringify(result));
      await page.screenshot({path:path.join(output,`tariff-${width}.png`)});
      await page.locator('#tariff-price').fill('1.5');
      await page.locator('#tariff-save').click();
      assert.match(await page.locator('#tariff-result').innerText(),/không hợp lệ/);
      console.log(JSON.stringify(result));
    }
  } finally { await browser.close(); }
  console.log('Layout và validation biểu phí: PASS; HTTP/WS giả lập, Edge thật.');
})().catch(error=>{console.error(error);process.exitCode=1;});
