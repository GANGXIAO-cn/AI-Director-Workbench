import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { useProjectRoute } from "./projectNavigation";
import { WorkbenchDialog } from "./Drawer";
import { importVideo, videoApi, socialApi } from "./api";
import { ErrorLine, useAction } from "./ui";

import {ReworkNotes,type Rework} from "./ReworkNotes";

type Timing = {startedAt?:number;endedAt?:number;observedOnly?:boolean;retryMessage?:string;nextCheck?:number};
function TaskElapsed({task,local=false}:{task?:Timing;local?:boolean}) {
  const [now,setNow]=useState(()=>Date.now()/1000);
  const ticking=Boolean(task?.startedAt && (!task.endedAt || task.retryMessage));
  useEffect(()=>{
    if(!ticking)return;
    const tick=()=>setNow(Date.now()/1000);
    tick();
    const id=window.setInterval(tick,1000);
    return ()=>window.clearInterval(id);
  },[ticking,task?.startedAt]);
  if(!task?.startedAt)return null;
  const seconds=Math.max(0,Math.floor((task.endedAt??now)-task.startedAt));
  const clock=Math.floor(seconds/60)+":"+String(seconds%60).padStart(2,"0");
  const label=local?"精剪用时":task.observedOnly?"自首次查询起":"接单后用时";
  const retryIn=Math.max(0,Math.ceil((task.nextCheck??now)-now));
  return <div className="small muted"><span role="timer" aria-live="off" className="run-elapsed"
    title={local?"从开始精剪到本轮结束":task.observedOnly?"从恢复跟踪此任务时开始记录":"从取得任务号到工作台记录本轮结果，含云端排队"}>
    {label} {clock}</span>{task.retryMessage && <div>{task.retryMessage} · {retryIn?retryIn+" 秒后重查":"正在重查"}</div>}</div>;
}

type Ref = {name:string;protected:boolean};
type Binding = {source:string; slot:number; seconds:number|null; note:string};
type Job = {retryToken?:string;canResubmitVideo?:boolean;canRetryPreparation?:boolean;parameterRejected?:boolean;canImport?:boolean;onlineVersions?:number[];sourceChanges?:string[];imports?:{id:string;filename:string;duration:number;createdAt:number;selected:boolean}[];canRetryExpert?:boolean;action?:string;cloud?:Timing;reworks?:Rework[];changes?:string[];segment:string; state:string; deps:Binding[]; bindings?:(Binding & {plannedSlot?:number})[]; skipped?:{slot:number;reason:string}[]; round:number; account:string|null; error:string; review?:{reason:string;cutAdvice?:string;join?:string}};
type Profile = {name:string;site:string;instance:string;capacity:number;pool:string;poolCapacity:number;connected:boolean};
type Listening = {summary:string;cues:{seconds:number;sound:string;advice:string}[]};
type Music = {channel?:string;action?:string;cloud?:Timing;state:string;error:string;audio:string|null;handoff:string|null;listening?:Listening|null};
function ListeningNotes({music}:{music?:Music|null}) {
  const notes=music?.listening;
  if(!notes)return null;
  return <details className="small"><summary>配乐试听意见</summary>
    <p>{notes.summary}</p>
    {notes.cues.map((cue,i)=><p key={i}>原曲 {cue.seconds} 秒 · {cue.sound}。{cue.advice}</p>)}
  </details>;
}
type CutInputs = {clips:{segment:string;review:{usableStart:number;usableEnd:number;cutAdvice?:string}}[]};
export type FilmMessage = {id:string;at:number;role:string;title:string;text:string;provider?:string;requestedModel?:string};
import { ExportPackage, useExportProject } from "./SocialPublisher";
type CutVersion = {id:string;at:number;state:string;available:boolean;note:string};
type Planning = {
  retries:number; startedAt?:number; timeout?:number; retryAt?:number|null;
  confirmed?:number; total?:number|null; complete?:boolean;
};
type Status = {displayIds?:Record<string,string>;maxImageSlots?:number;planning?:Planning;editions?:Record<string,string>;expertRuleHold?:{id:string;message:string}|null;messages?:FilmMessage[];cut?:Timing & {history?:CutVersion[];action?:string;state?:string;published?:string;error?:string;hasUserChanges?:boolean;feedbackReview?:string;finalReview?:{review?:{reason:string};decision?:{reason:string};audio?:string}};start?:{state:string;error:string};budget?:{used:number;limit:number;reworkUsed?:number;reworkLimit?:number;reserved?:number;counts?:Record<string,number>}|null;music?:Music|null;jobs:Job[];accounts:Profile[];paused:boolean;ended?:boolean};

