import { useEffect, useState } from "react";
import { KeyRound, Plus, Workflow } from "lucide-react";
import { RunningHubKeys } from "./RunningHubKeys";
import { RunningHubWorkflows } from "./RunningHubWorkflows";
import { videoApi } from "./api";
import { ErrorLine, useAction } from "./ui";

type Section = "keys" | "workflows";
type Channel = {
  id:string; name:string; site:string; uploadSite:string; model:string; enabled:boolean;
  account:string; capacity:number; pool:string; poolCapacity:number; connected:boolean;
  resolution:string; audio:boolean; aspects:string[]; protocol:string;
};
type Catalog = {channels:Channel[]; defaultId:string};

export function ThirdPartyPlatforms({ initialSection = "keys" }: { initialSection?: Section }) {
  const [section, setSection] = useState<Section>(initialSection);
  const [catalog,setCatalog] = useState<Catalog>({channels:[],defaultId:"h3"});
  const [music,setMusic] = useState("");
  const [selected,setSelected] = useState("h3");
  const [notice,setNotice] = useState("");
  const [error,setError] = useState("");
  const act=useAction();
  useEffect(() => { setSection(initialSection); setSelected("h3"); }, [initialSection]);
  useEffect(() => {
    let live = true;
    videoApi<{channel:string}>("GET","music-channel").then(r=>{if(live)setMusic(r.channel);})
      .catch(e=>{if(live)setError(String(e));});
    videoApi<Catalog>("GET","channels").then(data=>{ if(live)setCatalog(data); })
      .catch(e=>{ if(live)setError(String(e)); });
    return ()=>{ live=false; };
  }, []);
  const current = catalog.channels.find(c=>c.id===selected);
  const fal = catalog.channels.find(c=>c.id==="fal");
  const custom = catalog.channels.filter(c=>c.id!=="h3" && c.id!=="fal");
  function select(id:string) {setSelected(id);setNotice("");}
  const tabs = [["h3","RunningHub"],["fal","fal.ai"],["custom","自定义 API"]];
  const active = selected==="h3"||selected==="fal" ? selected : "custom";
  return <section className="set-page">
    <header className="set-header"><div>
      <h1>视频与配乐通道</h1>
      <p className="set-subtitle">视频和独立配乐分别选择。修改默认值只影响新开工的剧集。</p>
    </div></header>
    <div className="row" style={{marginBottom:18,flexWrap:"wrap"}}>
      <label>默认独立配乐　<select aria-label="默认独立配乐" value={music} disabled={!music||act.busy}
        onChange={e=>{const id=e.target.value;void act.run(async()=>{
          const saved=await videoApi<{channel:string}>("PUT","music-channel/"+id);
          setMusic(saved.channel);window.dispatchEvent(new Event("music-channel-changed"));
          setNotice("已保存默认配乐通道，已开工剧集保持原选择");
        });}}>
        {!music&&<option value="">读取中…</option>}
        <option value="suno">RunningHub · Suno</option><option value="sound">Codex · GPT Sound</option>
      </select></label>
      <span className="small muted">GPT Sound 使用本机 Codex 登录，单次最长 180 秒。</span>
    </div>
    <div className="project-mode-tabs" style={{marginTop:0}} role="tablist" aria-label="视频平台">
      <div className="project-mode-tablist">
        {tabs.map(([id,label])=><button type="button" role="tab" key={id}
          aria-selected={active===id} className={"project-mode-tab"+(active===id?" active":"")}
          onClick={()=>select(id==="custom" ? custom[0]?.id || "new" : id)}>{label}</button>)}
      </div>
      <button type="button" className="btn rh-add-btn" disabled={!fal} onClick={()=>select("new")}><Plus size={14}/>新增连接</button>
    </div>
    {error&&<p className="error">{error}</p>}
    {active==="custom" && custom.length>0 && <div className="set-subtabs">
      {custom.map(c=><button key={c.id} type="button" className={"set-subtab"+(selected===c.id?" active":"")}
        onClick={()=>select(c.id)}>{c.name}</button>)}
    </div>}
    {current && <div className="spread">
      <p className="rh-subtitle">默认视频通道 · {catalog.channels.find(c=>c.id===catalog.defaultId)?.name}</p>
      {current.id===catalog.defaultId ? <span className="rh-default-badge">当前默认</span>
        : <button type="button" className="btn rh-default-btn"
          disabled={act.busy || !current.enabled || (selected!=="h3" && !current.connected)}
          onClick={()=>act.run(async()=>{setCatalog(await videoApi<Catalog>("PUT","channels/"+selected+"/default"));setNotice("新开工剧集将默认使用此视频通道");})}>设为默认视频通道</button>}
    </div>}
    {notice&&<p className="rh-notice" role="status">{notice}</p>}
    <ErrorLine error={act.error}/>
    {selected==="h3"?<>
      <div className="set-subtabs" role="tablist" aria-label="RunningHub 配置项">
        <button type="button" role="tab" aria-selected={section==="keys"}
          className={"set-subtab"+(section==="keys"?" active":"")} onClick={()=>setSection("keys")}>
          <KeyRound size={14}/>API Key 与配额
        </button>
        <button type="button" role="tab" aria-selected={section==="workflows"}
          className={"set-subtab"+(section==="workflows"?" active":"")} onClick={()=>setSection("workflows")}>
          <Workflow size={14}/>在线工作流
        </button>
      </div>
      {section==="keys"?<RunningHubKeys embedded/>:<RunningHubWorkflows editable embedded/>}
    </>:fal && <ChannelEditor key={selected} initial={current||{...fal,id:"",name:"",account:"",connected:false,
      site:"",uploadSite:"",pool:"",poolCapacity:1,capacity:1,enabled:true}}
      saved={(data,id)=>{setCatalog(data);setSelected(id||data.channels.find(c=>!catalog.channels.some(old=>old.id===c.id))!.id);setNotice("视频连接已保存");}}/>}
  </section>;
}

