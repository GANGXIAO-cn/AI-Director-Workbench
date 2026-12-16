const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const path = require("node:path");
const [port, root, uploadEpisode, textEpisode, noPublish, happyEpisode, fullDelivery] = process.argv.slice(2);
const base = "http://127.0.0.1:"+port;
async function main() {
  const browser = await chromium.launch({headless:true, executablePath:process.env.CHROME_PATH});
  const page = await browser.newPage({viewport:{width:1440,height:1000},acceptDownloads:true});
  page.setDefaultTimeout(12000);
  const faults = [];
  page.on("pageerror",e=>faults.push(e.message));
  page.on("response",r=>{if (r.status()>=500)faults.push(r.status()+" "+r.url())});
  await page.route("**/*", route=>{
    const url = new URL(route.request().url());
    if(url.origin===base || ["data:","blob:"].includes(url.protocol))return route.continue();
    faults.push(url.origin);return route.abort();
  });
  const btn = name=>page.getByRole("button",{name,exact:true});
  const go = async (id,step)=>{await page.goto(base+"/#/e/"+id+"/"+step);};
  const get = async route=>(await page.request.get(base+"/api/"+route)).json();
  const history=()=>get("social/films/"+uploadEpisode);
  async function save(locator,filename) {
    const [download]=await Promise.all([page.waitForEvent("download"),locator.click()]);
    await download.saveAs(path.join(root,filename));
    assert.equal(await download.failure(),null);
  }
  try {
    assert.equal((await get("q/storage_status?args=%7B%7D")).dataDir,path.join(root,"data"));
    await go(noPublish,"finecut");
    await btn("上传精剪结果").waitFor();
    assert.ok(await btn("上传精剪结果").isDisabled());
    await page.getByText("请先到第 10 步采用发布文案").waitFor();
    await go(textEpisode,"delivery");
    await page.getByText(/交付核验已完成 · 不生成视频/).first().waitFor();
    await save(page.getByRole("link",{name:"下载图文包",exact:true}).first(),"text.zip");
    await go(happyEpisode,"delivery");
    const downloadText=page.getByRole("link",{name:"下载图文包",exact:true}).first();
    await downloadText.waitFor();
    assert.equal(await page.getByRole("link",{name:"将这次交付打包给 H3",exact:true}).count(),0);
    await save(downloadText,"happywan.zip");
    await btn("限定试验范围").click();
    await btn("G04").click();
    await page.getByText(/本次核对 G04 .*13 镜.*共 23 秒/).first().waitFor();
    for (const id of ["G01","G02","G03","G04","G07","G08","G09"]) assert.equal(await btn(id).count(),1);
    for (const id of ["G05","G06"]) assert.equal(await btn(id).count(),0);
    const registered=page.waitForResponse(r=>r.request().method()==="POST"&&r.url().endsWith("/cmd/deliver"));
    await btn("生成选段试验包").click();
    assert.ok((await registered).ok());
    await page.getByText("试验",{exact:true}).first().waitFor();
    await go(happyEpisode,"package?delivery="+fullDelivery);
    await page.getByText(/整集图文已交付/).first().waitFor();
    assert.equal(await page.locator(".desktop-page:not([hidden])").getByText("导出 H3 包").count(),0);
    await go(uploadEpisode,"finecut");
    const preview = page.getByLabel("导演整片预览",{exact:true});
    const play = async ()=>{
      await preview.waitFor();
      await preview.evaluate(async v=>{v.muted=true;await v.play()});
      await page.waitForFunction(()=>document.querySelector('video[aria-label="导演整片预览"]')?.currentTime>0);
      assert.ok(await preview.evaluate(v=>v.videoWidth>0 && v.videoHeight>0 && v.duration>0));
    };
    const upload=async n=>{
      const [chooser]=await Promise.all([page.waitForEvent("filechooser"),btn("上传精剪结果").click()]);
      const response=page.waitForResponse(r=>r.request().method()==="POST"&&r.url().endsWith("/films/"+uploadEpisode));
      await chooser.setFiles(path.join(root,"replay-"+n+".mp4"));
      const saved=await response;
      assert.ok(saved.ok(),await saved.text());
      const id=(await saved.json()).selected;
      await page.waitForFunction(id=>document.querySelector('video[aria-label="导演整片预览"]')?.src.endsWith(id),id);
      await play();
      return id;
    };
    const first=await upload(0), second=await upload(1);
    assert.notEqual(first,second);
    await page.reload();
    await page.getByText("切换成片 · 共 2 版").click();
    await btn("预览此版").click();
    await btn("采用此版").click();
    await btn("下载发布包").waitFor();
    assert.equal((await history()).selected,first);
    await page.reload();
    await play();
    await btn("下载发布包").click();
    await save(page.getByRole("button",{name:/^(绑定并下载 ZIP|下载 ZIP 发布包)$/}),"publish.zip");
    assert.deepEqual(faults,[]);
    console.log("Browser OK: no-copy gate, seven-segment ZIP, two MP4 plays, persisted selection, publisher download.");
  } catch(error) {
    console.error(await page.locator("body").innerText().then(t=>t.slice(-1100)),faults);
    throw error;
  } finally {await browser.close();}
}
main().catch(e=>{console.error(e);process.exitCode=1;});