const emptyStatus:Status={jobs:[],accounts:[],paused:false,ended:false};
function useFilmStatus(delivery:string|null,conversation?:string) {
  const {active}=useProjectRoute();
  const path=delivery ? encodeURIComponent(delivery)+(conversation?"?conversation="+conversation:"") : null;
  const [snapshot,setSnapshot]=useState<{path:string;data:Status}|null>(null);
  const [error,setError]=useState("");
  const sequence=useRef(0);
  const setStatus=(data:Status)=>{sequence.current++;if(path)setSnapshot(old=>({path,data:{...data,messages:data.messages ?? (old?.path===path?old.data.messages:undefined)}}));};
  useEffect(()=>{
    setError("");
    if(!active || !path)return;
    let live=true;
    let timer:number;
    const refresh=async()=>{
      const order=++sequence.current;
      try {
        const data=await videoApi<Status>("GET",path);
        if(live && order===sequence.current){setSnapshot({path,data});setError("");}
      } catch(e){if(live)setError(String(e));}
      if(live)timer=window.setTimeout(refresh,5000);
    };
    void refresh();
    return ()=>{live=false;clearTimeout(timer);};
  },[path,active]);
  return {delivery,status:snapshot?.path===path?snapshot?.data:undefined,setStatus,error};
}
const FilmContext=createContext<ReturnType<typeof useFilmStatus>|null>(null);
export function useFilmSession(){return useContext(FilmContext);}
export function useFilmMessages(){return useContext(FilmContext)?.status?.messages;}
export function FilmStatusScope({delivery,conversation,children}:{delivery:string|null;conversation?:string;children:ReactNode}) {
  const session=useFilmStatus(delivery,conversation);
  return <FilmContext.Provider value={session}>{children}</FilmContext.Provider>;
}

function PlanningProgress({plan,paused,start}:{plan:Planning;paused:boolean;start:Status["start"]}) {
  const [now,setNow]=useState(()=>Date.now()/1000);
  const waiting=!plan.startedAt && !plan.complete && start?.state==="等待自动重试";
  const deadline=waiting && !paused ? plan.retryAt : null;
  useEffect(()=>{
    if(!plan.startedAt && !deadline)return;
    const tick=()=>setNow(Date.now()/1000);
    tick();
    const id=window.setInterval(tick,1000);
    return ()=>window.clearInterval(id);
  },[plan.startedAt,deadline]);
  const clock=(seconds:number)=>Math.floor(seconds/60)+":"+String(seconds%60).padStart(2,"0");
  const elapsed=Math.max(0,Math.floor(now-(plan.startedAt??now)));
  const left=Math.max(0,Math.ceil((deadline??now)-now));
  const label=plan.startedAt?"正在分析分段承接":plan.complete?"承接分析已完成":
    start?.state==="开工受阻"?"承接分析受阻":waiting?"承接分析等待重试":"等待承接分析";
  return <div aria-label="承接分析进度">
    <p><strong>{label}</strong> · 已重试 {plan.retries} 次</p>
    {!plan.complete && plan.confirmed!==undefined && <div>
      已确认 {plan.confirmed}{plan.total?" / "+plan.total:""} 段
      {plan.startedAt && (plan.confirmed?" · 正在补齐剩余段":" · 等待专家返回结果")}
    </div>}
    {plan.startedAt && <div className="small muted" role="timer">
      本次用时 {clock(elapsed)}{plan.timeout && " · 单次限时 "+plan.timeout/60+" 分钟"}
    </div>}
    {waiting && <div className="small muted" role="timer">
      {paused?"已暂停自动重试":left?clock(left)+" 后自动重试":"等待安排下一次重试"}
    </div>}
    {!plan.startedAt && !(plan.complete && paused) && start?.error && (waiting
      ? <details className="small muted"><summary>上次失败原因</summary>{start.error}</details>
      : <p>{start.error}</p>)}
  </div>;
}

function retryPath(j:Job) {
  const segment = encodeURIComponent(j.segment);
  if (j.canRetryExpert) return segment + "/expert-retry";
  const params = new URLSearchParams();
  if (j.canResubmitVideo) params.set("resubmit","true");
  if (j.retryToken) params.set("expected",j.retryToken);
  return segment + "/retry" + (params.size ? "?" + params : "");
}

function resubmitLabel(j:Job, id:string, paused:boolean) {
  const later = paused ? "（恢复派发后执行）" : "";
  if (j.canRetryPreparation) return `重试 ${id} 生成准备${later}`;
  if (j.state==="已取消") return `重新提交 ${id} 本轮视频${later}`;
  if (j.parameterRejected) return `重新提交 ${id}（平台曾拒绝参数）${later}`;
  return paused ? `安排重新生成 ${id}（恢复派发后执行）` : `重新生成 ${id} 本轮视频`;
}

