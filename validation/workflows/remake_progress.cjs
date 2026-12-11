// Run against a built web bundle. Every browser request is fulfilled by this fixture.
const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium } = require("playwright");

async function main() {
  const dist = path.resolve(process.argv[2] || path.join(__dirname, "../../web/dist"));
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH, headless: true });
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(10000);
    const faults = [], writes = [];
    page.on("pageerror", err => faults.push(err.message));
    const segments = ["S01", "S02"].map((id, i) => ({
      id, order: i + 1, label: id, start: i * 5, end: i * 5 + 5, duration: 5,
    }));
    const base = { id: "fixture", title: "R14 测试拉片", projectName: "隔离项目", step: 1,
      video: { duration: 10, fps: 24, aspect: "9:16" }, cutAnalysis: { waveform: [], threshold: 0.12 },
      segments, models: {}, assets: [], videos: {}, prompts: {}, finecut: { captions: [] } };
    let progress = { status: "running", phase: "recognizing", label: "正在识别第 2/2 段 · 已完成 1 段",
      completed: 1, total: 2, startedAt: 100, updatedAt: 110,
      segments: [{ id: "S01", status: "done", startedAt: 100, finishedAt: 110, retries: 0 },
        { id: "S02", status: "running", startedAt: 110, retries: 0 }],
      history: [{ at: 100, label: "开始识别原片" }] };
    const detail = () => ({ ...base, analysisProgress: progress });
    const inRecognition = progress;
    let otherEpisodeRunning = false;
    let finishRequest, requestStarted;
    const receivedConfirm = new Promise(resolve => { requestStarted = resolve; });
    await page.route("**/*", async route => {
      const req = route.request(), url = new URL(req.url()), p = url.pathname;
      assert.equal(url.hostname, "workbench.invalid");
      if (!p.startsWith("/api/")) return route.fulfill({ path: path.join(dist, p === "/" ? "index.html" : p) });
      if (req.method() !== "GET") {
        writes.push(req.method() + " " + p);
        assert.equal(p, "/api/remake/sessions/fixture/segments/confirm");
        await new Promise(resolve => { finishRequest = resolve; requestStarted(); });
        return route.fulfill({ json: detail() });
      }
      if (p.endsWith("/media/source")) return route.fulfill({ status: 204 });
      let json = {};
      if (p === "/api/session") json = { token: "isolated" };
      if (p === "/api/remake/sessions/fixture") json = detail();
      if (p === "/api/remake/sessions/other") json = { ...base, id: "other", title: "另一集" };
      if (p === "/api/remake/sessions") json = { sessions: [
        { id: "fixture", title: base.title, running: progress.status === "running", runningLabel: progress.label,
          runningUpdatedAt: progress.updatedAt },
      ] };
      if (p === "/api/q/list_projects") json = [{ id: "p", name: "隔离项目", runningEpisodes: otherEpisodeRunning ? [
        { id: "e", display_code: "E57", title: "另一项任务", running: true, runningLabel: "影音生成中" },
      ] : [] }];
      if (p === "/api/q/attention_episodes" || p === "/api/video/accounts") json = [];
      return route.fulfill({ json });
    });

    const go = id => page.goto("http://workbench.invalid/#/remake/" + id);
    const dock = page.getByRole("region", { name: "运行中的任务" });
    const panel = page.getByRole("region", { name: "拉片过程跟踪" });
    const confirm = page.getByRole("button", { name: /确认分段，进入第 2 步/ });
    await go("other");
    await dock.getByRole("link", { name: /R14.*正在识别/ }).click();
    assert.equal(await dock.getByRole("link").count(), 1);
    assert.equal(await dock.locator("time").getAttribute("datetime"), new Date(progress.updatedAt * 1000).toISOString());
    await panel.getByText(progress.label, { exact: true }).waitFor();
    assert.ok(await confirm.isDisabled());
    await page.reload();
    await panel.getByText(progress.label, { exact: true }).waitFor();
    assert.ok(await confirm.isDisabled());
    assert.deepEqual(writes, []);
    otherEpisodeRunning = true;
    progress = { ...progress, phase: "planning", label: "2/2 段已识别 · 正在制定整集改编方案", completed: 2,
      updatedAt: 120, segments: progress.segments.map(s => ({ ...s, status: "done", finishedAt: s.finishedAt ?? 120 })) };
    await panel.getByText(progress.label, { exact: true }).waitFor();
    await dock.getByText(progress.label, { exact: true }).waitFor();
    await page.reload();
    await panel.getByText(progress.label, { exact: true }).waitFor();
    assert.ok(await confirm.isDisabled());
    progress = { ...progress, status: "failed", error: "整集改编未收到有效结果", label: "整集改编失败", updatedAt: 125 };
    await panel.getByText(progress.error, { exact: true }).waitFor();
    await dock.getByRole("link", { name: /R14/ }).waitFor({ state: "detached" });
    await dock.getByText("影音生成中").waitFor();
    assert.ok(await confirm.isEnabled());
    await confirm.click();
    await receivedConfirm;
    progress = { ...progress, status: "running", phase: "binding", label: "正在绑定素材", error: "", updatedAt: 130 };
    await panel.getByText(progress.label, { exact: true }).waitFor();
    await dock.getByText(progress.label, { exact: true }).waitFor();
    base.step = 2;
    progress = { ...progress, status: "completed", phase: "ready", label: "素材卡已就绪", updatedAt: 140,
      history: [...progress.history, { at: 140, label: "已进入第 2 步" }] };
    finishRequest();
    await page.getByRole("button", { name: /确认素材，进入第 3 步/ }).waitFor();
    await panel.getByText(progress.label, { exact: true }).waitFor();
    await panel.locator("summary").click();
    await panel.getByText("已进入第 2 步").waitFor();
    await dock.getByRole("link", { name: /R14/ }).waitFor({ state: "detached" });
    await dock.getByText("影音生成中").waitFor();
    await page.reload();
    await panel.getByText(progress.label, { exact: true }).waitFor();
    // Finish a run after its submitting page was lost; it must hand off via GET alone.
    const completed = progress;
    base.step = 1;
    progress = inRecognition;
    await page.reload();
    await panel.getByText(progress.label, { exact: true }).waitFor();
    base.step = 2;
    progress = completed;
    await page.getByRole("button", { name: /确认素材，进入第 3 步/ }).waitFor();
    await page.getByRole("navigation", { name: "拉片 5 步流程" }).getByRole("button", { name: /智能影片分隔/ }).click();
    await confirm.waitFor();
    const refreshedStepOne = page.waitForResponse(r => new URL(r.url()).pathname === "/api/remake/sessions/fixture");
    await refreshedStepOne;
    assert.ok(await confirm.isVisible(), "viewing the previous step stays under the director's control");
    assert.deepEqual(writes, ["POST /api/remake/sessions/fixture/segments/confirm"]);
    assert.deepEqual(faults, []);
    console.log("PASS live segment, planning, reload, error, retry, ready, preserved history, and independent floating task");
  } finally { await browser.close(); }
}

main().catch(err => { console.error(err); process.exitCode = 1; });
