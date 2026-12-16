/* Run after the web build. Only a fresh fake Workbench can receive these credentials. */
const { chromium } = require("playwright");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const { strict: assert } = require("node:assert");
const path = require("node:path");
const os = require("node:os");
const net = require("node:net");
const fs = require("node:fs");
async function main(){
  const folder=fs.mkdtempSync(path.join(os.tmpdir(),"adw-workflows-video-"));
  const probe=net.createServer().listen(0,"127.0.0.1");
  await once(probe,"listening");
  const port=probe.address().port;
  await new Promise(resolve=>probe.close(resolve));
  const base="http://127.0.0.1:"+port;
  const server=spawn("python3",[path.join(__dirname,"serve.py")],{stdio:"inherit",env:{...process.env,
    ADW_TEST_PORT:String(port),ADW_WORKFLOW_FIXTURE_DIR:folder,ADW_TEST_EMPTY_PROJECT:"1",
    ADW_ENV_FILE:path.join(folder,"data",".env"),FAL_KEY:"",RUNNINGHUB_API_KEY:""}});
  let browser;
  try {
    for (let i=0;i<150;i++) {
      if (server.exitCode!==null) throw Error("isolated server failed");
      const r=await fetch(base+"/api/q/storage_status?args=%7B%7D").catch(()=>null);
      if(r?.ok) {
        const dir=(await r.json()).dataDir;
        assert.equal(fs.realpathSync(dir),fs.realpathSync(path.join(folder,"data")));break;
      }
      await new Promise(r=>setTimeout(r,100));
      if(i===149) throw Error("isolated server did not start");
    }
    browser=await chromium.launch({headless:true,executablePath:process.env.CHROME_PATH||undefined});
    const page=await browser.newPage({viewport:{width:1440,height:960}});
    page.setDefaultTimeout(7000);
    const faults=[], writes=[];
    page.on("pageerror",e=>faults.push(e.message));
    await page.route("**/*",async route=>{
      const req=route.request(),url=new URL(req.url());
      if(url.origin!==base){faults.push("external request");return route.abort();}
      if(req.method()!=="GET") writes.push(req.method()+" "+url.pathname);
      return route.continue();
    });
    const go=sub=>page.goto(base+"/#/sys/settings/"+sub);
    const tab=name=>page.getByRole("tab",{name,exact:true});
    const field=name=>page.getByLabel(name,{exact:true});
    const click=name=>page.getByRole("button",{name,exact:true}).click();
    const optionField=name=>page.locator("label.rh-field").filter({has:page.getByText(name,{exact:true})}).locator("select");
    const noChannelLimits=async()=>{
      for(const label of ["每条最长秒数","图片上限","参考视频上限","参考音频上限","参考素材总数上限"])
        assert.equal(await page.getByText(label,{exact:true}).count(),0,label);
      assert.equal(await optionField("默认清晰度").count(),1);
      assert.equal(await optionField("默认输出音轨").count(),1);
    };
    const save=async()=>{
      await noChannelLimits();
      const response=page.waitForResponse(r=>r.url().endsWith("/api/video/channels")&&r.request().method()==="PUT");
      await click("保存视频连接");
      const r=await response;
      const sent=r.request().postDataJSON();
      for(const key of ["maxSeconds","maxImages","maxVideos","maxAudios","maxTotal"])
        assert(!(key in sent),key);
      assert.equal(r.status(),200);assert(!/simulated-secret/.test(await r.text()));
      await page.getByText("视频连接已保存",{exact:true}).waitFor();
      await page.waitForFunction(()=>document.querySelector('input[type=password]')?.value==="");
    };
    await go("workflows");
    await tab("在线工作流").waitFor();
    assert.equal(await tab("在线工作流").getAttribute("aria-selected"),"true");
    await go("runninghub");
    await page.getByText("新增 RunningHub Key",{exact:true}).waitFor();
    await page.getByRole("link",{name:"视频与配乐通道"}).click();
    await tab("fal.ai").click();
    await field("账号别名").fill("模拟账号");
    await field("API Key").fill("simulated-secret-A");
    await field("账号并发数").fill("3");
    await optionField("默认清晰度").selectOption("720p");
    await optionField("默认输出音轨").selectOption("false");
    await save();
    await click("设为默认视频通道");
    await page.getByText("当前默认",{exact:true}).waitFor();
    await page.reload();await tab("fal.ai").click();
    assert.equal(await field("账号别名").inputValue(),"模拟账号");
    assert.equal(await field("账号并发数").inputValue(),"3");
    assert.equal(await optionField("默认清晰度").inputValue(),"720p");
    assert.equal(await optionField("默认输出音轨").inputValue(),"false");
    assert.equal(await field("API Key").inputValue(),"");
    await click("新增连接");
    await field("连接名称").fill("隔离接口");await field("账号别名").fill("模拟乙");
    await field("API Key").fill("simulated-secret-B");
    await field("队列服务地址").fill("https://local-queue.invalid");
    await field("素材上传服务地址").fill("https://local-upload.invalid");
    await field("模型标识").fill("example/video/reference");
    await save();
    await field("连接名称").fill("隔离接口二");await save();
    await click("设为默认视频通道");
    await page.getByText("当前默认",{exact:true}).waitFor();
    await page.reload();await tab("自定义 API").click();
    await noChannelLimits();
    assert.equal(await field("连接名称").inputValue(),"隔离接口二");
    assert.equal(await field("模型标识").inputValue(),"example/video/reference");
    assert.equal(await field("API Key").inputValue(),"");
    await tab("RunningHub").click();await click("设为默认视频通道");
    await page.getByText("当前默认",{exact:true}).waitFor();
    assert.deepEqual(faults,[]);
    assert(writes.every(w=>/^PUT \/api\/video\/channels(\/[a-z0-9-]+\/default)?$/.test(w)));
    assert.equal(writes.length,6);
    console.log("PASS video channels, saved, edited, reloaded, no generation, no external requests");
  } finally {
    if(browser)await browser.close();
    if(server.exitCode===null){server.kill("SIGTERM");await once(server,"exit");}
  }
}
main().catch(e=>{console.error(e);process.exitCode=1;});
