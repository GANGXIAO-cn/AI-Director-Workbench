// Render the actual workbench controls in memory. All requests terminate in the fixture.
const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium } = require("playwright");
const esbuild = require("../../web/node_modules/esbuild");

const bundle = esbuild.buildSync({
  stdin: {
    resolveDir: path.resolve(__dirname, "../../web/src"), loader: "tsx",
    contents: `
      import {createRoot} from "react-dom/client";
      import {FilmStatusScope,SharedFilmProgress,VideoProduction} from "./VideoProduction";
      import RemakeWorkspace from "./RemakeWorkspace";
      createRoot(document.getElementById("root")).render(location.pathname === "/remake"
        ? <RemakeWorkspace id="fixture"/>
        : <FilmStatusScope delivery="d"><SharedFilmProgress/>
          <VideoProduction episode="fixture" delivery="d" automatic full/>
          </FilmStatusScope>);
    `,
  },
  jsx: "automatic", bundle: true, write: false, platform: "browser", loader: { ".css": "empty" },
  define: { "process.env.NODE_ENV": '"production"' },
}).outputFiles[0].text;

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH, headless: true });
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(5000);
    const faults = [], writes = [];
    page.on("pageerror", err => faults.push(err.message));
    const jobs = [
      { segment: "A", state: "需处理", canResubmitVideo: true, error: "付费积分不足（821）" },
      { segment: "B", state: "需处理", canRetryPreparation: true, error: "承接改稿未完成" },
      { segment: "C", state: "已超时" },
      { segment: "D", state: "已取消", canResubmitVideo: true },
      { segment: "E", state: "需处理", canResubmitVideo: true, parameterRejected: true, round: 1 },
      { segment: "F", state: "需处理", canRetryExpert: true },
      { segment: "G", state: "已采用" },
    ].map(j => ({ deps: [], round: 0, account: "原账号", bindings: [], error: "", retryToken: "old-" + j.segment, ...j }));
    const status = { paused: true, ended: false, jobs, accounts: [] };
    const segments = ["S01", "S02"].map((id, i) => ({
      id, order: i + 1, label: id, start: i * 5, end: i * 5 + 5, duration: 5,
    }));
    const remake = { id: "fixture", title: "隔离拉片", projectName: "测试", step: 4,
      video: { duration: 10, fps: 24, aspect: "9:16" }, cutAnalysis: { waveform: [], threshold: 0.12 },
      segments, models: {}, assets: [], videos: {
        S01: { version: 1, status: "error", retryCount: 4, taskId: "failed", canResubmitVideo: true, retryToken: "failed" },
        S02: { version: 1, status: "error", taskId: "accepted", retryToken: "accepted" },
      }, prompts: {}, finecut: { captions: [] } };
    await page.route("**/*", async route => {
      const req = route.request(), url = new URL(req.url()), p = url.pathname;
      if (url.hostname !== "workbench.invalid") {
        faults.push("unexpected network request");
        return route.abort();
      }
      if (p === "/" || p === "/remake") return route.fulfill({
        contentType: "text/html", body: '<meta charset="utf-8"><div id="root"></div><script src="/ui.js"></script>',
      });
      if (p === "/ui.js") return route.fulfill({ contentType: "application/javascript", body: bundle });
      if (req.method() !== "GET") {
        writes.push(req.method() + " " + p + url.search);
        if (p.startsWith("/api/remake/")) {
          remake.videos[p.split("/").at(-2)].status = "queued";
          return route.fulfill({ json: remake });
        }
        const job = jobs.find(j => j.segment === p.split("/").at(-2));
        if (job) Object.assign(job, { state: "排队中", canRetryPreparation: false, canResubmitVideo: false });
        return route.fulfill({ json: status });
      }
      if (p === "/api/session") return route.fulfill({ json: { token: "isolated" } });
      if (p === "/api/video/d") return route.fulfill({ json: status });
      if (p === "/api/video/d/references") return route.fulfill({ json: Object.fromEntries(jobs.map(j => [j.segment, []])) });
      if (p === "/api/remake/sessions/fixture") return route.fulfill({ json: remake });
      if (p === "/api/video/accounts") return route.fulfill({ json: [] });
      return route.fulfill({ json: {} });
    });
    const queue = page.getByRole("region", { name: "视频生成队列" });
    const progress = page.getByRole("region", { name: "本集交付进度" });
    const button = (where, name) => where.getByRole("button", { name });
    const click = async (where, name) => {
      const b = button(where, name);
      await b.click();
      await b.waitFor({ state: "detached" });
    };
    await page.goto("http://workbench.invalid/");
    await button(queue, /安排重新生成 A.*恢复派发后执行/).waitFor();
    await button(progress, /重试 B 生成准备.*恢复派发后执行/).waitFor();
    assert.equal(await button(page, /查询 C|重试 F|重新生成 G/).count(), 0);
    assert.deepEqual(writes, []);
    await click(queue, /安排重新生成 A/);
    await click(progress, /重试 B 生成准备/);
    status.paused = false;
    await page.reload();
    await button(progress, /查询 C 原任务/).waitFor();
    await button(progress, /重试 F 专家确认/).waitFor();
    await button(queue, /重新提交 D 本轮视频/).waitFor();
    assert.equal(await button(queue, /重新生成 [CF]|重新提交 [CF]/).count(), 0);
    await click(queue, /重新提交 E.*平台曾拒绝参数/);
    await click(progress, /查询 C 原任务/);
    await page.goto("http://workbench.invalid/remake");
    await button(page, /恢复取片（不重提）/).waitFor();
    await click(page, /重新生成本段/);
    await click(page, /恢复取片（不重提）/);
    assert.deepEqual(writes, [
      "POST /api/video/d/A/retry?resubmit=true&expected=old-A", "POST /api/video/d/B/retry?expected=old-B",
      "POST /api/video/d/E/retry?resubmit=true&expected=old-E", "POST /api/video/d/C/retry?expected=old-C",
      "POST /api/remake/sessions/fixture/videos/S01/retry?expected=failed",
      "POST /api/remake/sessions/fixture/videos/S02/retry?expected=accepted",
    ]);
    assert.deepEqual(faults, []);
    console.log("PASS paused, same-channel retry, preparation, cancel, query, expert, remake, reload and request counts");
  } finally {
    await browser.close();
  }
}

main().catch(err => { console.error(err); process.exitCode = 1; });