function FilmProgress({status,run,busy}:{status:Status;run:(path:string)=>void;busy:boolean}) {
  const {jobs,cut,music}=status;
  const produced=jobs.filter(j=>(status.budget?.counts?.[j.segment]??0)>0).length;
  const adopted=jobs.filter(j=>j.state==="已采用" || j.state==="已出片待选剪").length;
  const ended=Boolean(status.ended || status.start?.state==="已结束");
  const working=jobs.filter(j=>!["已采用","已出片待选剪","已结束"].includes(j.state) &&
    (j.state!=="排队中" || j.deps.length>0 || j.error || (j.action && j.action!=="等待派发")));
  const active=working.find(j=>["生成中","审片中"].includes(j.state)) ?? working[0];
  if(!jobs.length && !music && !status.start && !status.planning && !cut?.state && !ended && !status.expertRuleHold)return null;
  const cutAction=cut?.action || (cut?.state==="渲染中"?"工作台正在处理精剪":cut?.state);
  return <section className="continuous-status film-progress" aria-label="本集交付进度">
    <p><strong>{ended?"已结束本集制作，已有稿件与素材保留":status.paused?"已暂停新派发":cutAction || (music?.handoff?"精剪已收到素材":!status.planning && status.start?.state==="待开工"?"正在安排视频与配乐":"本集制作进度")}</strong></p>
    {status.expertRuleHold && <p>{status.expertRuleHold.message}</p>}
    {!ended && status.planning && <PlanningProgress plan={status.planning} paused={status.paused} start={status.start}/>}
    {!ended && !status.planning && !music && status.start && status.start.state!=="待开工" && <p>{status.start.state} {status.start.error}</p>}
    {jobs.length>0 && <p className="small">已出片 {produced} / {jobs.length} 段 · 已采用 {adopted} 段{music && " · 配乐："+(music.action || music.state)}</p>}
    {!ended && !status.paused && !cutAction && active && <p>{status.displayIds?.[active.segment]??active.segment} · {active.action || active.state}{active.error && active.error!==active.action && " · "+active.error}</p>}
    {!ended && cut?.error && <p>{cut.error}</p>}
    <div className="row continuous-actions">
      {!ended && (cut?.state!=="已出片" || status.expertRuleHold) && <><button className={"btn"+(status.paused?" primary":"")} disabled={busy} onClick={()=>run("pause/"+!status.paused+(status.expertRuleHold?"?expected_hold="+status.expertRuleHold.id:""))}>{status.expertRuleHold?"放行当前版本并继续":status.paused?"恢复本集派发":"暂停本集派发"}</button><button className="btn ghost" disabled={busy} onClick={()=>run("end")}>结束制作</button></>}
      {!ended && !status.paused && !status.planning?.startedAt && status.start?.state==="开工受阻" && <button className="btn primary" disabled={busy} onClick={()=>run("start/retry")}>恢复开工承接</button>}
      {!ended && working.filter(j=>["待核对","需处理","已超时","已取消"].includes(j.state)
        && (!status.paused || ((j.canResubmitVideo || j.canRetryPreparation) && !status.expertRuleHold && !j.canRetryExpert))).map(j=>{
        let label = `恢复 ${status.displayIds?.[j.segment]??j.segment} 原任务`;
        if (j.canResubmitVideo || j.canRetryPreparation) label = resubmitLabel(j,status.displayIds?.[j.segment]??j.segment,status.paused);
        if (j.canRetryExpert) label = `重试 ${status.displayIds?.[j.segment]??j.segment} 专家确认`;
        if (j.state === "已超时" && !j.canResubmitVideo) label = `查询 ${status.displayIds?.[j.segment]??j.segment} 原任务`;
        if (j.state === "已取消" && !j.canResubmitVideo) label = `重新提交 ${status.displayIds?.[j.segment]??j.segment} 本轮视频`;
        return <button key={j.segment} className="btn" disabled={busy} onClick={()=>run(retryPath(j))}>{label}</button>;
      })}
      {!ended && !status.paused && music?.error && music.state!=="配乐失败" && <button className="btn" disabled={busy} onClick={()=>run("bgm/retry")}>{music.state==="云端失败"?"重试配乐任务":"恢复配乐任务"}</button>}
      {!ended && !status.paused && cut?.state==="精剪待恢复" && <button className="btn primary" disabled={busy} onClick={()=>run("finecut/retry")}>恢复精剪</button>}
      {!ended && cut?.state==="修改受阻" && cut?.hasUserChanges && <button className="btn" disabled={busy} onClick={()=>run("finecut/undo")}>撤销上一条修改并重试</button>}
    </div>
  </section>;
}
export function SharedFilmProgress() {
  const session=useContext(FilmContext);
  const act=useAction();
  if(!session?.delivery)return null;
  const {status,delivery,setStatus,error}=session;
  return <>{status && <FilmProgress status={status} busy={act.busy} run={path=>act.run(async()=>{
    const base=encodeURIComponent(delivery);
    await videoApi("POST",base+"/"+path);
    setStatus(await videoApi<Status>("GET",base));
  })}/>}<ErrorLine error={act.error || (error?{message:error}:null)}/></>;
}

