// Two real tabs on one simulated 07 failure. No changes to model settings or approvals.
const assert = require("node:assert/strict");
const {chromium} = require("playwright");
(async()=>{
  const base = "http://127.0.0.1:" + process.env.ADW_TEST_PORT;
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true});
  try {
    const context = await browser.newContext({viewport:{width:1440,height:960}});
    const pages = await Promise.all([context.newPage(),context.newPage()]);
    const query = async (name,args={})=>{
      const res = await context.request.get(base+"/api/q/"+name,{params:{args:JSON.stringify(args)}});
      assert.ok(res.ok(), await res.text());
      return res.json();
    };
    assert.match((await query("storage_status")).dataDir,/adw-workflows-/);
    const [p] = await query("list_projects");
    const eid = p.recent[0].id;
    const current = async()=>query("continuous_view",{episode_id:eid});
    const inventory = async()=>(await query("episode_view",{episode_id:eid})).artifacts.find(a=>a.stage==="asset_design");
    const start = await current();
    assert.equal(start.run.state,"failed");
    const slot = x=>[x.execution.provider,x.execution.requested_model];
    const button = page=>page.getByRole("button",{name:"从已有稿件恢复",exact:true}).first();
    const faults=[], writes=[];
    context.on("request",r=>{if (r.method()==="POST" && r.url().includes("/api/cmd/")) writes.push(r.url().split("/").pop());});
    let originalRequest;
    const accepted = async page=>{
      const response = page.waitForResponse(r=>r.url().endsWith("/api/cmd/resume_continuous"));
      await button(page).click();
      const res=await response;
      assert.ok(res.ok(),await res.text());
      originalRequest ??= res.request();
      return res.request().postDataJSON();
    };
    await Promise.all(pages.map(async page=>{
      page.setDefaultTimeout(8000);
      page.on("pageerror",e=>faults.push(e.message));
      await page.goto(base+"/#/e/"+eid+"/asset_design");
      await page.getByText(/可直接沿用原模型和通道/).first().waitFor();
      await button(page).waitFor();
    }));
    const requests=await Promise.all(pages.map(accepted));
    assert.equal(requests[0].expected_run_id,start.execution.id);
    assert.equal(requests[0].command_id,requests[1].command_id);
    const again = await current();
    assert.equal(again.run.state,"failed");
    assert.notEqual(again.execution.id,start.execution.id);
    assert.deepEqual(slot(again),slot(start));
    assert.equal((await inventory()).versions.length,0);
    const stale=await context.request.fetch(originalRequest,{data:{...requests[1],command_id:requests[1].command_id+"-delayed"}});
    assert.ok(stale.ok(),await stale.text());
    assert.equal((await current()).execution.id,again.execution.id);
    await pages[0].reload();
    const fresh = await accepted(pages[0]);
    assert.equal(fresh.expected_run_id,again.execution.id);
    const final = await current(), art = await inventory();
    assert.deepEqual(slot(final),slot(start));
    assert.equal(art.versions.length,1);
    assert.equal(art.adopted_version_id,null);
    const runs=art.tasks.flatMap(t=>t.runs).filter(r=>[start.execution.id,again.execution.id,final.execution.id].includes(r.id));
    assert.equal(runs.length,3);
    assert.deepEqual(art.versions[0].content.assets.slice(9,11).map(a=>a.imageText[0].sceneId),["S09","S03"]);
    assert.equal((await query("episode_batches",{episode_id:eid})).length,0);
    assert.deepEqual(faults,[]);
    assert.ok(!writes.some(w=>/save_.*(model|executor)|create_task|retry_run|execute_batch|prepare_asset_batch/.test(w)));
    console.log("PASS 07 两页同时恢复仅续一次，旧请求迟到不续下一单，再次失败继续沿用原模型，18 张卡合成一稿，无改配置、采用或出图");
  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
