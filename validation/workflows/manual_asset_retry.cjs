// Mount the actual 07 worksheet and progress controls. No requests leave this fixture.
const assert = require("node:assert/strict");
const path = require("node:path");
const {chromium} = require("playwright");
const esbuild = require("../../web/node_modules/esbuild");
const bundle = esbuild.buildSync({
  stdin:{resolveDir:path.resolve(__dirname,"../../web/src"),loader:"tsx",contents:`
    import {createRoot} from "react-dom/client";
    import {ContinuousStatus} from "./Continuous";
    import {AssetWorksheet} from "./AssetWorksheet";
    const images=[{key:"chair",title:"裁判高椅",requestId:"chair-order"},{key:"bucket",title:"空塑料球桶",requestId:"bucket-order"}];
    const state=location.pathname==="/failed"?"failed":"waiting_external";
    const run={id:"continuous",state,reason:"等待图片",cursor:{stage:"assets",phase:"images",blocks:[]}};
    const reload=()=>{};
    const ctx={eid:"episode",assets:[],batches:[],reload,view:{episode:{project_id:"project"},artifacts:[],skippedStages:{stress:true}},
        assetRetries:{episodeId:"episode",continuousId:run.id,images}};
    createRoot(document.getElementById("root")).render(<>
      <ContinuousStatus reload={reload} error={null} data={{episodeId:ctx.eid,run,assetRetries:images}}/>
      <AssetWorksheet ctx={ctx} space={null}/>
    </>);
  `},jsx:"automatic",bundle:true,write:false,platform:"browser",loader:{".css":"empty"},
  define:{"process.env.NODE_ENV":'"production"'}
}).outputFiles[0].text;

async function main(){
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true});
  try {
    const page=await browser.newPage();
    page.setDefaultTimeout(5000);
    const faults=[], writes=[], dialogs=[];
    page.on("pageerror",err=>faults.push(err.message));
    const rows=["chair","bucket","ball"].map((key,i)=>({
      id:key,need_key:key,title:["裁判高椅","空塑料球桶","已采用网球"][i],description:"测试",
      kind:"prop",scene_ids:[],image_prompt:"测试",candidates:[],missing:[],decision:"generate",
      request:i===2?null:{state:"unknown",batchId:key},adopted_version_id:i===2?"adopted":null,
    }));
    await page.route("**/*",async route=>{
      const req=route.request(), url=new URL(req.url()), p=url.pathname;
      if(url.hostname!=="workbench.invalid"){faults.push("unexpected network");return route.abort();}
      if(p==="/"||p==="/failed")return route.fulfill({contentType:"text/html",body:'<meta charset="utf-8"><div id="root"></div><script src="/ui.js"></script>'});
      if(p==="/ui.js")return route.fulfill({contentType:"application/javascript",body:bundle});
      if(p==="/api/session")return route.fulfill({json:{token:"fixture"}});
      if(req.method()!=="GET"){writes.push([p,req.postDataJSON()]);return route.fulfill({json:{accepted:true}});}
      const data={asset_worksheet:{versionId:"design",rows},stress_worklist:{blockers:[]},image_providers:{},
        production_note_status:{notes:[],decisions:[]},episode_image_channel:{},library:[],production_supplements:[]};
      return route.fulfill({json:data[p.split("/").at(-1)]??{}});
    });
    let accept=false;
    page.on("dialog",async d=>{dialogs.push(d.message());await (accept?d.accept():d.dismiss());});
    const single=page.locator('[data-need="chair"]').getByText("仅补发此图");
    for (const [i,area] of ["card","panel-all","panel-one","sheet-all"].entries()){
      await page.goto("http://workbench.invalid/"+(i%2?"failed":""));
      await single.waitFor();
      assert.equal(await page.locator('[data-need="ball"]').getByText("仅补发此图").count(),0);
      const panel=page.locator(".continuous-status");
      if(!i){
        await single.click();
        assert.equal(writes.length,0);
        assert.ok(dialogs[0].includes("重复计费") && !dialogs[0].includes("空塑料球桶"));
        accept=true;
      }
      const button=area==="card"?single:area==="panel-one"?panel.getByText("仅补发此图").last():
        (area==="sheet-all"?page.locator(".asset-worksheet"):panel).getByText(/补发全部未返回图片/);
      await Promise.all([page.waitForResponse(r=>r.url().endsWith("/cmd/resume_continuous")),button.click()]);
      assert.equal(writes.length,i+1);
      const [url,body]=writes[i];
      assert.equal(url,"/api/cmd/resume_continuous");
      assert.equal(body.continuous_id,"continuous");
      assert.deepEqual(body.retry_asset_requests,area==="card"?["chair-order"]:area==="panel-one"?["bucket-order"]:["chair-order","bucket-order"]);
      assert.ok(dialogs.at(-1).includes("重复计费")&&!dialogs.at(-1).includes("已采用网球"));
      if(area.endsWith("all"))assert.ok(dialogs.at(-1).includes("裁判高椅")&&dialogs.at(-1).includes("空塑料球桶"));
    }
    assert.deepEqual(faults,[]);
    console.log("07 单张、批量、取消、计费提示、等待与失败状态通过，4 次确认，4 次模拟提交。");
  } finally {await browser.close();}
}
main().catch(e=>{console.error(e);process.exitCode=1;});