type FinishedMovie = {id:string; manual:boolean; at:number; delivery?:string; available:boolean; sha256:string; edition:number; duration?:number};
type FinishedMovies = {items:FinishedMovie[]; selected:string|null};
export function DirectorMovies({episode,publish,choice,reload}:{episode:string;publish?:string;choice?:string;reload:()=>void}) {
  const path="films/"+encodeURIComponent(episode);
  const input=useRef<HTMLInputElement>(null);
  const [list,setList]=useState<FinishedMovies>();
  const [error,setError]=useState("");
  const [preview,setPreview]=useState("");
  const action=useAction();
  const sequence=useRef(0);
  const published=useFilmSession()?.status?.cut?.published;
  const access=useExportProject("director",episode);
  useEffect(()=>{
    const token=++sequence.current;
    socialApi<FinishedMovies>("GET",path).then(result=>{
      if(sequence.current===token){setList(result);setError("");}
    }).catch(e=>{if(sequence.current===token)setError(String(e));});
    return ()=>{sequence.current++;};
  },[path,published,choice]);
  const apply=(result:FinishedMovies)=>{
    sequence.current++;setList(result);setPreview("");setError("");reload();
  };
  const chosen=list?.items.find(v=>v.id===list.selected);
  const selected=list?.items.find(v=>v.id===preview) || chosen;
  const link=(v:FinishedMovie)=>v.manual?"/api/social/"+path+"/"+v.id:"/api/video/"+v.delivery+"/history/"+v.sha256;
  const detail=(v:FinishedMovie)=>(v.manual?"导演手动上传":"工作台自动交片")+" · "+new Date(v.at*1000).toLocaleString()+" · 发布稿第 "+v.edition+" 版";
  return <section className="card" aria-label="导演整片">
    <div className="row">
      <input hidden type="file" aria-label="选择 MP4 整片" ref={input} accept=".mp4,video/mp4" disabled={!publish||action.busy}
        onChange={e=>{
          const f=e.currentTarget.files?.[0];e.currentTarget.value="";
          if(f && publish)void action.run(async()=>{
            if(!f.size||f.size>8*1024**3||!f.name.toLowerCase().endsWith(".mp4"))throw new Error("请选择不超过 8 GiB 的 MP4 整片");
            const form=new FormData();form.append("publish",publish);form.append("file",f);
            apply(await socialApi<FinishedMovies>("POST",path,undefined,form));
          });
        }}/>
      <button className="btn primary" disabled={!publish||action.busy} onClick={()=>input.current?.click()}>上传精剪结果</button>
      {!publish?<a href={"#/e/"+episode+"/publish"}>请先到第 10 步采用发布文案</a>:
        <span className="muted small">MP4 整片，最多 8 GiB。上传成功即采用，保留历史版本。</span>}
    </div>
    {action.busy&&<p role="status">正在核对整片与发布稿…</p>}
    <ErrorLine error={action.error || (error?{message:error}:null)}/>
    {selected && <><h3>{selected===chosen?"当前精剪结果":"历史成片预览"} · {detail(selected)}</h3>
      {selected.available?<><video key={selected.id} controls playsInline aria-label="导演整片预览" preload="metadata"
        style={{maxWidth:"100%",maxHeight:"54vh"}} src={link(selected)}/>
        <div className="row">
          {selected===chosen?access?.project&&<ExportPackage mode={selected.manual?"director":"episode"}
            key={selected.id} source={selected.delivery||episode} selected={selected.manual?selected.id:selected.sha256}
            project={access.project} at={selected.at} label="下载发布包"/>:
            <button className="btn primary" disabled={action.busy} onClick={()=>action.run(async()=>{
              apply(await socialApi<FinishedMovies>("POST",path+"/select",{id:selected.id}));
            })}>采用此版</button>}
          <a className="btn" title="需要自动关联运营反馈，请使用发布包" download="精剪结果.mp4" href={link(selected)}>下载成片</a>
          {selected!==chosen&&<button className="btn" onClick={()=>setPreview("")}>返回当前版</button>}
          {access?.failed&&<span role="alert">暂时无法读取导出设置，请刷新后重试。</span>}
        </div></>:<p className="error">该版文件缺失或已被修改，原记录保留。</p>}</>}
    {chosen && list && list.items.length>1&&<details><summary>切换成片 · 共 {list.items.length} 版</summary>
      {list.items.map(v=><p className="row small" key={v.id}>{detail(v)}
        {v===chosen?<strong>当前采用</strong>:v.available?<button className="btn" onClick={()=>setPreview(v.id)}>预览此版</button>:"文件缺失"}</p>)}
    </details>}
  </section>;
}

