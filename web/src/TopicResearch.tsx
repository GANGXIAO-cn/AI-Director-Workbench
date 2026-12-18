import { TopicSearch, Inspiration, type HotspotUse, type ResearchSearch } from "./TopicSearch";
import { CreativeFeedback, ResearchEvidence, type Evidence, type FeedbackUse } from "./SocialPublisher";
import { ModelPick, useChatModelSave } from "./Project";
import { useState } from "react";
import { ResourceBrowser, type Excerpt } from "./Resources";
import { cmd } from "./api";
import { useDirectorCommand } from "./DirectorFiles";
import { ErrorLine, Modal, PROVIDER_LABEL, useAction, usePoll, useQuery } from "./ui";

import { TopicRuntimeTag, type TopicRuntime } from "./TopicRuntime";

type Candidate = {
  receivedHotspots?:string[]; eligibleHotspots?:string[];
  notes?:{feedback:string;hotspot:string;comparison:string;material?:string};
  nearestCode?:string;ideaDifference?:string;plotDifference?:string;materialNote?:string;legacyCitations?:{work?:string;external?:number}[];hotspotUse?:HotspotUse;runtime?:TopicRuntime;title:string;premise:string;mechanism:string;motivation:string;difference:string;source:string;quote:string;savedCode?:string;feedbackUse?:FeedbackUse};
type Run = {intent?:string;search?:ResearchSearch;completedCount?:number;feedback?:Evidence;id:string;attempt:string;text:string;status:string;reason?:string;provider:string;candidates:Candidate[]};
const states:Record<string,string> = {queued:"排队中",running:"正在研究",failed:"需要重试",waiting_quota:"等待额度",stopped:"已停止",succeeded:"已完成"};

export type ReferenceDraft = {value:Excerpt|null;change:(value:Excerpt|null)=>void};
export function ResearchReference({reference,replace,clear}:{reference:Excerpt;replace:()=>void;clear:()=>void}) {
  return <div className="field research-reference">
      <div className="spread"><strong>已引用素材 · 《{reference.title}》</strong><div className="row">
        <button className="btn" onClick={replace}>更换片段</button>
        <button className="btn ghost" onClick={clear}>取消引用</button></div></div>
      <details><summary>查看所选原文 · 第 {reference.offset+1}–{reference.offset+Array.from(reference.text).length} 字</summary>
        <pre>{reference.text}</pre></details></div>;
}

