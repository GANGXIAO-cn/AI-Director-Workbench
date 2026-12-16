// Standalone Playwright acceptance, using only an isolated service and fake providers.
const { chromium } = require("playwright");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const assert = require("node:assert/strict");
const path = require("node:path");
const os = require("node:os");
const net = require("node:net");
const fs = require("node:fs");

const fixture = `
import os
from pathlib import Path
import uvicorn
from helpers import Env
from workbench.app import create_app
from workbench.executors.fake import directed
env=Env(Path(os.environ['ADW_WORKFLOW_FIXTURE_DIR']))
wb=env.wb
case=env.full_episode(segments={'G01':[5000]},through_plan=True,
    spec_overrides=dict(videoProfileId='happywan',videoChannel='fal',skipVideoGeneration=True))
pid,eid=case['pid'],case['eid']
wb.update_preset(pid,dict(aspectRatio='1:1',videoProfileId='happywan',videoChannel='h3'),'square',copy_as='方形短片')
env.codex.script=[lambda r:directed(r,'codex')]
job=wb.create_task(eid,'prompts','按段整理',prompt_images=False,executor={'create':{'provider':'codex'}})
env.drain(job['runId'])
assert env.art(eid,'prompts')['versions']
env.image(pid,eid,'车站雨棚','scene',rgb=(63,126,189))
uvicorn.run(create_app(wb,inline_worker=True),host='127.0.0.1',port=int(os.environ['ADW_TEST_PORT']),log_level='warning')
`;