export function CutHistory({base,versions}:{base:string;versions:CutVersion[]}) {
  const [selected,setSelected]=useState("");
  const [copied,setCopied]=useState("");
  const [fallback,setFallback]=useState("");
  const access=useExportProject("episode",base);
  const ready=versions.filter(v=>v.state==="已交片"&&v.available);
  const link=(id:string)=>`/api/video/${base}/history/${id}`;
  async function copy(id:string) {
    const url=new URL(link(id),window.location.href).href;
    setCopied("");setFallback("");
    try {await navigator.clipboard.writeText(url);setCopied(id);}
    catch {setFallback(id);}
  }
  const current=versions.find(v=>v.id===selected && v.available);
  return <section aria-label="历史剪辑">
    {ready.length>0&&access?.failed&&<p role="alert">暂时无法读取导出设置，请刷新后重试。</p>}
    {access?.project&&ready.length===1&&<div className="row sp-delivered">
      <ExportPackage key={ready[0].id} mode="episode" source={base} selected={ready[0].id} project={access.project} at={ready[0].at}/>
      <span className="muted small">已交片 · {new Date(ready[0].at*1000).toLocaleString()}</span>
    </div>}
    <h3>历史剪辑 · {versions.length} 版</h3>
    {current && <video key={current.id} controls playsInline preload="metadata" aria-label="历史剪辑预览"
      style={{maxWidth:"100%",maxHeight:"60vh"}} src={link(current.id)}/>}
    {versions.map(v=><div key={v.id}>
      <div className="row">
        <strong>{v.state}</strong><span className="small">{new Date(v.at*1000).toLocaleString()}</span>
        {v.available ? <>
          <button className="btn" onClick={()=>setSelected(selected===v.id?"":v.id)}>{selected===v.id?"收起预览":"查看此版"}</button>
          <button className="btn" onClick={()=>void copy(v.id)}>{copied===v.id?"已复制":"复制播放链接"}</button>
          {access?.project&&ready.length>1&&v.state==="已交片"&&<ExportPackage mode="episode" source={base} selected={v.id} project={access.project} at={v.at}/>}
          <a href={link(v.id)} target="_blank" rel="noreferrer">单独打开</a>
        </> : <span className="muted small">本机未保留此版视频，仅有记录</span>}
      </div>
      {fallback===v.id && <input aria-label="手动复制播放链接" readOnly value={new URL(link(v.id),window.location.href).href}
         onFocus={e=>e.currentTarget.select()} autoFocus/>}
      {v.note && <details><summary>查看审核意见</summary><p>{v.note}</p></details>}
    </div>)}
  </section>;
}

