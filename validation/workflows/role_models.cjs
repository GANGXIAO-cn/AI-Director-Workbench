const assert = require('node:assert/strict');
const {chromium} = require('playwright');

async function main() {
  const base = 'http://127.0.0.1:' + process.env.ADW_TEST_PORT;
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH, headless:true});
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(10000);
    const errors = [];
    page.on('pageerror', e=>errors.push(e.message));
    const query = async name=>(await page.request.get(base+'/api/q/'+name)).json();
    const [project] = await query('list_projects');
    const eid = project.recent[0].id;
    const [api] = await query('api_providers');
    const value = JSON.stringify(['api:'+api.id,'selected-chat']);
    const other = JSON.stringify(['api:'+api.id,'other-chat']);
    const visit = hash=>page.goto(base+'/#/'+hash);
    async function enable(checked) {
      await visit('sys/settings/providers');
      const details = page.locator('.provider-card details').first();
      await details.locator('summary').click();
      const box = details.getByLabel('selected-chat',{exact:true});
      if (await box.isChecked() !== checked) {
        const [response]=await Promise.all([page.waitForResponse(r=>r.url().endsWith('/cmd/set_role_model_enabled')),box.click()]);
        assert.equal(response.status(),200,await response.text());
      }
    }
    async function options(label,enabled) {
      const pick = page.getByLabel(label+'型号',{exact:true});
      await pick.waitFor();
      await pick.locator('optgroup').first().waitFor({state:'attached'});
      const values=await pick.locator('option').evaluateAll(opts=>opts.map(opt=>opt.value));
      assert.equal(values.includes(value),enabled,label);
      assert.ok(!values.includes(other),label);
      return pick;
    }
    await enable(true);
    const medium=page.getByRole('group',{name:'selected-chat',exact:true}).getByLabel('medium',{exact:true});
    if (!await medium.isChecked()) {
      const [response]=await Promise.all([page.waitForResponse(r=>r.url().endsWith('/cmd/label_provider_model')),medium.click()]);
      assert.equal(response.status(),200,await response.text());
    }
    await page.reload();
    await medium.waitFor();
    assert.ok(await medium.isChecked());
    const native = page.locator('section.card').filter({has:page.getByRole('heading',{name:'Codex · 本机',exact:true})});
    await native.locator('summary').click();
    await native.getByRole('textbox').fill('fixture-local');
    const add = native.getByRole('button',{name:'启用型号 fixture-local',exact:true});
    if (await add.count()) {
      const [response] = await Promise.all([page.waitForResponse(r=>r.url().endsWith('/cmd/set_role_model_enabled')),add.click()]);
      assert.equal(response.status(),200);
    }
    await visit('sys/settings/executors');
    const writer=await options('起草',true);
    assert.ok((await writer.locator('option').allTextContents()).includes('Codex · fixture-local'));
    await writer.selectOption(value);
    const strength=page.getByLabel('起草推理强度');
    assert.deepEqual(await strength.locator('option').allTextContents(),['默认强度','medium']);
    await strength.selectOption('medium');
    await page.getByRole('button',{name:/设为默认/}).click();
    await page.getByRole('button',{name:'已设为默认'}).waitFor();
    assert.equal((await query('executor_defaults')).create.model,'selected-chat');
    assert.equal((await query('executor_defaults')).create.effort,'medium');
    for (const stage of ['story','package','finecut']) {
      await visit('e/'+eid+'/'+stage);
      await page.locator('.model-trigger').filter({has:page.getByText('专家',{exact:true})}).click();
      const expert=await options('专家',true);
      const response=page.waitForResponse(r=>r.url().endsWith('/cmd/save_episode_expert'));
      await expert.selectOption(value);
      assert.equal((await response).status(),200);
      const effort=page.getByLabel('专家推理强度');
      assert.deepEqual(await effort.locator('option').allTextContents(),['默认强度','medium']);
    }
    await enable(false);
    const token=(await (await page.request.get(base+'/api/session')).json()).token;
    const rejected=await page.request.post(base+'/api/cmd/save_episode_expert',{headers:{'x-adw-token':token},
      data:{episode_id:eid,provider:'api:'+api.id,model:'selected-chat'}});
    assert.equal(rejected.ok(),false);
    assert.match((await rejected.json()).error,/未在「我的模型服务」启用/);
    await visit('p/'+project.id+'/free');
    await page.locator('.free-tools summary').first().click();
    await options('本次执行器',false);
    await visit('sys/settings/executors');
    await options('起草',false);
    assert.equal((await query('executor_defaults')).create.model,'selected-chat');
    assert.deepEqual(errors,[]);
    console.log('Verified model settings, defaults, story, video, fine cut and free chat.');
  } finally {await browser.close();}
}
main().catch(error=>{console.error(error);process.exitCode=1;});