async function main(){
  const root=path.resolve(__dirname,"../..");
  const folder=fs.mkdtempSync(path.join(os.tmpdir(),"adw-workflows-kickoff-independent-"));
  const probe=net.createServer().listen(0,"127.0.0.1");
  await once(probe,"listening");
  const port=probe.address().port;
  await new Promise(resolve=>probe.close(resolve));
  const base="http://127.0.0.1:"+port;
  const server=spawn("python3",["-B","-c",fixture],{cwd:root,stdio:"inherit",env:{...process.env,
    PYTHONPATH:["server","server/tests"].join(path.delimiter),ADW_TEST_PORT:String(port),ADW_WORKFLOW_FIXTURE_DIR:folder,
    ADW_DATA_DIR:path.join(folder,"data"),ADW_ENV_FILE:path.join(folder,"data",".env"),FAL_KEY:"",RUNNINGHUB_API_KEY:""}});
  let browser,page;
  const faults=[],writes=[];
  try {
    const query=async(name,args={})=>{
      const response=await fetch(base+"/api/q/"+name+"?args="+encodeURIComponent(JSON.stringify(args)));
      assert(response.ok,await response.clone().text());return response.json();
    };
    for(let i=0;i<200;i++){
      if(server.exitCode!==null)throw Error("Fake service exited");
      if((await fetch(base+"/api/session").catch(()=>null))?.ok)break;
      await new Promise(r=>setTimeout(r,100));
    }
    assert.equal(fs.realpathSync((await query("storage_status")).dataDir),fs.realpathSync(path.join(folder,"data")));
    const [project]=await query("list_projects");
    const overview=()=>query("project_overview",{project_id:project.id});
    const before=await overview();
    const oldId=before.episodes[0].id;
    const oldSpec=(await query("episode_view",{episode_id:oldId})).kickoff.spec;
    browser=await chromium.launch({headless:true,executablePath:process.env.CHROME_PATH||undefined});
    page=await browser.newPage({viewport:{width:1440,height:960}});
    page.setDefaultTimeout(10000);
    page.on("pageerror",e=>faults.push(e.message));
    await page.route("**/*",route=>{
      const req=route.request(),url=new URL(req.url());
      if(url.origin!==base){faults.push("external request");return route.abort();}
      if(req.method()!=="GET")writes.push(url.pathname);
      return route.continue();
    });
    const button=name=>page.getByRole("button",{name,exact:true}).filter({visible:true});
    const field=name=>page.getByLabel(name,{exact:true}).filter({visible:true});
    const expand=()=>button("调整完整开工设置…").click();
    const channel=field("视频通道"),profile=field("视频提示词方案"),skip=field("不生成视频");
    await page.goto(base);
    await page.locator(".bigbox textarea:visible").fill("一只小狗带着伞找主人");
    await page.locator(".home-settings:visible").click();
    assert.equal(await field("运行模式").inputValue(),"expert");
    await channel.selectOption("fal");
    assert.equal(await profile.inputValue(),"h3");
    await field("画幅").selectOption("2:3");
    await page.getByText(/不支持本集画幅 2:3/).first().waitFor();
    assert(await button("一句话开拍").isDisabled());
    await expand();
    await page.getByText(/不支持本集画幅 2:3/).first().waitFor();
    assert(await button("开工，进入专家模式").isDisabled());
    assert.equal(await field("本集画幅覆盖").inputValue(),"2:3");
    assert.equal(await channel.inputValue(),"fal");
    await skip.check();
    await channel.selectOption("none");
    await page.getByText("本集只交付图文包",{exact:true}).waitFor();
    assert(await button("开工，进入专家模式").isEnabled());
    await button("取消").click();
    await page.locator(".home-settings:visible").click();
    assert.equal(await skip.isChecked(),false);
    assert.equal(await channel.inputValue(),"fal");
    await expand();
    await field("本集使用的规格预设").selectOption("方形短片");
    await field("本集画幅覆盖").selectOption("");
    assert.equal(await channel.inputValue(),"h3");
    assert.equal(await profile.inputValue(),"happywan");
    await skip.check();
    await channel.selectOption("none");
    await button("手工").click();
    await button("保留设置并返回").click();
    assert.equal(await field("运行模式").inputValue(),"manual");
    assert.equal(await skip.isChecked(),true);
    assert.equal(await channel.inputValue(),"none");
    assert.equal(await profile.inputValue(),"happywan");
    assert.equal(await field("画幅").inputValue(),"");
    await expand();
    assert.equal(await field("本集使用的规格预设").inputValue(),"方形短片");
    assert.equal(await channel.inputValue(),"none");
    assert.equal(await profile.inputValue(),"happywan");
    assert(await button("开工并开始创作").isVisible());
    await button("保留设置并返回").click();
    await button("完成").click();
    assert.equal((await overview()).episodes.length,before.episodes.length);
    await button("一句话开拍").click();
    await page.waitForURL(/#\/e\/[^/]+\/story/);
    const eid=page.url().split("/").at(-2);
    const spec=(await query("episode_view",{episode_id:eid})).kickoff.spec;
    assert.equal(spec.skipVideoGeneration,true);
    assert.equal(spec.videoChannel,"none");
    assert.equal(spec.videoProfileId,"happywan");
    assert.equal(spec.aspectRatio,"1:1");
    assert.equal((await overview()).episodes.length,before.episodes.length+1);
    assert.deepEqual((await overview()).project.spec_preset,before.project.spec_preset);
    assert.equal(writes.filter(w=>w.endsWith("/start_episode")).length,1);
    assert(!writes.some(w=>/start_continuous|quick_start|video\/|generate|soundtrack/.test(w)));
    await page.goto(base+"/#/e/"+oldId+"/prompts");
    await button("成果文档").click();
    const image=field("添加图片参考");
    const option=image.locator("option").filter({hasText:"车站雨棚"});
    await option.waitFor({state:"attached"});
    const id=await option.getAttribute("value");
    await image.selectOption(id);
    const purpose=field("图片参考用途（英文）");
    assert.equal(await purpose.inputValue(),"");
    assert(await button("添加到本段").isDisabled());
    assert(!writes.some(w=>w.endsWith("/edit_prompt_reference")));
    const use="Use only the roof shape in shot 1.";
    await purpose.fill(use);
    const saved=page.waitForResponse(r=>r.url().endsWith("/cmd/edit_prompt_reference"));
    await button("添加到本段").click();
    const result=await saved;
    assert(result.ok(),await result.text());
    const version=(await result.json()).versionId;
    const view=await query("episode_view",{episode_id:oldId});
    assert.deepEqual(view.kickoff.spec,oldSpec);
    const item=view.artifacts.find(a=>a.stage==="prompts").versions.find(v=>v.id===version).content.segments.G01;
    assert.equal(item.refs.find(r=>r.assetVersionId===id).role,use);
    assert(item.txt.includes(use)&&!item.txt.includes("车站雨棚"));
    assert.equal(writes.filter(w=>w.endsWith("/edit_prompt_reference")).length,1);
    assert.deepEqual(faults,[]);
    console.log("PASS independent kickoff: expert/manual, incompatible ratio, explicit return and cancel, preset and template, channel-free text-only episode, Chinese image with English purpose");
  } catch(error){
    if(page)console.error((await page.locator("body").innerText()).slice(-1150),faults,writes);
    throw error;
  } finally {
    if(browser)await browser.close();
    if(server.exitCode===null){server.kill("SIGTERM");await once(server,"exit");}
  }
}
main().catch(e=>{console.error(e);process.exitCode=1;});