function ChannelEditor({initial,saved}:{initial:Channel;saved:(data:Catalog,id:string)=>void}) {
  const [draft,setDraft]=useState({...initial,key:""});
  const act=useAction();
  const builtIn=draft.id==="fal";
  const text=(k:"name"|"account"|"site"|"uploadSite"|"pool"|"model",label:string,locked=false)=>
    <label className="rh-field"><span className="rh-label">{label}</span>
      <input required={k!=="pool"} type={k==="site"||k==="uploadSite"?"url":"text"} disabled={locked}
        value={draft[k]} onChange={e=>setDraft({...draft,[k]:e.target.value})}/></label>;
  const integer=(k:"capacity"|"poolCapacity",label:string)=>
    <label className="rh-field"><span className="rh-label">{label}</span>
      <input type="number" required min={1} value={draft[k]} onChange={e=>setDraft({...draft,[k]:Number(e.target.value)})}/></label>;
  return <section className="rh-page"><form className="rh-form" onSubmit={e=>{e.preventDefault();act.run(async()=>{
    const data=await videoApi<Catalog>("PUT","channels",draft);
    setDraft({...draft,key:"",connected:data.channels.find(c=>c.id===draft.id)?.connected ?? true});
    saved(data,draft.id);
  });}}>
    <div className="rh-form-head"><div><h3>{builtIn?"fal.ai · HappyWan":draft.id?"编辑自定义连接":"新增自定义连接"}</h3>
      <p className="rh-form-hint">仅适用于兼容 fal 异步队列和 HappyWan 参考生视频参数的服务。保存时不会提交视频。</p>
    </div><span className={"rh-status "+(draft.connected?"connected":"pending")}>{draft.connected?"已配置密钥":"未配置密钥"}</span></div>
    <div className="rh-form-grid">
      {text("name","连接名称")}{text("account","账号别名")}
      <label className="rh-field rh-field-full"><span className="rh-label">API Key</span>
        <input type="password" autoComplete="new-password" required={!draft.id} value={draft.key}
          placeholder={draft.connected?"留空沿用原密钥":"仅保存到服务器 .env"} onChange={e=>setDraft({...draft,key:e.target.value})}/></label>
      {integer("capacity","账号并发数")}{text("pool","共享额度池（可留空）")}
      {draft.pool&&integer("poolCapacity","共享总并发")}
      <label className="rh-field"><span className="rh-label">连接状态</span><select value={String(draft.enabled)} onChange={e=>setDraft({...draft,enabled:e.target.value==="true"})}>
        <option value="true">启用</option><option value="false">停用</option></select></label>
      <label className="rh-field"><span className="rh-label">兼容协议</span><select value="fal-queue" disabled><option value="fal-queue">fal 异步队列</option></select></label>
      {text("site","队列服务地址",builtIn)}{text("uploadSite","素材上传服务地址",builtIn)}
      {text("model","模型标识",builtIn)}
      <p className="rh-form-hint rh-field-full">提交到队列地址下的模型路径，按原回执查询和取片。素材使用 fal REST 上传，按图片、视频、音频分别传递链接。支持画幅 {draft.aspects.join("、")}。</p>
      <label className="rh-field"><span className="rh-label">默认清晰度</span><select value={draft.resolution} onChange={e=>setDraft({...draft,resolution:e.target.value})}>
        {["480p","720p","1080p"].map(r=><option key={r}>{r}</option>)}</select></label>
      <label className="rh-field"><span className="rh-label">默认输出音轨</span><select value={String(draft.audio)} onChange={e=>setDraft({...draft,audio:e.target.value==="true"})}>
        <option value="true">开启</option><option value="false">关闭</option></select></label>
    </div>
    <div className="rh-form-footer"><button type="submit" disabled={act.busy} className="btn primary">保存视频连接</button><ErrorLine error={act.error}/></div>
  </form></section>;
}
