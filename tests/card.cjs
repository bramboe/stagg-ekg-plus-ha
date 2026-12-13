const { chromium } = require('playwright-core');
const assert = require('node:assert/strict');

(async () => {
  const browser = await chromium.launch({channel: 'chrome', headless: true});
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(3000);
    page.on('pageerror', err => {throw err;});
    await page.setContent('<style>body{font:16px system-ui;background:#eee}fellow-stagg-card{--primary-color:#03665c;--deep-orange-color:#a04316}</style><fellow-stagg-card/>');
    await page.addScriptTag({path:'custom_components/fellow_stagg/stagg-card.js'});
    await page.evaluate(() => {
      const card = document.querySelector('fellow-stagg-card');
      card.setConfig({entity:'climate.test'});
      window.commands = [];
      window.update = (state, attrs = {}) => {
        card.hass = {language:'nl', config:{unit_system:{temperature:'°C'}},
          callService:async (...args)=>window.commands.push(args),
          states:{'climate.test':{state,attributes:{
            current_temperature:66.5,temperature:92.5,hvac_action:'heating',
            stagg_eta:95,stagg_presets_c:{green_tea:80,pour_over_coffee:92.5},
            stagg_power_control:true,stagg_settings:true,stagg_wifi:'retrying',
            stagg_bluetooth:'connected',stagg_firmware:'1.2.26',connection:'Bluetooth',...attrs
          }}}};
      };
      window.update('heat');
    });
    const button = page.locator('button');
    assert.match(await page.locator('#eta').textContent(),/1:35/);
    await page.locator('summary').click();
    for (const width of [320,480,720]) {
      await page.setViewportSize({width,height:600});
      assert.equal(await page.evaluate(()=>document.body.scrollWidth <= innerWidth),true);
      if (width === 480 && process.env.CARD_PREVIEW) await page.locator('fellow-stagg-card').screenshot({path:process.env.CARD_PREVIEW});
    }
    await button.click();
    await page.evaluate(()=>window.update('off'));
    await page.selectOption('select','green_tea');
    assert.deepEqual(await page.evaluate(()=>window.commands.map(c=>c[1])),['turn_off','set_preset_mode']);
    await button.click();
    assert.equal(await page.evaluate(()=>window.commands.at(-1)[1]),'turn_on');
    for (const attrs of [{stagg_lifted:true},{stagg_no_water:true},{current_temperature:null},{stagg_power_control:false}]) {
      await page.evaluate(a=>window.update('off',a),attrs);
      assert(await button.isDisabled());
    }
    await page.evaluate(()=>window.update('heat',{stagg_hold:true,stagg_hold_minutes:15,stagg_hold_elapsed:5}));
    assert.equal(await page.locator('#status').textContent(),'Warmhouden');
    assert.equal(await page.locator("progress").getAttribute("value"),"5");
    await page.evaluate(()=>window.update('unavailable'));
    assert(await button.isDisabled());
    assert(await page.locator('select').isDisabled());
    console.log('Card checks passed');
  } finally {await browser.close();}
})();