export function VideoProduction({delivery,episode,full=false,finecut=false,automatic=false,onProgress}:{delivery:string;episode:string;full?:boolean;finecut?:boolean;automatic?:boolean;onProgress?:()=>void}) {
  const shared=useContext(FilmContext);
  const isShared=shared?.delivery===delivery;
  const local=useFilmStatus(isShared?null:delivery);
  const session=isShared?shared:local;
  const status=session.status??emptyStatus;
  const {setStatus}=session;
  const {active,go}=useProjectRoute();
  const [cut,setCut]=useState<CutInputs|null>(null);
  const wasWaiting=useRef(false);
  const [refs,setRefs]=useState<Record<string,Ref[]>>({});
  const [draft,setDraft]=useState<Record<string,Binding[]>>({});
  const [manual,setManual]=useState<string[]>([]);
  const [selected,setSelected]=useState<string[]>([]);
  const [preview,setPreview]=useState<{segment:string;version:string;label:string}|null>(null);
  const [edit,setEdit]=useState("");
  const [loadError,setLoadError]=useState("");
  const act=useAction();
  const progress=useRef<string|undefined>(undefined);
  const notify=useRef(onProgress);
  notify.current=onProgress;
  const base=encodeURIComponent(delivery);
  const segments=Object.keys(refs);
  const showSegment=(id:string)=>status.displayIds?.[id]??id;
  const job=(seg:string)=>status.jobs.find(j=>j.segment===seg);
  const deps=(seg:string)=>draft[seg]??job(seg)?.deps??[];
  const save=(seg:string,list:Binding[])=>{
    const count=(refs[seg]??[]).length;
    const appended=list.filter(d=>d.slot>count).map(d=>d.slot).sort((a,b)=>a-b);
    const numbered=list.map(d=>d.slot<=count?d:{...d,slot:count+1+appended.indexOf(d.slot)});
    setDraft(old=>({...old,[seg]:numbered}));
    setManual(old=>[...new Set([...old,seg])]);
  };
  useEffect(()=>{
    let active=true;
    videoApi<Record<string,Ref[]>>("GET",base+"/references").then(v=>{if(active)setRefs(v);}).catch(e=>{if(active)setLoadError(String(e));});
    return ()=>{active=false;};
  },[base]);
  useEffect(()=>{
    if(!session.status)return;
    const next=JSON.stringify([status.music?.handoff,status.cut?.state,status.cut?.published,status.start?.state]);
    if(progress.current!==undefined && progress.current!==next)notify.current?.();
    progress.current=next;
  },[session.status,status]);
  const early=segments.slice(0,segments.indexOf(edit));
  const available=(refs[edit]??[]).map((r,i)=>({slot:i+1,label:`图 ${i+1} · ${r.name}`,disabled:r.protected}));
  const occupied=new Set(deps(edit).map(d=>d.slot));
  const originalCount=available.length;
  const lastAppend=Math.min(status.maxImageSlots??9,Math.max(originalCount,...occupied)+1);
  for(let n=originalCount+1;n<=lastAppend;n++) available.push({slot:n,label:`追加图 ${n}`,disabled:false});
  async function change(path:string,body?:unknown) {
    setStatus(await videoApi<Status>("POST",base+"/"+path,body));
  }
  async function uploadClip(segment:string,file:File) {
    setPreview(null);
    setStatus(await importVideo<Status>(delivery,segment,file));
    notify.current?.();
  }
  const cutUrl=`#/e/${episode}/finecut?delivery=${base}`;
  useEffect(()=>{
    if(status.music && !status.music.handoff) wasWaiting.current=true;
    if(active && !finecut && !status.ended && wasWaiting.current && status.music?.handoff){
      wasWaiting.current=false;go(cutUrl);
    }
  },[active,finecut,status.ended,status.music?.handoff,cutUrl,go]);
  useEffect(()=>{
    let live=true;
    if(!status.music?.handoff)setCut(null);
    if(finecut && status.music?.handoff) videoApi<CutInputs>("GET",base+"/finecut").then(v=>{if(live)setCut(v);}).catch(e=>{if(live)setLoadError(String(e));});
    return ()=>{live=false;};
  },[finecut,base,status.music?.handoff]);
  async function enqueue(targets:string[]){
    const missing=targets.filter(s=>segments.indexOf(s)>0 && draft[s]===undefined && !job(s));
    const suggested=missing.length ? await videoApi<(Binding&{target:string})[]>("POST",base+"/plan") : [];
    await change("queue",targets.map(segment=>({segment,automatic:!manual.includes(segment),dependencies:missing.includes(segment)
      ? suggested.filter(d=>d.target===segment).map(({target,...b})=>b) : deps(segment)})));
    setSelected([]);setDraft({});setManual([]);setEdit("");
  }
  if(finecut) return <section className="card">
    {status.cut?.published && <video key={status.cut.published} controls playsInline preload="metadata"
      aria-label="本集精剪成片" style={{maxWidth:"100%",maxHeight:"65vh"}} src={`/api/video/${base}/final?v=${status.cut.published}`}/>}
    {!!status.cut?.history?.length && <CutHistory key={base} base={base} versions={status.cut.history}/>}
    {(status.editions?.plan || status.editions?.movie) && <p className="small">{[status.editions.plan && "最近剪辑稿 "+status.editions.plan,status.editions.movie && "最近候选成片 "+status.editions.movie].filter(Boolean).join(" · ")}</p>}
    <TaskElapsed task={status.cut} local/>
    {status.cut?.finalReview && <details><summary>成片复核与交片决定</summary>{status.cut.finalReview.review?.reason && <p>独立评审 · {status.cut.finalReview.review.reason}</p>}{status.cut.finalReview.decision?.reason && <p>交片决定 · {status.cut.finalReview.decision.reason}</p>}<p>{status.cut.finalReview.audio}</p></details>}
    {status.cut?.feedbackReview && <p>修改验收 · {status.cut.feedbackReview}</p>}
    {cut ? <><h3>已接收精剪素材</h3><div className="small muted">本集配乐 · {status.music?.action || "音频文件已返回（AI 未试听）"}</div><audio controls src={`/api/video/${base}/bgm`}/>
      <ListeningNotes music={status.music}/>
      {cut.clips.map(c=><p key={c.segment}><a href={`/api/video/${base}/${encodeURIComponent(c.segment)}/video/adopted`}>{c.segment}</a> · 可用 {c.review.usableStart}–{c.review.usableEnd} 秒 {c.review.cutAdvice}</p>)}</>
      : <p>{status.jobs.some(j=>j.state==="已止损")?"本集有分段达到止损条件，精剪等待可用素材。":status.music?.error?"配乐尚未就绪 · "+status.music.error:"专家等待各段成功出片和本集配乐，随后自动选材精剪。"}</p>}
    <ErrorLine error={act.error||(loadError||session.error?{message:loadError||session.error}:null)}/></section>;
  const stateTone=(state?:string)=>{
    if(state==="已采用" || state==="已出片待选剪") return "green";
    if(state==="生成中" || state==="审片中") return "blue";
    if(state==="待核对" || state==="需处理" || state==="已超时" || state==="已取消") return "amber";
    if(state==="已止损" || state==="云端失败") return "red";
    return "";
  };
  return <section className="card vp-panel" aria-label="视频生成队列">
    {!isShared && !status.music && status.start && <p className="vp-notice" role="status">{status.start.state==="待开工"?"正在安排分段承接与整集派发":status.start.state} {status.start.error}</p>}
    {(status.budget || status.music || !automatic) && <div className="vp-overview">
      {status.budget && <div className="vp-budget">
        <span>成功出片 <strong>{status.budget.used} / {status.budget.limit}</strong> 版</span>
        {status.budget.reworkLimit != null && <span className="muted">·</span>}
        {status.budget.reworkLimit != null && <span>返工 <strong>{status.budget.reworkUsed} / {status.budget.reworkLimit}</strong> 次</span>}
        {Boolean(status.budget.reserved) && <><span className="muted">·</span><span>已预留 {status.budget.reserved} 次</span></>}
        <span className="muted">·</span>
        <span className="muted">每段最多返工 2 次</span>
      </div>}
      {status.music && <div className="vp-bgm">
        <div className="vp-bgm-info">
          <div className="vp-bgm-title">
            <strong>本集 BGM {status.editions?.music} · {status.music.channel==="sound"?"Codex · GPT Sound":"RunningHub · Suno"}</strong>
            <span className={`tag ${stateTone(status.music.state)}`}>{status.music.action || status.music.state}</span>
          </div>
          <ListeningNotes music={status.music}/>
          <TaskElapsed task={status.music.cloud}/>
          {status.music.error && <p className="vp-error-text">{status.music.error}</p>}
        </div>
        <div className="vp-bgm-controls">
          {status.music.audio && <audio controls preload="metadata" aria-label="本集配乐" src={`/api/video/${base}/bgm`}/>}
          {status.music.handoff && <a className="btn" href={cutUrl}>查看精剪素材</a>}
        </div>
      </div>}
      {!automatic && <details className="vp-dispatch"><summary>调整派发</summary><div className="row" style={{marginTop:10}}>
        <button className="btn" disabled={act.busy} onClick={()=>act.run(async()=>{
          const plan=await videoApi<(Binding&{target:string})[]>("POST",base+"/plan");
          const changes:Record<string,Binding[]>={};
          for(const s of segments) if(!job(s)||job(s)?.state==="排队中") changes[s]=plan.filter(d=>d.target===s).map(({target,...b})=>b);
          setDraft(changes);setManual([]);
        })}>专家预排承接</button>
      </div></details>}
    </div>}
    <p className="small muted">可导入 MP4 自备视频并由导演直接采用，保留旧版本。导入后暂停后续派发；已生成的承接段核对后再恢复。</p>
    <div className="vp-list">
      {segments.map(s=>{
        const j=job(s);
        const promptEdition=j && status.editions?.[delivery+":"+s+":round-"+j.round+":prompt"];
        const editable=!automatic && !full && !status.ended && (!j||j.state==="排队中");
        const activeSeg=j?.state==="生成中" || j?.state==="审片中";
        const plannedDeps=deps(s).filter(d=>!j?.skipped?.some(b=>b.slot===d.slot) && !j?.bindings?.some(b=>(b.plannedSlot??b.slot)===d.slot));
        const hasRefs=plannedDeps.length>0 || Boolean(j?.skipped?.length) || Boolean(j?.bindings?.length);
        const reworkList=j ? (j.reworks??(j.changes??[]).map((change,i)=>({number:i+1,change}))) : [];
        const hasBody=reworkList.length>0 || Boolean(j?.review) || Boolean(j?.error && !j.cloud?.retryMessage);
        return <article key={s} className={"vp-seg"+(activeSeg?" active":"")}>
          <header className="vp-seg-head">
            <div className="vp-seg-main">
              <label className="vp-seg-id">
                {!automatic && !full && <input type="checkbox" disabled={!editable} checked={selected.includes(s)} onChange={e=>setSelected(e.target.checked?[...selected,s]:selected.filter(x=>x!==s))}/>}
                <span className="mono">{showSegment(s)}</span>
              </label>
              <span className={`tag ${stateTone(j?.state)}`}>{j?.state || "待派发"}</span>
              {status.editions?.["video:"+s] && <span className="small">最近出片 {status.editions["video:"+s]}</span>}
              {promptEdition && <span className="small">本轮返工词稿 {promptEdition}</span>}
              {j?.action && j.action!==j.state && <span className="vp-seg-action">{j.action}</span>}
              {j?.cloud?.startedAt && j.account && <span className="tag">{j.account}</span>}
              {j && j.round>0 && <span className="tag amber">第 {j.round} 次返工</span>}
            </div>
            <div className="vp-seg-ops">
              <TaskElapsed task={j?.cloud}/>
              {(j?.canResubmitVideo || j?.canRetryPreparation) && !status.ended && !status.expertRuleHold && !j.canRetryExpert &&
                <button className="btn primary" disabled={act.busy}
                  onClick={()=>act.run(()=>change(retryPath(j)))}>
                  {resubmitLabel(j,showSegment(s),status.paused)}
                </button>}
              {editable && segments.indexOf(s)>0 && <button className="btn" onClick={()=>setEdit(edit===s?"":s)}>编辑承接</button>}
              {j?.state==="已采用" && <button className="btn primary" onClick={()=>setPreview({segment:s,version:"adopted",label:"采用版"})}>预览采用版</button>}
              <label className="btn" style={{opacity:act.busy||j?.canImport===false?0.5:1,cursor:"pointer"}}
                title={j?.canImport===false?"本段还有在途请求，等本轮结束后可导入":"选择 MP4 并采用为本段视频"}>
                {act.busy?"正在处理…":"导入自备视频并采用"}
                <input type="file" accept="video/mp4,.mp4" style={{display:"none"}} disabled={act.busy||j?.canImport===false}
                  aria-label={`${showSegment(s)} 导入自备视频`} onChange={e=>{
                    const file=e.currentTarget.files?.[0];e.currentTarget.value="";
                    if(file)void act.run(()=>uploadClip(s,file));
                  }}/>
              </label>
            </div>
          </header>
          {!!j?.imports?.some(v=>v.selected) && <p className="small">当前采用：导演导入 · {j.imports.find(v=>v.selected)?.filename}（未经过 AI 审片）</p>}
          {!!j?.sourceChanges?.length && <div className="vp-error-text">
            <p>{j.sourceChanges.join("、")} 已替换。本段可能沿用了旧画面，请预览后确认能否接上，或导入新视频替换。</p>
            {j.state==="已采用" && <button className="btn" disabled={act.busy} onClick={()=>act.run(()=>change(encodeURIComponent(s)+"/keep-join"))}>已核对，保留此段</button>}
          </div>}
          {!!j?.imports?.length && <details><summary>查看保留的视频版本</summary>
            {(j.onlineVersions??[]).map(n=><button key={n} className="btn" onClick={()=>setPreview({segment:s,version:String(n),label:n?`在线返工 ${n}`:"在线首版"})}>{n?`在线返工 ${n}`:"在线首版"}</button>)}
            {j.imports.map(v=><button key={v.id} className="btn" onClick={()=>setPreview({segment:s,version:v.id,label:v.filename})}>{v.filename} · {v.duration.toFixed(1)} 秒{v.selected?" · 当前采用":""}</button>)}
          </details>}
          {hasRefs && <div className="vp-seg-refs">
            <span className="vp-refs-label">参考来源</span>
            {plannedDeps.map(d=><span key={d.slot} className="vp-ref-chip">{showSegment(d.source)} → 图 {d.slot}{d.seconds!==null&&` · ${d.seconds} 秒`}</span>)}
            {j?.skipped?.map(b=><span key={b.slot} className="vp-ref-chip muted">原计划图 {b.slot} · {b.reason}</span>)}
            {j?.bindings?.map(b=><a key={b.slot} className="vp-ref-chip link" href={`/api/video/${base}/${encodeURIComponent(s)}/reference/${b.slot}`} target="_blank" rel="noreferrer">{showSegment(b.source)} → 图 {b.slot} · 看来源帧（{b.seconds} 秒）</a>)}
          </div>}
          {hasBody && <div className="vp-seg-body">
            {j?.error && !j.cloud?.retryMessage && <p className="vp-error-text">{j.error}</p>}
            {j && <ReworkNotes segment={showSegment(s)} notes={reworkList}/>}
            {j?.review && <details className="vp-review-box">
              <summary>{j.review.join??"查看审片"}</summary>
              <div className="vp-review-content">
                {j.review.reason && <p>{j.review.reason}</p>}
                {j.review.cutAdvice && <p className="ink2">{j.review.cutAdvice}</p>}
              </div>
            </details>}
          </div>}
        </article>;
      })}
    </div>
    {edit&&<fieldset className="vp-editor"><legend>{showSegment(edit)} 的状态参考</legend>
      {deps(edit).map((d,i)=>{const patch=(val:Partial<Binding>)=>save(edit,deps(edit).map((x,n)=>n===i?{...d,...val}:x));return <div key={i} className="row">
        <label>来源段<select value={d.source} onChange={e=>patch({source:e.target.value})}>{early.map(s=><option key={s} value={s}>{showSegment(s)}</option>)}</select></label>
        <label>目标图位<select value={d.slot} onChange={e=>patch({slot:Number(e.target.value)})}>{available.map(o=><option key={o.slot} value={o.slot} disabled={o.disabled||(o.slot!==d.slot && occupied.has(o.slot))}>{o.label}</option>)}</select></label>
        <label>原片秒数<input type="number" min="0" step="any" placeholder="专家选帧" value={d.seconds??""} onChange={e=>patch({seconds:e.target.value===""?null:Number(e.target.value)})}/></label>
        <label>要沿用的状态<input value={d.note} onChange={e=>patch({note:e.target.value})}/></label>
        <button className="btn" onClick={()=>save(edit,deps(edit).filter((_,n)=>n!==i))}>移除此承接</button></div>;})}
      <div className="row" style={{marginTop:10}}>
        <button className="btn" onClick={()=>save(edit,[])}>设为独立段</button>
        <button className="btn" disabled={!available.some(o=>!o.disabled&&!deps(edit).some(d=>d.slot===o.slot))} onClick={()=>{
          const o=available.find(v=>!v.disabled&&!deps(edit).some(d=>d.slot===v.slot));
          if(o)save(edit,[...deps(edit),{source:early[early.length-1],slot:o.slot,seconds:null,note:""}]);
        }}>添加来源</button>
      </div>
    </fieldset>}
    {!automatic && !full && <div className="vp-footer"><button className="btn primary" disabled={act.busy||!selected.length} onClick={()=>act.run(()=>enqueue(selected))}>
      所选 {selected.length} 段试跑</button></div>}
    {preview&&<WorkbenchDialog placement="center" label={`${showSegment(preview.segment)} · ${preview.label}`} close={()=>setPreview(null)}>
      <video className="segment-video-preview" controls autoPlay playsInline
        aria-label={`${showSegment(preview.segment)} 视频预览`}
        src={`/api/video/${base}/${encodeURIComponent(preview.segment)}/video/${preview.version}`}/>
    </WorkbenchDialog>}
    <ErrorLine error={act.error||(loadError||session.error?{message:loadError||session.error}:null)}/>
  </section>;
}
