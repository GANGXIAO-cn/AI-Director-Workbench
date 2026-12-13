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
    await button("生成选题").click();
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
    assert.equal(await evidence.locator("p").filter({hasText:"故事证据1"}).count(), 2);
    await page.locator("details.sp-panel").getByText("平台限流", { exact: false }).waitFor();
    await page.getByText("倾向局面失控（0.25）",{exact:false}).first().waitFor();
    if (screenshots) await page.locator("details.sp-panel").screenshot({path:screenshots+"/选题依据.png"});
    await page.getByText("作品结论（8 部）", {exact:true}).click();
    await page.getByText("作品 W001", {exact:true}).click();
    await page.getByText("Facebook · 首日 · 首日对照示例", {exact:true}).first().waitFor();
    await evidence.getByText("YouTube · 第七日 · 七日对照示例", {exact:true}).waitFor();
    await page.getByRole("article").filter({ hasText: "错拿的钥匙 1" }).waitFor();
    const firstIdea = page.getByRole("article").filter({ hasText: "错拿的钥匙 1" });
    await firstIdea.getByText("运营反馈 · 本题借鉴了什么").waitFor();
    await firstIdea.getByText("借鉴旧作的错位目标，改成两人交换线索。").waitFor();
    await firstIdea.getByText("查看原始依据", {exact:false}).click();
    await firstIdea.getByText("YouTube · 第七日 · 七日对照示例").waitFor();
    for (const section of [evidence, firstIdea]) {
      await section.getByText("Instagram · 首日 · 平台权重 93.75/100（仅播放）", {exact:true}).first().waitFor();
      await section.getByText("多平台综合 · 首日 · 综合权重 81.25/100（2 个平台平均）", {exact:true}).first().waitFor();
    }
    await firstIdea.getByText("方向权重 · Facebook · 第七日 · 局面失控 / 主动改造 · 倾向主动改造（-0.5）").waitFor();
    await page.getByRole("article").filter({hasText:"错拿的钥匙 2"}).getByText("运营反馈 · 本题未采用").waitFor();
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
