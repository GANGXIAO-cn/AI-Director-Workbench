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
  const folder=fs.mkdtempSync(path.join(os.tmpdir(),"adw-workflows-profiles-"));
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

    const query=async(name,args={})=>(await fetch(base+'/api/q/'+name+'?args='+encodeURIComponent(JSON.stringify(args)))).json();
    const [project]=await query("list_projects");
    const pid=project.id;
    const click=name=>page.getByRole("button",{name,exact:true}).click();
    const field=name=>page.getByLabel(name,{exact:true}).filter({visible:true});
    try {
      await page.goto(base+'/#/sys/settings');
      await page.getByRole("link",{name:"视频提示词模板",exact:true}).click();
      await page.getByRole("heading",{name:"视频提示词模板",exact:true}).waitFor();
      assert.equal(await field("模板所属项目").inputValue(),pid);
      assert.equal(await field("视频通道").count(),0);
      const chooseTemplate=name=>page.locator(".vt-item").filter({hasText:name}).click();
      const sections=["参考素材","本段画面","逐镜画面与声音","全段声音"];
      const values=async names=>Promise.all(names.map(name=>field(name).inputValue()));
      const verifyBuiltin=async(h3)=>{
        const markers=h3?["Define each <Subject N>","State the visible goal","Start each shot on a new line","Describe ambience and action-synced effects"]:
          ["Start one line per actual input","Establish the goal","Write one line per frozen window","Explain continuous ambience"];
        const general=await field("总写作要求").inputValue();
        const layout=await field("成稿结构").inputValue();
        assert(layout.startsWith(h3?"subject_definitions:":"Reference media:"));
        assert(layout.includes("{{visual_style}}") && !layout.includes("{{character_changes}}"));
        assert.equal(await field("角色状态行").count(),0);
        assert((await field("固定角色行").inputValue()).includes("{{character}}"));
        const parts=await values(sections);
        markers.forEach((m,i)=>{assert(parts[i].includes(m));assert(!general.includes(m));});
        assert.equal(await field("原生配乐").inputValue(),"off");
        assert.equal(await field("输出音轨").inputValue(),"inherit");
        assert.equal(await field("补充要求").inputValue(),"");
        assert.equal(await page.locator(".vt-example").count(),h3?1:0);
        if(h3){
          const detail=page.locator(".vt-example");
          assert.equal(await detail.getAttribute("open"),null);
          await detail.locator("summary").click();
          assert((await field("H3 六节格式示例").inputValue()).includes("non_diegetic_music:"));
          await detail.locator("summary").click();
        }
      };
      await chooseTemplate("H3 · 按原拍摄段");
      await verifyBuiltin(true);
      await chooseTemplate("HappyWan · 自然合写");
      await verifyBuiltin(false);
      const builtin=await field("总写作要求").inputValue();
      assert(builtin.includes("Reference media:"));
      assert.equal(await field("总写作要求").isEditable(),false);
      await click("复制模板");
      await field("模板名称").fill("连贯动作 23");
      await field("最长秒数").fill("23");
      await field("图片张数").fill("20");
      await field("视频段数").fill("0");
      await field("输出格式").selectOption("h3");
      assert((await field("总写作要求").inputValue()).includes("subject_definitions:"));
      await verifyBuiltin(true);
      await field("输出格式").selectOption("happywan");
      assert.equal(await field("总写作要求").inputValue(),builtin);
      await verifyBuiltin(false);
      await field("用途说明").fill("连续动作");
      await field("总写作要求").fill("Keep the approved poses and the eyeline.");
      await field("补充要求").fill("Match the lighting across cuts.");
      await field("承接图引用行").fill("{{label}}: Match shots {{shots}}.");
      await field("成稿结构").fill((await field("成稿结构").inputValue()).replace("{{story}}","Park. {{story}}"));
      await field("动作音效").selectOption("off");
      await click("素材用途");
      await click("开场与收尾");
      await click("镜头与时间");
      await click("对白优先");
      const fields=["最长秒数","图片张数","视频段数","用途说明","总写作要求","补充要求","动作音效",...sections];
      const before=await values(fields);
      assert((await values(sections)).every(s=>s.length>20));
      await field("输出格式").selectOption("h3");
      assert.deepEqual(await values(fields),before);
      await field("输出格式").selectOption("happywan");
      assert.deepEqual(await values(fields),before);
      assert((await field("成稿结构").inputValue()).includes("Park. {{story}}"));
      await click("保存模板");
      await page.getByText("已保存「连贯动作 23」",{exact:true}).waitFor();
      await page.reload();
      await chooseTemplate("连贯动作 23");
      assert.deepEqual(await values(fields),before);
      assert((await field("成稿结构").inputValue()).includes("Park. {{story}}"));
      assert.equal(await field("承接图引用行").inputValue(),"{{label}}: Match shots {{shots}}.");
      await field("用途说明").fill("连续动作，雨天");
      await click("保存模板");
      await page.getByText("已保存「连贯动作 23」",{exact:true}).waitFor();
      await click("新建模板");
      await verifyBuiltin(true);
      await field("模板名称").fill("短动作");
      await field("原生配乐").selectOption("on");
      await click("保存模板");
      await page.getByText("已保存「短动作」",{exact:true}).waitFor();
      const catalog=await query("video_profiles",{project_id:pid,templates_only:true});
      assert(!("channels" in catalog));
      assert.equal(catalog.profiles.length,4);
      assert.equal(catalog.profiles.find(p=>p.name==="短动作").nativeMusic,"on");
      assert.equal(catalog.profiles.find(p=>p.name==="短动作").h3Example,catalog.profiles[0].h3Example);
      assert(!catalog.profiles.find(p=>p.name==="连贯动作 23").h3Example);
      assert(catalog.profiles.slice(0,2).every(p=>p.nativeMusic==="off"));
      const custom=catalog.profiles.find(p=>p.name==="连贯动作 23");
      assert.equal(custom.description,"连续动作，雨天");
      assert.equal(custom.sections.shots,before[fields.indexOf("逐镜画面与声音")]);
      assert.equal(catalog.profiles.find(p=>p.id==="happywan").instructions,builtin);
      await page.goto(base+'/#/p/'+pid+'/preset');
      await click("改这个预设");
      const channel=field("视频通道"),template=field("视频提示词方案");
      assert.equal(await template.inputValue(),"h3");
      await channel.selectOption("fal");
      assert.equal(await template.inputValue(),"h3");
      await template.selectOption(custom.id);
      assert.equal(await channel.inputValue(),"fal");
      await channel.selectOption("h3");
      assert.equal(await template.inputValue(),custom.id);
      await page.getByText("每条最多 23 秒",{exact:false}).first().waitFor();
      await channel.selectOption("fal");
      assert.equal(await template.inputValue(),custom.id);
      await page.getByText("每条最多 23 秒",{exact:false}).first().waitFor();
      await click("保存修改");
      await page.getByText(/已保存「项目默认/).waitFor();
      await page.reload();
      await field("视频提示词方案").waitFor();
      assert.equal(await field("视频提示词方案").locator('option:checked').innerText(),"连贯动作 23");
      await page.goto(base+'/#/');await page.reload();
      await page.getByText("从一个想法开始",{exact:true}).first().click();
      await page.locator(".home-settings").click();
      await field("不生成视频").check();
      await field("视频通道").selectOption("none");
      assert.equal(await field("视频通道").inputValue(),"none");
      await field("视频提示词方案").selectOption("happywan");
      assert.equal(await field("视频通道").inputValue(),"none");
      await field("视频通道").selectOption("fal");
      await field("视频提示词方案").selectOption({label:"连贯动作 23"});
      await field("运行模式").selectOption("manual");
      await click("完成");
      await page.locator("textarea:visible").first().fill("雨里的一只小狗把一把伞送回便利店");
      await click("一句话开拍");
      await page.waitForURL(/#\/e\/[^/]+\/story/);
      const eid=page.url().split("/").at(-2);
      const e=await query("episode_view",{episode_id:eid});
      const spec=e.kickoff.spec;
      assert.equal(spec.videoProfile.nativeMusic,"off");
      assert.equal(spec.videoProfile.maxSeconds,23);
      assert.equal(spec.videoProfile.maxVideos,0);
      assert.equal(spec.videoProfile.language,"en");
      assert.equal(spec.videoProfile.instructions,custom.instructions);
      assert.deepEqual(spec.videoProfile.sections,custom.sections);
      assert.equal(spec.videoChannel,"fal");
      assert.equal(spec.skipVideoGeneration,true);
      const templatesUrl=base+'/#/sys/settings/video-templates?project='+pid;
      const getPresets=()=>query("project_presets",{project_id:pid});
      const original=await getPresets();
      const setDefault=async profile=>{
        await chooseTemplate(profile.name);
        const button=page.getByRole("button",{name:"设为默认",exact:true});
        assert.equal(await button.count(),1,"已保存的非默认模板应提供设为默认操作");
        const offset=writes.length;
        await button.click();
        await page.getByText("已将「"+profile.name+"」设为项目默认",{exact:true}).waitFor();
        assert.deepEqual(writes.slice(offset),["POST /api/cmd/update_preset"]);
        assert.equal(await button.count(),0);
        const updated=await getPresets();
        assert.deepEqual(updated.episodes,original.episodes);
        assert.deepEqual(updated.presets.find(p=>p.name==="default").values,
          {...original.presets.find(p=>p.name==="default").values,videoProfileId:profile.id});
      };
      await page.goto(templatesUrl);
      await setDefault(catalog.profiles.find(p=>p.id==="happywan"));
      await page.reload();
      assert.equal(await field("模板名称").inputValue(),"HappyWan · 自然合写");
      await page.locator('.vt-item[aria-pressed="true"]').getByText("项目默认",{exact:true}).waitFor();
      await page.goto(base+'/#/');
      await page.getByText("从一个想法开始",{exact:true}).first().click();
      await page.locator(".home-settings").click();
      assert.equal(await template.inputValue(),"happywan");
      assert.equal(await channel.inputValue(),"fal");
      await template.selectOption("h3");
      await click("完成");
      await page.goto(base+'/#/p/'+pid);
      await click("＋ 新增一集");
      await click("新增并去开工");
      assert.equal(await template.inputValue(),"happywan");
      assert.equal(await channel.inputValue(),"fal");
      await page.goto(templatesUrl);
      await setDefault(custom);
      await page.goto(base+'/#/p/'+pid);
      await page.locator('select[aria-label="视频提示词方案"]:visible option:checked').filter({hasText:custom.name}).waitFor({state:"attached"});
      assert.equal(await template.inputValue(),custom.id);
      assert.equal(await channel.inputValue(),"fal");
      console.log("PASS browser: project default, both kickoff forms, saved custom template, one write per change, channel and frozen episode unchanged");
      assert.deepEqual(faults,[]);
      assert(!writes.some(w=>/video\/|generate|soundtrack/.test(w)));
      console.log("PASS browser: independent templates, format round-trip, section insertion, edit, free channel selection, project preset, copy, reload, kickoff, frozen HappyWan 23s, zero video references, no automatic production");
    } catch(e) {
      console.log((await page.locator('body').innerText()).slice(-840),faults);
      throw e;
    }
  } finally {
    if(browser)await browser.close();
    if(server.exitCode===null){server.kill("SIGTERM");await once(server,"exit");}
  }
}
main().catch(e=>{console.error(e);process.exitCode=1;});