export function TopicResearch({projectId,poolChanged,initialBrowse=false,hidePicker=false,onOriginal,onPick,referenceDraft}:{referenceDraft?:ReferenceDraft;projectId:string;poolChanged:()=>Promise<void>;initialBrowse?:boolean;hidePicker?:boolean;onOriginal?:(part:Excerpt)=>Promise<void>;onPick?:(topic:{id:string;code:string;title?:string;premise:string;runtime?:TopicRuntime})=>void}) {
  const [online,setOnline]=useState(true);
  const [viewer]=useState(()=> {
    const key="adw-topic-viewer";
    const id=sessionStorage.getItem(key) || crypto.randomUUID();
    sessionStorage.setItem(key,id);
    return id;
  });
  const records=useQuery<{searchEnabled?:boolean;selection?:{provider:string;model:string|null;effort:string|null};providers:string[];runs:Run[]}>("topic_researches",{project_id:projectId,viewer});
  const [browsing,setBrowsing]=useState(initialBrowse);
  const [localReference,setLocalReference]=useState<Excerpt|null>(null);
  const reference=referenceDraft ? referenceDraft.value : localReference;
  const setReference=referenceDraft?.change ?? setLocalReference;
  const [direction,setDirection]=useState("");
  const [countChoice,setCountChoice]=useState("");
  const [customCount,setCustomCount]=useState("");
  const modelCatalog=useQuery<any>("model_catalog");
  const modelSave=useChatModelSave(projectId,"topic_research");
  const [chosenModel,setSelection]=useState<{model:string|null;effort:string|null}|null>(null);
  const selection=chosenModel ?? records.data?.selection ?? {model:null,effort:null};
  const [provider,setProvider]=useState("");
  const [codes,setCodes]=useState<Record<string,string>>({});
  const [selected,setSelected]=useState("");
  const runs=records.data?.runs ?? [];
  const run=runs.find(item=>item.id===selected) ;
  const providers=(records.data?.providers ?? []).filter(name=>name!=="claude");
  const executor=providers.includes(provider) ? provider : records.data?.selection?.provider || providers[0] || "";
  const send=useDirectorCommand();
  const action=useAction();
  const pending=(r:Run)=>["queued","running"].includes(r.status);
  usePoll(runs.some(pending),records.reload,1000);
  return <section className="card line topic-research">
    <div className="spread topic-research-head">
      <h2 style={{ margin: 0 }}>选题研究</h2>
      <div className="row">
        {!hidePicker && !reference && <button className="btn" onClick={()=>setBrowsing(true)}>从知识库选参考</button>}
        {runs.length>0 && <label className="topic-history"><span className="muted small">历史研究</span><select value={selected} onChange={e=>setSelected(e.target.value)}>
          <option value="">查看历史研究（{runs.length}）</option>{runs.map(r=><option key={r.id} value={r.id}>{(r.text || r.intent || "自主选题").replace(/\s+/g," ").slice(0,36)}{r.text.length>36?"…":""} · {states[r.status]}</option>)}</select></label>}
      </div>
    </div>
    {browsing&&<Modal width={960} onClose={()=>setBrowsing(false)}><button className="btn" onClick={()=>setBrowsing(false)}>返回选题研究</button>
      <ResourceBrowser kind="knowledge" storyPicker={!!onOriginal} onChoose={part=>{setReference(part);setBrowsing(false);}}/></Modal>}
    {!hidePicker && reference && <ResearchReference reference={reference} replace={()=>setBrowsing(true)} clear={()=>setReference(null)}/>}
    {reference&&onOriginal&&<button className="btn primary" disabled={action.busy} onClick={()=>action.run(()=>onOriginal(reference))}>按原文改编</button>}
    <div className="topic-research-input">
      <textarea aria-label="你想拍什么？（选填）" rows={2} value={direction} onChange={e=>setDirection(e.target.value)} placeholder={records.data?.searchEnabled ? "留空，让 AI 结合运营反馈和历史故事自主选题。也可以只写时长或指定想拍的内容。" : "你想拍什么？（选填）例如：做 3 个长篇选题，每条 4 分钟，围绕一个误会展开"}/>
    </div>
    <div className="row topic-research-controls"><label className="row"><span className="muted small">选题数量</span><select value={countChoice} onChange={e=>setCountChoice(e.target.value)}>
      <option value="">按文字要求（默认 3 个）</option>
      {[1,2,3,4,5,6,8,10].map(n=><option key={n} value={n}>{n} 个</option>)}
      <option value="custom">自定义</option></select></label>
      {countChoice==="custom" && <label className="row"><span className="muted small">自定义数量</span><input style={{ width: 84 }} type="number" min="1" step="1" value={customCount} onChange={e=>setCustomCount(e.target.value)}/></label>}
      {records.data?.searchEnabled && <label className="row small">
        <input type="checkbox" checked={online} onChange={e=>setOnline(e.target.checked)}/>联网参考美国热点
      </label>}
      <ModelPick onCommit={modelSave.commit} label="使用的 AI" catalog={modelCatalog.data} provider={executor} sel={selection} setSel={setSelection} setProvider={(p:string)=>{setProvider(p);setSelection({model:null,effort:null});}}/>
      <button className="btn primary" style={{ marginLeft: "auto" }} disabled={action.busy || !executor} onClick={()=>action.run(async()=>{
        const count=countChoice ? Number(countChoice==="custom" ? customCount : countChoice) : undefined;
        if (count!==undefined && (!Number.isSafeInteger(count) || count<1)) throw new Error("选题数量须为正整数");
        await modelSave.flush();
        const result=await send("start_topic_research",{project_id:projectId,...(records.data?.searchEnabled?{online,viewer}:{}),candidate_count:count,direction:records.data?.searchEnabled ? direction.trim() : direction.trim() || (reference ? "根据所选原文片段和项目设定提出备选题，说明借鉴之处。若片段只有书目信息，请说明依据不足。" : "结合项目已有资料，自主提出不同的选题供我挑选，逐题推荐合适的篇幅和成片时长。"),model:selection.model,effort:selection.effort,provider:executor,...(reference?{reference:{path:reference.path,sha256:reference.sha256,offset:reference.offset,spanLength:Array.from(reference.text).length,reason:reference.reason}}:{})},[]);
        setSelected(result.turnId);setDirection("");setOnline(true);await records.reload();
      })}>{reference?"参考这段内容想新题":"生成选题"}</button></div>
    {run&&<div className="topic-research-run">
      <div className="spread" style={{ gap: 12, flexWrap: "wrap" }}>
        <div className="msg user" style={{ margin: 0, flex: "1 1 320px" }}>{run.intent && <strong>{run.intent}{run.text ? " · " : ""}</strong>}{run.text || (!run.intent && "自主选题")}</div>
        <div className="row">
          <span role="status" className="research-status" data-chat-kind={pending(run)?"progress":run.status==="succeeded"?"status":"action"}>{states[run.status]}{run.status==="succeeded" && ` · ${run.candidates.length} 个选题`}</span>
          {run.status!=="succeeded" && <button className="btn" disabled={action.busy} onClick={()=>action.run(async()=>{
            await modelSave.flush();
            const result=await cmd(pending(run) ? "stop_free_chat" : "retry_free_chat",{project_id:projectId,turn_id:run.id,expected_attempt:run.attempt,...(pending(run)?{}:{model:selection.model,effort:selection.effort,provider:executor})});if(result.turnId)setSelected(result.turnId);
            await records.reload();
          })}>{pending(run) ? "停止研究" : "继续本轮"}</button>}
        </div>
      </div>
      {run.search&&<TopicSearch search={run.search} cards={run.candidates}/>}
      {run.feedback&&<ResearchEvidence value={run.feedback}/>}
      {!!run.completedCount&&<p className="muted small">已保留 {run.completedCount} 张选题卡，继续时只补缺少的部分。</p>}
      {run.reason && <p className="error">{!run.intent && run.reason.includes("引用")?"这次生成的选题引用了无法核对的资料，请重新研究。":run.reason}</p>}
      {run.candidates.length > 0 && <div className="research-results">
        {run.candidates.map((card,index)=>{
          const key=run.id+"-"+index,code=codes[key] ?? "";
          return <article className="card research-result" data-chat-kind={card.savedCode?"status":"choice"} key={key}>
            <header className="research-result-head">
              <span className="research-result-number">{String(index+1).padStart(2,"0")}</span>
              <h3>{card.title}</h3>
              <TopicRuntimeTag target={card.runtime}/>
            </header>
            <div className="research-columns">
              <section className="research-story">
                <h4>故事正文</h4>
                <p>{card.premise}</p>
              </section>
              <section className="research-analysis">
                <h4>主角为什么这样做</h4>
                <p>{card.motivation}</p>
                <h4>事情怎样一步步变化</h4>
                <p>{card.mechanism}</p>
                {card.notes?.hotspot==="missing" && <p className="research-note">热点说明缺失</p>}
                <Inspiration use={card.hotspotUse} search={run.search}/>
                {card.legacyCitations && <><h4>历史运营说明已隐藏</h4>
                  {card.legacyCitations.map((ref,i)=><p key={i} className="muted small">{ref.work
                    ? `曾参考作品 ${ref.work}，具体平台、观察期及权重未记录。`
                    : `参考 X${ref.external} 已不再提供。`}</p>)}</>}
                <CreativeFeedback value={run.feedback} use={card.feedbackUse} state={card.notes?.feedback}/>
              </section>
              <section className="research-decision">
                <h4>与旧题的差异</h4>
                {card.notes?.comparison==="unavailable" ? <p>本轮没有应查旧题</p> : <>
                  {card.notes?.comparison==="missing" && <p className="research-note">旧题对比缺失</p>}
                  {card.notes?.comparison==="incomplete" && <p className="research-note">旧题对比不完整</p>}
                  {card.nearestCode && <strong>最接近 · {card.nearestCode}</strong>}
                  {card.ideaDifference && <p>创意 · {card.ideaDifference}</p>}
                  {card.plotDifference && <p>情节 · {card.plotDifference}</p>}
                  {card.difference && (!card.ideaDifference || !card.plotDifference) && <p>{card.difference}</p>}
                </>}
                {card.source!=="自主选题" && <><h4>依据 · {card.source}</h4><p>“{card.quote}”</p></>}
                {card.materialNote && <p>{card.materialNote}</p>}
                {card.notes?.material==="missing" && <p className="research-note">指定片段说明不完整</p>}
                <div className="research-save">
                  {card.savedCode ? <b className="ok">已保存到选题池 · {card.savedCode}</b> : <div className="row">
                    <input style={{ flex: 1, minWidth: 110 }} aria-label="选题编号" placeholder="选题编号（自动）" value={code} onChange={e=>setCodes({...codes,[key]:e.target.value})}/>
                    <button className="btn primary" disabled={action.busy} onClick={()=>action.run(async()=>{
                      const saved=await send("accept_research_topic",{project_id:projectId,turn_id:run.id,index,code},[]);
                      await records.reload();await poolChanged();
                      onPick?.({id:saved.topicId,code:saved.code,title:card.title,premise:card.premise,runtime:card.runtime});
                    })}>{onPick?"保存并选用":"保存到选题池"}</button></div>}
                </div>
              </section>
            </div>
          </article>;
        })}
      </div>}
    </div>}
      <ErrorLine error={action.error || modelSave.error}/>{records.error && <p className="error">{records.error}</p>}
  </section>;
}
