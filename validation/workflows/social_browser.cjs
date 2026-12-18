const assert = require("node:assert/strict");
const { chromium } = require("playwright");
const { port, pid, sid, delivery, digest, eid } = JSON.parse(process.argv[2]);
const base = "http://127.0.0.1:" + port;
(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH, headless: true });
  const page = await browser.newPage({ viewport: { width: 1300, height: 900 } });
  page.setDefaultTimeout(8500);
  const errors = [];
  const downloads = [];
  page.on("download", (item) => downloads.push(item));
  const download = async (trigger) => {
    const [file] = await Promise.all([page.waitForEvent("download"), trigger.click()]);
    assert.equal(await file.failure(), null);
    assert.match(file.suggestedFilename(), /发布包-\w{8}\.zip$/);
    const bytes = await require("node:fs/promises").readFile(await file.path());
    assert.equal(bytes.readUInt32LE(0), 0x04034b50);
    return { name: file.suggestedFilename(), bytes };
  };
  page.on("pageerror", (e) => errors.push(e.message));
  await page.route("**/*", (route) =>
    new URL(route.request().url()).origin === base ? route.continue() : route.abort(),
  );
  const button = (name) => page.getByRole("button", { name, exact: true });
  try {
    const checkProject = async () => (await page.request.get(base + "/api/social/projects/" + pid)).json();
    await page.goto(base + "/#/remake/" + sid);
    await button("导出发布包").click();
    await button("绑定并下载 ZIP").waitFor();
    await button("取消").click();
    assert.equal((await checkProject()).bound, false);
    await page.goto(base + "/#/e/" + eid + "/finecut?delivery=" + delivery);
    const exportButton = button("导出发布包");
    await exportButton.waitFor();
    const screenshots = process.env.ADW_SP_SCREENSHOTS;
    if (screenshots)
      await page
        .locator('section[aria-label="历史剪辑"]')
        .screenshot({ path: screenshots + "/交片入口.png" });
    await exportButton.click();
    await button("绑定并下载 ZIP").waitFor();
    if (screenshots)
      await page
        .locator(".modal")
        .filter({ has: button("绑定并下载 ZIP") })
        .screenshot({ path: screenshots + "/首次导出.png" });
    await button("取消").click();
    assert.equal((await checkProject()).bound, false);
    await exportButton.click();
    await page
      .getByLabel("通用封面")
      .setInputFiles({ name: "bad.jpg", mimeType: "image/jpeg", buffer: Buffer.from("bad") });
    await button("绑定并下载 ZIP").click();
    await page.getByText("图片损坏", { exact: false }).waitFor();
    assert.equal((await checkProject()).bound, false);
    await button("移除封面").click();
    const output = page.waitForResponse((r) => r.url() === base + "/api/social/export");
    assert.equal(downloads.length,0);
    const initial = await download(button("绑定并下载 ZIP"));
    await page.locator(".sp-export code").waitFor();
    const pkg = await (await output).json();
    assert.equal(pkg.manifest.video.sha256, digest);
    assert.equal(initial.name, pkg.filename);
    assert.equal(pkg.folder, undefined);
    if (screenshots) await page.locator(".sp-export").screenshot({path:screenshots+"/下载发布包.png"});
    assert.deepEqual(await download(page.getByRole("link",{name:"重新下载"})), initial);
    assert.equal((await checkProject()).authorized, false);
    await button("关闭").click();
    await exportButton.click();
    assert.deepEqual(await download(button("下载 ZIP 发布包")), initial);
    await page.locator(".sp-export code").waitFor();
    assert.equal(await page.locator(".sp-export code").innerText(), pkg.filename);
    await button("关闭").click();
    await page.goto(base + "/#/p/" + pid);
    await page.getByText("读取授权与历史关联", { exact: true }).click();
    await page.getByLabel("项目只读授权").fill("sp2_" + "a".repeat(43));
    await button("保存授权").click();
    await button("稍后").click();
    await button("稍后").waitFor({ state: "hidden" });
    await page.reload();
    await button("同步运营反馈").click();
    await page.getByText("已更新", { exact: true }).waitFor();
    const reminder=page.locator(".epcard-body").getByText("已发布",{exact:true}).first();
    await reminder.waitFor();
    assert.equal(await reminder.evaluate(el=>el.classList.contains("blue")),true);
    await reminder.hover();
    assert.match(await reminder.evaluate(el=>getComputedStyle(el,"::after").content),/重复发布前请留意/);
    await page.getByText("可用建议第 1 版", {exact:false}).waitFor();
    await button("同步运营反馈").click();
    await page.getByText("已检查，无新版", { exact: true }).waitFor();
    assert.doesNotMatch(await page.locator('section[aria-label="运营反馈"]').innerText(),/账号尾号|首发主视频|查看作品数据|发布目标|原始指标/);
    await page.getByText("延迟 · 平台限流", { exact: false }).first().waitFor();
    if (screenshots)
      await page.locator("section[aria-label=运营反馈]").screenshot({ path: screenshots + "/运营反馈.png" });
    await page.goto(base + "/#/p/" + pid + "/topics");
    await button("生成选题").waitFor();
    assert.equal(await page.getByLabel("目标平台").count(), 0);
    const request = page.waitForRequest((r) => r.url().endsWith("/cmd/start_topic_research"));
    const toggle=page.getByLabel("联网参考美国热点",{exact:true});
    assert.equal(await toggle.isChecked(),true);
    await toggle.uncheck();
    await button("生成选题").click();
    assert.equal((await request).postDataJSON().online,false);
    assert.equal((await request).postDataJSON().direction,"");
    assert.equal("platform" in (await request).postDataJSON(), false);
    await page.getByText("本轮参考依据", { exact: false }).click();
    const evidence = page.locator("details.sp-panel");
    await evidence.getByText("整个项目", { exact: false }).waitFor();
    await evidence.getByText("单片表现（0–100 分）", {exact:true}).waitFor();
    await evidence.getByText("创意方向权重（−1 到 +1）", {exact:true}).waitFor();
    await evidence.getByText("倾向主动改造（-0.5）", {exact:false}).waitFor();
    await evidence.getByText("中性（0）", {exact:false}).first().waitFor();
    for (const site of ["多平台综合", "Facebook", "Instagram"]) {
      const siteRows = evidence.locator(".sp-group strong").filter({hasText:site});
      await siteRows.filter({hasText:"首日"}).waitFor();
      assert.equal(await siteRows.count(), site === "Facebook" ? 2 : 1);
    }
    assert.equal(await evidence.locator("p").filter({hasText:"故事证据1"}).count(), 0);
    await page.locator("details.sp-panel").getByText("平台限流", { exact: false }).waitFor();
    await page.getByText("倾向局面失控（0.25）",{exact:false}).first().waitFor();
    if (screenshots) await page.locator("details.sp-panel").screenshot({path:screenshots+"/选题依据.png"});
    await page.getByText("作品结论（8 部）", {exact:true}).click();
    await page.getByText("作品 W001", {exact:true}).click();
    await page.getByText("Facebook · 首日 · 权重 70/100", {exact:true}).first().waitFor();
    await evidence.getByText("YouTube · 第七日 · 权重 50/100（无同组对照）", {exact:true}).waitFor();
    await page.getByRole("article").filter({ hasText: "错拿的钥匙 1" }).waitFor();
    const firstIdea = page.getByRole("article").filter({ hasText: "错拿的钥匙 1" });
    await firstIdea.getByText("运营反馈 · 本题借鉴了什么").waitFor();
    await firstIdea.getByText("借鉴旧作的错位目标，改成两人交换线索。").waitFor();
    assert.equal(await firstIdea.locator(".research-evidence").evaluate(el=>el.open),false);
    await firstIdea.getByText("1 部作品 · 1 条方向 · 2 条记录 · 第 1 版",{exact:false}).waitFor();
    await firstIdea.getByText("查看原始依据", {exact:false}).click();
    await firstIdea.getByText("YouTube · 第七日 · 权重 50/100（无同组对照）").waitFor();
    for (const text of ["Instagram · 首日 · 权重 93.75/100","多平台综合 · 首日 · 权重 81.25/100"]) {
      await evidence.getByText(text,{exact:true}).waitFor();
      assert.equal(await firstIdea.getByText(text,{exact:true}).count(),0);
    }
    await firstIdea.getByText("方向权重 · Facebook · 第七日 · 局面失控 / 主动改造 · 倾向主动改造（-0.5）").waitFor();
    await page.getByRole("article").filter({hasText:"错拿的钥匙 2"}).getByText("运营反馈 · 本题未采用").waitFor();
    const collapsed=page.locator(".research-reason").first();
    assert.equal(await collapsed.evaluate(n=>n.open),false);
    const summary=collapsed.locator("summary");
    assert.equal(await summary.evaluate(n=>getComputedStyle(n).whiteSpace),"nowrap");
    await summary.click();
    assert.ok(await collapsed.evaluate(n=>n.open && n.textContent.includes("本题探索新场景。".repeat(16))));
    await summary.click();
    const missing = page.getByRole("article").filter({hasText:"错拿的钥匙 3"});
    await missing.getByText("权重说明缺失",{exact:true}).waitFor();
    let saves=0, regenerations=0, dialogs=0;
    page.on("request",r=>{
      if(r.url().endsWith("/cmd/accept_research_topic")) saves++;
      if(r.url().endsWith("/cmd/start_topic_research")) regenerations++;
    });
    page.on("dialog",async d=>{dialogs++;await d.dismiss()});
    await missing.getByRole("button",{name:"保存到选题池",exact:true}).click();
    await missing.getByText("已保存到选题池",{exact:false}).waitFor();
    await page.reload();
    await page.locator(".topic-history select").selectOption({index:1});
    await missing.getByText("权重说明缺失",{exact:true}).waitFor();
    await missing.getByText("已保存到选题池",{exact:false}).waitFor();
    assert.deepEqual([saves,regenerations,dialogs],[1,0,0]);
    console.log("PASS 自主选题、理由展开、缺说明直接入池和刷新");
    const savedCode=await missing.locator(".research-save .ok").innerText();
    const code=savedCode.split(" · ").pop();
    await page.getByPlaceholder("搜索编号、标题或故事内容").fill(code);
    const savedCard=page.locator(".topics-grid > .card").filter({has:page.locator(".topic-code",{hasText:code})});
    await savedCard.getByRole("button",{name:"用这个题开一集"}).click();
    await button("选题 · "+code).click();
    await button("让 AI 想选题").click();
    await page.locator(".pop").getByLabel("历史研究").selectOption({index:1});
    const pick=page.locator(".pop .research-result").filter({hasText:"错拿的钥匙 2"});
    await pick.getByLabel("选题编号").fill("验收选用");
    await pick.getByRole("button",{name:"保存并选用",exact:true}).click();
    await page.locator(".picked-topic").filter({hasText:"验收选用"}).waitFor();
    assert.deepEqual([saves,regenerations,dialogs],[2,0,0]);
    console.log("PASS 同轮另一个候选一次保存并选用");
    await page.goto(base + "/#/p/" + pid + "/topics");
    await button("生成选题").waitFor();
    // Render saved research states with browser-only fixtures. Never contact a search provider.
    await page.route("**/api/q/topic_researches?*",async route=>{
      const response=await route.fetch();
      const data=await response.json();
      data.selection={provider:"antigravity",model:"gemini-4-neon-high",effort:null};
      const run=data.runs[0];
      const work=run.candidates[0].feedbackUse.sources.find(r=>r.group==="works");
      const many=[5,6,2].flatMap((count,i)=>Array.from({length:count},(_,j)=>({
        ...work,work_uid:run.feedback.works[i].work_uid,scope:["facebook","youtube","instagram"][j%3],
        window:j<3?"D1":"latest",weight:i*10+j,state:"scored"
      })));
      const long="保留拆招，改用门框。".repeat(30);
      const direction=run.candidates[0].feedbackUse.sources.find(r=>r.group==="directions");
      const directionRefs=run.feedback.directions.slice(0,4).map(d=>({...direction,...d}));
      const allRefs=[many.slice(0,4).concat(directionRefs),many,many.slice(0,5).concat(many.slice(5,8))];
      data.runs.push({...run,id:"grouped",text:"同一作品多平台",search:{state:"empty",
        durationSeconds:103,events:["q1","q2","q3","q4"],queries:["public home activities"],
        counts:{returned:6,verified:0,merged:0,rejected:6,trimmed:0,ignoredLinks:0,multiSource:6,reasons:{missingDate:6}}},
        candidates:run.candidates.map((c,i)=>({...c,notes:{...c.notes,feedback:"used"},
          feedbackUse:{reason:i===1?long:"看破以后用另一招反制。",sources:allRefs[i]}}))});
      data.runs.push({...run,id:"supplement",text:"分次带入热点",search:{state:"expired",
        items:[{id:"H1",url:"https://example.org/day",source:"示例",title:"市集"}],
        counts:{returned:2,verified:1,merged:1,rejected:0,trimmed:0,ignoredLinks:0,multiSource:0,reasons:{}}},
        candidates:run.candidates.slice(0,2).map((c,i)=>({...c,eligibleHotspots:i?[]:["H1"],
          receivedHotspots:i?[]:["H1"],hotspotUse:i?undefined:{sources:["H1"],reason:"限时收摊"}}))});
      data.runs.unshift({...run,id:"fake-google",text:"独立展示",search:{state:"google",google:{
        text:"独立搜索结果",links:[{title:"来源示例",url:"https://example.org/mock"}],
        suggestions:'<a target="_blank" href="https://example.org/search">搜索建议示例</a>'}}},
        {...run,id:"fake-legacy",text:"历史",feedback:{schema_version:"legacy",version:9,platform:"project"},
         candidates:[{...run.candidates[0],feedbackUse:undefined,legacyCitations:[{work:"W001"},{external:3}]}]});
      await route.fulfill({response,json:data});
    });
    await page.reload();
    const history=page.locator(".topic-history select");
    await history.selectOption("grouped");
    await page.getByText("缺报道日期 6 条",{exact:false}).waitFor();
    await page.getByText("查询详情 · 103 秒").click();
    await page.getByText("多来源 6 条",{exact:false}).waitFor();
    const groups=page.locator(".research-evidence");
    await groups.nth(2).waitFor();
    assert.equal(await groups.count(),3);
    const grouped=groups.nth(1);
    for (const width of [540,1300]) {
      await page.setViewportSize({width,height:900});
      for (const i of [0,2]) {
        const other=groups.nth(i);
        await other.getByText("8 条记录",{exact:false}).click();
        assert.equal(await other.locator(".sp-group p").count(),8);
        assert.equal(await other.locator(".sp-group strong").count(),i===0?1:2);
        await other.locator("summary").click();
      }
      await grouped.getByText("3 部作品 · 13 条记录",{exact:false}).click();
      assert.equal(await grouped.locator(".sp-group").count(),3);
      assert.equal(await grouped.locator(".sp-group p").count(),13);
      assert.ok(await grouped.evaluate(node=>node.scrollWidth<=node.clientWidth+1));
      await grouped.locator("summary").click();
      await page.locator(".research-long summary").click();
      assert.equal(await page.locator(".research-long p").innerText(),"保留拆招，改用门框。".repeat(30));
      await page.locator(".research-long summary").click();
    }
    await history.selectOption("supplement");
    await page.getByText("核验通过 1 件 · 带入构思 1 件 · 1 张卡借鉴",{exact:false}).waitFor();
    await page.getByText("第 2 张 · 收到 0 件，1 件已过期",{exact:true}).waitFor();
    console.log("PASS 540/1300 分组依据、筛选原因、补卡热点变化");
    await history.selectOption("fake-google");
    assert.equal(await toggle.isEnabled(),true);
    assert.equal(await toggle.isChecked(),true);
    await toggle.uncheck();
    assert.equal(await toggle.isChecked(),false);
    await page.getByText("独立搜索结果",{exact:true}).waitFor();
    assert.equal(await page.getByRole("link",{name:"来源示例"}).getAttribute("href"),"https://example.org/mock");
    await page.frameLocator('iframe[title="Google 搜索建议"]').getByText("搜索建议示例").waitFor();
    await history.selectOption("fake-legacy");
    await page.getByText("历史运营说明已隐藏").waitFor();
    await page.getByText("曾参考作品 W001",{exact:false}).waitFor();
    await page.getByText("参考 X3 已不再提供。").waitFor();
    assert.equal(await page.getByText("独立搜索结果").count(),0);
    await page.goto(base + "/#/remake/" + sid);
    await button("导出发布包").click();
    await page.getByLabel("Facebook 视频类型").selectOption("video");
    const remake = page.waitForResponse((r) => r.url() === base + "/api/social/export");
    const adapted = await download(button("下载 ZIP 发布包"));
    assert.notEqual(adapted.name,initial.name);
    assert.equal(downloads.length,4);
    assert.deepEqual((await (await remake).json()).manifest.platforms.facebook, { kind: "video" });
    await page.locator(".sp-export code").waitFor();
    const { token } = await (await page.request.get(base + "/api/session")).json();
    const res = await page.request.post(base + "/api/social/export", {
      headers: { "x-adw-token": token },
      multipart: { mode: "episode", key: delivery, selected: digest },
    });
    assert.equal(res.status(), 200, await res.text());
    assert.equal((await res.json()).manifest.video.sha256, digest);
    assert.deepEqual(errors, []);
    console.log(
      "PASS binding, read grant, reminder, V2 version, research evidence, remake and episode exports",
    );
  } catch (e) {
    console.error(errors, (await page.locator("body").innerText()).slice(0, 900));
    throw e;
  } finally {
    await browser.close();
  }
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
