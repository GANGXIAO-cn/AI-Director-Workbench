// Same isolated workflow service and fake providers as the other page checks.
const assert = require("node:assert/strict");
const {chromium} = require("playwright");
(async () => {
  const base = "http://127.0.0.1:" + process.env.ADW_TEST_PORT;
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true});
  try {
    const page = await browser.newPage({viewport:{width:1440,height:960}});
    page.setDefaultTimeout(9000);
    const query = async (name,args={}) => {
      const result = await page.request.get(base+"/api/q/"+name,{params:{args:JSON.stringify(args)}});
      assert.ok(result.ok(),await result.text());
      return result.json();
    };
    assert.match((await query("storage_status")).dataDir,/adw-workflows-/);
    const [p] = await query("list_projects");
    const eid = p.recent[0].id;
    const inventory = async () => (await query("episode_view",{episode_id:eid})).artifacts.find(a=>a.stage==="asset_design");
    const previous = (await inventory()).versions.at(-1);
    const writes = [], faults = [];
    page.on("pageerror", e=>faults.push(e.message));
    page.on("request", req=>{
      if(req.method()==="POST" && /\/(create_task|retry_run|resume_continuous|execute_batch|prepare_asset_batch)$/.test(req.url())) {
        writes.push(req.url().split("/").pop());
      }
    });
    const button = name=>page.getByRole("button",{name,exact:true});
    await page.goto(base+"/#/e/"+eid+"/asset_design?v="+previous.id);
    await button("成果文档").click();
    const panel = page.locator(".asset-errors:visible");
    await panel.getByText(/灯座 等待 off/).waitFor();
    assert.match(await panel.innerText(),/实收 4 张，已检查 4 张/);
    assert.equal(writes.length,0);
    const submitting=page.waitForResponse(r=>r.url().endsWith("/api/cmd/create_task"));
    await button("让创作助手修正并生成新稿").click();
    const response=await submitting;
    assert.ok(response.ok(),await response.text());
    const rid=(await response.json()).runId;
    let current;
    for (let n=0;n<40;n++) {
      current=await inventory();
      if (current.versions.length===2) break;
      await page.waitForTimeout(150);
    }
    assert.equal(current.versions.length,2);
    assert.equal(current.adopted_version_id,null);
    const latest=current.versions.at(-1);
    assert.deepEqual(latest.content.assets.map(a=>a.imageText?.[0]?.sceneId),["S09","S03",undefined,undefined]);
    assert.deepEqual(latest.content.assets.slice(2),previous.content.assets.slice(2));
    await page.goto(base+"/#/e/"+eid+"/asset_design?v="+latest.id);
    await button("过关清单").click();
    const modal=page.locator(".modal:visible");
    await modal.getByText("查看收稿与补正明细",{exact:true}).click();
    await modal.getByText(/第 2 份回稿 · 本次检查通过/).waitFor();
    assert.match(await modal.innerText(),/已发出下一次补正/);
    await button("关闭清单").click();
    await button("执行日志").click();
    const summary=modal.getByText("查看补正次数",{exact:true}).first();
    await summary.click();
    await modal.getByText(/自动补正已用 1 \/ 2 次/).first().waitFor();
    assert.doesNotMatch(await modal.innerText(),/WARM|猫垫|保留原件/);
    assert.deepEqual((await query("run_checks",{run_id:rid})).groups[0].rows.map(r=>r.count),[1,0]);
    assert.deepEqual(writes,["create_task"]);
    assert.deepEqual(faults,[]);
    assert.equal((await query("episode_batches",{episode_id:eid})).length,0);
    console.log("PASS 07 手动补正、等待上游、合并一版、只读检查明细与脱敏日志，无额外请求或出图");
  } finally {await browser.close();}
})().catch(err=>{console.error(err);process.exitCode=1;});
