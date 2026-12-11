const assert = require("node:assert/strict");
const { chromium } = require("playwright");

(async () => {
  const base = "http://127.0.0.1:" + process.env.ADW_TEST_PORT;
  const browser = await chromium.launch({headless:true, executablePath:process.env.CHROME_PATH});
  try {
    const page = await browser.newPage({viewport:{width:1440,height:940}});
    page.setDefaultTimeout(9000);
    const query = async (name,args={}) => (await page.request.get(base+"/api/q/"+name,{params:{args:JSON.stringify(args)}})).json();
    assert.match((await query("storage_status")).dataDir,/\/adw-workflows-[^/]+\/data$/);
    const [project] = await query("list_projects");
    const eid = project.recent[0].id;
    const sheet = () => query("asset_worksheet",{episode_id:eid});
    const before = await sheet();
    assert.equal(before.rows[0].adopted_version_id,null);
    const [candidate] = before.rows[0].candidates;
    const writes = [];
    page.on("request",r=>{if(r.url().includes("/api/cmd/")) writes.push(r.url().split("/").at(-1));});
    await page.goto(base+"/#/e/"+eid+"/worksheet");
    const panel = page.getByRole("region",{name:"制作依据"});
    await panel.getByText(/制作提醒 · 1 条 · 待核对 3 项/).waitFor();
    assert.equal(await panel.getByText("待看图",{exact:true}).count(),3);
    assert.equal(await panel.locator("input,button,select,textarea").count(),0);
    // App records one project visit on each cold page load, never a production command.
    assert.deepEqual(writes,["visit_project"]);
    await page.locator('[data-need="bell"]').getByRole("button",{name:"采用",exact:true}).click();
    await page.getByRole("alert").filter({hasText:"固定孔偏左"}).waitFor();
    for (const reload of [false,true]) {
      if (reload) await page.reload();
      await panel.getByText(/制作提醒 · 1 条 · 待核对 1 项/).waitFor();
      const item = text => panel.getByRole("listitem").filter({hasText:text});
      await item("底座与木门贴合").getByText("实图已核验",{exact:true}).waitFor();
      await item("静态图可否说明按动").getByText("有限制，可采用",{exact:true}).waitFor();
      assert.match(await item("静态图可否说明按动").innerText(),/看不到按动.*保留正面图/s);
      await item("检查固定孔").getByText("发现画面问题",{exact:true}).waitFor();
      assert.match(await item("检查固定孔").innerText(),/底座左侧.*固定孔偏左/);
      assert.match(await item("底座与木门贴合").innerText(),/导演已采用/);
      const image = item("底座与木门贴合").getByRole("link",{name:"门铃 第1版"});
      const asset = (await query("episode_assets",{episode_id:eid})).find(a=>a.id===candidate);
      assert.equal(await image.getAttribute("href"),"/api/blob/"+asset.sha256);
      assert.equal(await item("底座与木门贴合").getByRole("link",{name:/07 素材生成/}).getAttribute("href"),
        "#/e/"+eid+"/asset_design?v="+before.versionId);
      assert.equal(await panel.getByText("实图已核验",{exact:true}).count(),1);
      assert.equal(await panel.getByText("已完成",{exact:true}).count(),0);
      assert.equal((await sheet()).rows[0].adopted_version_id,candidate);
      assert.equal((await sheet()).versionId,before.versionId);
      assert.deepEqual(writes,["visit_project","adopt_asset_needs",...(reload ? ["visit_project"] : [])]);
    }
    const row = page.locator('[data-need="bell"]');
    await row.getByRole("button",{name:"用本集上传原图作商品基准"}).click();
    await row.locator("label").filter({hasText:"门铃上传原图"}).getByRole("checkbox").check();
    await row.getByRole("button",{name:/确认登记为商品外观基准/}).click();
    await page.getByRole("alert").filter({hasText:"原图螺丝松动"}).waitFor();
    await panel.getByText("上传图里底座贴合。",{exact:true}).waitFor();
    const source = (await query("episode_assets",{episode_id:eid})).find(a=>a.name==="门铃上传原图");
    assert.equal((await sheet()).rows[0].adopted_version_id,source.id);
    assert.equal(await panel.getByText("底座与木门贴合。",{exact:true}).count(),0);
    await page.goto(base+"/#/e/"+eid+"/asset_design?v="+before.versionId);
    await page.getByRole("button",{name:"成果文档",exact:true}).click();
    await page.getByRole("button",{name:"本步用了什么",exact:true}).click();
    await panel.getByText("安排按铃动作",{exact:true}).waitFor();
    assert.equal(await panel.getByRole("listitem").count(),4);
    assert.deepEqual(writes,["visit_project","adopt_asset_needs","visit_project","use_uploaded_product"]);
    assert.deepEqual(await query("episode_batches",{episode_id:eid}),[]);
    console.log("PASS 一条提醒的三项图片判断与一项分镜要求分别显示，重开保留原图，无额外命令");
  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
