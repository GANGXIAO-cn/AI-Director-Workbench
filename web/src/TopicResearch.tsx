import { CreativeFeedback, ResearchEvidence, type Evidence, type FeedbackUse } from "./SocialPublisher";
import { ModelPick, useChatModelSave } from "./Project";
import { useState } from "react";
import { ResourceBrowser, type Excerpt } from "./Resources";
import { cmd } from "./api";
import { useDirectorCommand } from "./DirectorFiles";
import { ErrorLine, Modal, PROVIDER_LABEL, useAction, usePoll, useQuery } from "./ui";

import { TopicRuntimeTag, type TopicRuntime } from "./TopicRuntime";

type Candidate = {runtime?:TopicRuntime;title:string;premise:string;mechanism:string;motivation:string;difference:string;source:string;quote:string;savedCode?:string;feedbackUse?:FeedbackUse};
type Run = {completedCount?:number;feedback?:Evidence;id:string;attempt:string;text:string;status:string;reason?:string;provider:string;candidates:Candidate[]};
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
  const records=useQuery<{selection?:{provider:string;model:string|null;effort:string|null};providers:string[];runs:Run[]}>("topic_researches",{project_id:projectId});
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
          <option value="">查看历史研究（{runs.length}）</option>{runs.map(r=><option key={r.id} value={r.id}>{r.text.replace(/\s+/g," ").slice(0,36)}{r.text.length>36?"…":""} · {states[r.status]}</option>)}</select></label>}
      </div>
    </div>
    {browsing&&<Modal width={960} onClose={()=>setBrowsing(false)}><button className="btn" onClick={()=>setBrowsing(false)}>返回选题研究</button>
      <ResourceBrowser kind="knowledge" storyPicker={!!onOriginal} onChoose={part=>{setReference(part);setBrowsing(false);}}/></Modal>}
    {!hidePicker && reference && <ResearchReference reference={reference} replace={()=>setBrowsing(true)} clear={()=>setReference(null)}/>}
    {reference&&onOriginal&&<button className="btn primary" disabled={action.busy} onClick={()=>action.run(()=>onOriginal(reference))}>按原文改编</button>}
    <div className="topic-research-input">
      <textarea aria-label="你想拍什么？（选填）" rows={2} value={direction} onChange={e=>setDirection(e.target.value)} placeholder="你想拍什么？（选填）例如：做 3 个长篇选题，每条 4 分钟，围绕一个误会展开"/>
    </div>
    <div className="row topic-research-controls"><label className="row"><span className="muted small">选题数量</span><select value={countChoice} onChange={e=>setCountChoice(e.target.value)}>
      <option value="">按文字要求（默认 3 个）</option>
      {[1,2,3,4,5,6,8,10].map(n=><option key={n} value={n}>{n} 个</option>)}
      <option value="custom">自定义</option></select></label>
      {countChoice==="custom" && <label className="row"><span className="muted small">自定义数量</span><input style={{ width: 84 }} type="number" min="1" step="1" value={customCount} onChange={e=>setCustomCount(e.target.value)}/></label>}
      <ModelPick onCommit={modelSave.commit} label="使用的 AI" catalog={modelCatalog.data} provider={executor} sel={selection} setSel={setSelection} setProvider={(p:string)=>{setProvider(p);setSelection({model:null,effort:null});}}/>
      <button className="btn primary" style={{ marginLeft: "auto" }} disabled={action.busy || !executor} onClick={()=>action.run(async()=>{
        const count=countChoice ? Number(countChoice==="custom" ? customCount : countChoice) : undefined;
        if (count!==undefined && (!Number.isSafeInteger(count) || count<1)) throw new Error("选题数量须为正整数");
        await modelSave.flush();
        const result=await send("start_topic_research",{project_id:projectId,candidate_count:count,direction:direction.trim() || (reference ? "根据所选原文片段和项目设定提出备选题，说明借鉴之处。若片段只有书目信息，请说明依据不足。" : "结合项目已有资料，自主提出不同的选题供我挑选，逐题推荐合适的篇幅和成片时长。"),model:selection.model,effort:selection.effort,provider:executor,...(reference?{reference:{path:reference.path,sha256:reference.sha256,offset:reference.offset,spanLength:Array.from(reference.text).length,reason:reference.reason}}:{})},[]);
        setSelected(result.turnId);setDirection("");await records.reload();
      })}>{reference?"参考这段内容想新题":"生成选题"}</button></div>
    {run&&<div className="topic-research-run">
      <div className="spread" style={{ gap: 12, flexWrap: "wrap" }}>
        <div className="msg user" style={{ margin: 0, flex: "1 1 320px" }}>{run.text}</div>
        <div className="row">
          <span role="status" className="research-status" data-chat-kind={pending(run)?"progress":run.status==="succeeded"?"status":"action"}>{states[run.status]}{run.status==="succeeded" && ` · ${run.candidates.length} 个选题`}</span>
          {run.status!=="succeeded" && <button className="btn" disabled={action.busy} onClick={()=>action.run(async()=>{
            await modelSave.flush();
            const result=await cmd(pending(run) ? "stop_free_chat" : "retry_free_chat",{project_id:projectId,turn_id:run.id,expected_attempt:run.attempt,...(pending(run)?{}:{model:selection.model,effort:selection.effort,provider:executor})});if(result.turnId)setSelected(result.turnId);
            await records.reload();
          })}>{pending(run) ? "停止研究" : "重新研究"}</button>}
        </div>
      </div>
      {run.feedback&&<ResearchEvidence value={run.feedback}/>}
      {!!run.completedCount&&<p className="muted small">已保留 {run.completedCount} 张选题卡，继续时只补缺少的部分。</p>}
      {run.reason && <p className="error">{run.reason.includes("引用")?"这次生成的选题引用了无法核对的资料，请重新研究。":run.reason}</p>}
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
                <CreativeFeedback value={run.feedback} use={card.feedbackUse}/>
              </section>
              <section className="research-decision">
                <h4>与旧题的差异</h4>
                <p>{card.difference}</p>
                <h4>依据 · {card.source}</h4>
                <p>“{card.quote}”</p>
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
