const assert = require("node:assert/strict");
const {chromium} = require("playwright");

async function main() {
  const base="http://127.0.0.1:"+process.env.ADW_TEST_PORT;
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true});
  try {
    const page=await browser.newPage();
    const errors=[];page.on("pageerror",e=>errors.push(e.message));
    const query=async(name,args={})=>{
      const res=await page.request.get(base+"/api/q/"+name,{params:{args:JSON.stringify(args)}});
      assert.ok(res.ok(),await res.text());return res.json();
    };
    assert.match((await query("storage_status")).dataDir,/\/adw-workflows-[^/]+\/data$/);
    const [project]=await query("list_projects"),pid=project.id;
    const topics=()=>query("topics",{project_id:pid});
    const before=await topics(), episodeCount=(await query("project_view",{project_id:pid})).episodes.length;
    await page.goto(base+"/#/p/"+pid+"/topics");
    const button=name=>page.getByRole("button",{name,exact:true});
    await page.getByLabel("你想拍什么？（选填）").fill("做两个长篇选题，每条4分钟，关于夜班交接");
    await page.getByLabel("选题数量").selectOption("5");
    await button("生成选题").click();
    const card=page.getByRole("article").filter({hasText:"交班的编号"});
    await card.getByText("交班的编号",{exact:true}).waitFor();
    await card.getByText("长篇 · 4 分钟",{exact:true}).waitFor();
    assert.equal((await topics()).length,before.length);
    await page.setViewportSize({width:2560,height:1318});
    const results=page.locator(".topic-research-run article");
    assert.equal(await results.count(),5);
    const layout=await results.evaluateAll(rows=>rows.map(row=>{
      const {x,y,width,height}=row.getBoundingClientRect();
      return {x,y,width,height,available:row.closest(".topic-research-run").clientWidth};
    }));
    for (const [i,rect] of layout.entries()) {
      assert.ok(Math.abs(rect.width-rect.available)<1,"每个选题应独占一行");
      if (i) assert.ok(rect.y>=layout[i-1].y+layout[i-1].height);
    }
    const historyRoute="**/api/q/topic_researches*";
    const story=[
      "末班车开走前，站务员发现交班簿里少了一张签收单。他翻开抽屉，里面摞着一排按站名编号的旧信封，最上面那个还沾着新鲜的雨水。",
      "他循着水迹找到候车室，一位穿雨衣的乘客正把信封折成纸船，沿着窗台上的水流放出去。他刚追到窗边，风就把船吹进了站台的缝隙。",
      "接班人赶来递给他一根细长的检票钳。两人趴在地上，盯着纸船从一块砖下漂向另一块砖。广播响起时，钳子终于夹住了船头。",
      "纸船展开，背面写着一排歪歪扭扭的字。那是孩子留下的谢信。两个人面面相觑，翻过交班簿才发现，签收单一直贴在透明的封底上。"
    ].join("\n\n");
    await page.route(historyRoute,async route=>{
      const response=await route.fetch();
      const data=await response.json();
      const run=data.runs[0];
      run.candidates=[{...run.candidates[1],title:"末班车的纸船",premise:story,
        motivation:"站务员想在末班车离开前找回签收单，免得刚来接班的同事替自己担责。",
        mechanism:"从交班簿里缺失的签收单，到乘客折出的纸船，水迹把两位站务员引到了同一个误会里。最后揭晓纸船上的谢信，签收单却一直贴在封底。",
        difference:"旧题关注归还钥匙，这次围绕交班前的误会，用一张纸船串起两个人的行动。"}];
      await route.fulfill({response,json:data});
    });
    await page.reload();
    await page.getByLabel("历史研究").selectOption({index:1});
    await results.getByText("末班车的纸船",{exact:true}).waitFor();
    assert.equal(await results.count(),1);
    assert.equal(await results.locator(".research-story p").textContent(),story);
    for (const width of [2560,1440,1280,1000,720,540]) {
      await page.setViewportSize({width,height:1000});
      const view=await results.evaluate(el=>{
        const rect=node=>{const {x,y,width,right,bottom}=node.getBoundingClientRect();return {x,y,width,right,bottom};};
        return {
          card:rect(el),area:rect(el.closest(".topic-research-run")),
          sections:[...el.querySelectorAll(".research-columns > section")].map(rect),
          overflow:[el,...el.querySelectorAll(".research-columns, section, p, .research-save, .row")].some(n=>n.scrollWidth>n.clientWidth+1)
        };
      });
      assert.ok(Math.abs(view.card.width-view.area.width)<1);
      assert.equal(view.overflow,false,"选题内容或操作溢出，窗口宽度 "+width);
      const [storyBox,analysis,decision]=view.sections;
      if(view.card.width>=860) {
        assert.equal(storyBox.y,analysis.y);
        assert.equal(storyBox.y,decision.y);
        assert.ok(storyBox.right<=analysis.x+1 && analysis.right<=decision.x+1);
        for(const [i,fraction] of [0.5,0.3,0.2].entries())
          assert.ok(Math.abs(view.sections[i].width/view.card.width-fraction)<0.01);
      } else if(view.card.width>=560) {
        assert.ok(storyBox.right<=analysis.x+1 && analysis.bottom<=decision.y+1);
      } else assert.ok(storyBox.bottom<=analysis.y+1 && analysis.bottom<=decision.y+1);
      if(width===1440 && process.env.ADW_TOPIC_PREVIEW)
        await results.screenshot({path:process.env.ADW_TOPIC_PREVIEW});
      console.log(width,"可用宽度",view.area.width,"选题宽度",view.card.width,"各区宽度",view.sections.map(s=>Math.round(s.width)));
    }
    await page.unroute(historyRoute);
    await page.setViewportSize({width:1280,height:800});
    await page.reload();
    await page.getByLabel("历史研究").selectOption({index:1});
    await card.getByLabel("选题编号").fill("原01");
    await card.getByRole("button",{name:"保存到选题池"}).click();
    await page.getByText("该编号已被选题使用，请换一个编号").waitFor();
    await card.getByLabel("选题编号").fill("研02");
    await card.getByRole("button",{name:"保存到选题池"}).click();
    await card.getByText("已保存到选题池 · 研02").waitFor();
    await page.reload();
    await page.getByLabel("历史研究").selectOption({index:1});
    await card.getByText("已保存到选题池 · 研02").waitFor();
    const pool=await topics(),added=pool.find(c=>c.code==="研02");
    assert.equal(pool.length,before.length+1);assert.equal(added.status,"候选");
    assert.equal(added.premise,"站务员按交班单的编号寻找第二联。");assert.equal(added.episode_id,null);
    assert.equal((await query("project_view",{project_id:pid})).episodes.length,episodeCount);
    const study=(await query("topic_researches",{project_id:pid})).runs[0];
    assert.equal(study.candidates.length,5);assert.equal(study.candidates[0].savedCode,null);
    const token=(await (await page.request.get(base+"/api/session")).json()).token;
    const repeat=await page.request.post(base+"/api/cmd/accept_research_topic",{headers:{"x-adw-token":token},
      data:{project_id:pid,turn_id:study.id,index:1,code:"研02"}});
    assert.equal((await repeat.json()).topicId,added.id);
    await page.getByText("对比两个选题").click();
    await page.getByLabel("第一张选题卡").selectOption(before.find(t=>t.code==="原01").id);
    await page.getByLabel("第二张选题卡").selectOption(added.id);
    const compare=page.locator(".modal").filter({has:page.getByLabel("第二张选题卡")});
    await compare.getByText("长篇 · 4 分钟",{exact:true}).waitFor();
    await compare.getByRole("button",{name:"关闭",exact:true}).click();
    await page.getByPlaceholder("搜索编号、标题或故事内容").fill("研02");
    const saved=page.locator(".topics-grid > .card").filter({has:page.locator(".topic-code",{hasText:"研02"})});
    await saved.getByText("长篇 · 4 分钟",{exact:true}).waitFor();
    await saved.getByRole("button",{name:"用这个题开一集"}).click();
    await page.locator(".picked-topic").filter({hasText:"长篇 · 4 分钟"}).waitFor();
    await button("选题 · 研02").click();
    await button("让 AI 想选题").click();
    const history=page.locator(".pop").getByLabel("历史研究");
    await history.selectOption({index:1});
    const next=page.locator(".pop .research-result").filter({hasText:"提前交班"});
    await next.getByLabel("选题编号").fill("研03");
    assert.ok(await next.locator(".research-save .row").evaluate(el=>el.scrollWidth<=el.clientWidth+1));
    await next.getByRole("button",{name:"保存并选用",exact:true}).click();
    await page.locator(".picked-topic").filter({hasText:"研03"}).filter({hasText:"提前交班"}).waitFor();
    assert.equal((await topics()).length,before.length+2);
    assert.equal((await query("project_view",{project_id:pid})).episodes.length,episodeCount);
    assert.deepEqual(errors,[]);
    console.log("PASS 研究卡、历史、入池、对比与选用保留原定篇幅和时长");
  } finally {await browser.close();}
}
main().catch(err=>{console.error(err);process.exitCode=1;});
