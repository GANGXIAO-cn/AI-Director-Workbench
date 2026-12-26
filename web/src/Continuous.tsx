import { AssetRetry } from "./AssetRetry";
import {directorText} from "./topics";
import { useState } from "react";
import { createPortal } from "react-dom";
import { CorrectionChecks } from "./CorrectionChecks";
import { ModelReply } from "./ModelReply";
import { ContinuousRecoveryNote } from "./ContinuousRecovery";
import { ProjectMethodSync } from "./UploadedMethods";
import { cmd } from "./api";
import { ErrorLine, Modal, useAction, PROVIDER_LABEL } from "./ui";
import { FILM_STAGES } from "./workflow";

// Map only the diagnostic's segment prefix. Source references in the message keep their numbers.
export function segmentMessage(message:string, progress?:{current:string;displayId?:string}) {
  if (!message || !progress?.displayId || !progress.current) return message;
  const offset = message.startsWith("09 ") ? message.indexOf("：") + 1 : 0;
  if (!message.startsWith(progress.current + "：", offset)) return message;
  return message.slice(0,offset) + progress.displayId + message.slice(offset + progress.current.length);
}

export function ContinuousStatus({data,error,reload}:{data:any;error:string|null;reload:()=>void|Promise<void>}) {
  const act=useAction();
  const [showAdjustment,setShowAdjustment]=useState(false);
  const [requestedResume,setRequestedResume]=useState<string|null>(null);
  if(!data) return error?<ErrorLine error={{message:error}}/>:null;
  const run=data.run;
  const gridRetry=run?.state==="failed" ? data.gridRetry : null;
  const retryGrid=()=>act.run(async()=>{
    await cmd("resume_continuous",{continuous_id:run.id,retry_image_request:gridRetry.requestId,command_id:`grid-retry:${gridRetry.requestId}`});
    await reload();
  });
  const resubmitUnknown=run?.state==="failed" && data.execution?.canResubmitUnknown;
  const unknownReason=data.execution?.reason==="用户停止"?"任务已停止，未取得完整回包。":"连接中断，未取得完整回包。";
  const resubmit=()=>act.run(async()=>{
    await cmd("retry_run",{run_id:data.execution.id,resubmit_unknown:true,command_id:`resubmit-unknown:${data.execution.id}`});
    await cmd("resume_continuous",{continuous_id:run.id});
    await reload();
  });
  const execute=(name:string,target_stage="stress")=>act.run(async()=>{await cmd(name,run && name!=="start_continuous"?{continuous_id:run.id,...(name==="resume_continuous" && run.cursor?.expertRuleHold?{expected_hold:run.cursor.expertRuleHold}:{})}:{episode_id:data.episodeId,target_stage});await reload();});
  const resumeStopped=()=>act.run(async()=>{
    const id=data.execution?.id;
    await cmd("resume_continuous",{continuous_id:run.id,...(id?{expected_run_id:id,command_id:`resume-stopped:${run.id}:${id}:${run.updated_at}`}:{})});
    await reload();
  });
  const stage=({assets:"07 出图",delivery:"交付核验",publish:"发布文案",package:"H3 出包"} as Record<string,string>)[run?.cursor?.stage]??FILM_STAGES.find(([s])=>s===run?.cursor?.stage)?.[1]??"01 故事方向";
  const progress=run?.cursor?.progress;
  const imaging=["images","image_review","image_fix"].includes(run?.cursor?.phase);
  const requests: {provider:string;model:string;state:string;n:number}[]=data.imageProgress?.requests??[];
  const channelNames:Record<string,string>={"openai-image-api":"OpenAI 图片 API"};
  const requestStates:Record<string,string>={succeeded:"已出图",submitted:"生成中",pending:"排队中",failed:"失败",unknown:"结果待核实",confirmed_not_executed:"确认未执行"};
  const switched=run?.cursor?.queue?.includes(run?.cursor?.runId)?run?.cursor?.formatSwitches?.[run?.cursor?.runId]:null;
  const segProg=data.execution?.segmentProgress;
  const promptFailure=run?.state==="failed" && run.cursor?.stage==="prompts" &&
    data.execution?.reason==="分段提示词校验失败" && ["create","revise","parallel"].includes(data.execution.purpose);
  const resumePrompt=()=>act.run(async()=>{
    const id=data.execution.id;
    await cmd("resume_continuous",{continuous_id:run.id,expected_run_id:id,command_id:`resume-prompt:${run.id}:${id}`});
    setRequestedResume(id);
    await reload();
  });
  const checkingPrompt=(promptFailure && requestedResume===data.execution.id) ||
    (run?.state==="running" && run.cursor?.stage==="prompts" && data.execution?.id &&
      run.cursor.recheckPromptRun===data.execution.id && data.execution.reason==="分段提示词校验失败");
  const resumedPrompt=data.execution?.id && run?.cursor?.promptResumeRun===data.execution.id;
  const segReview=data.execution?.purpose==="review";
  const isSceneUnit=segProg?.unit==="scene";
  const segAction=segProg && run?.state==="running" && ["draft","repair","review","plan_review"].includes(run?.cursor?.phase)
    ? `${isSceneUnit?"分场独审":segReview?"分段独审":"分段进度"} ${segProg.done}/${segProg.total} ${isSceneUnit?"场":"段"} · ${segProg.done>=segProg.total?"正在汇总":(segReview?"正在审 ":"正在写 ")+(segProg.displayId??segProg.current)}`
    : null;
  const action=segAction || (run?.cursor?.phase==="verify"?"核对并写入正式图文包":run?.cursor?.phase==="plan_review"?"分镜定稿独审":run?.cursor?.phase==="image_review"?"整集图片统一审核":run?.cursor?.phase==="image_fix"?"按整集审核意见修图":switched?(switched.from===switched.to?"原模型正在修正回包":`换 ${PROVIDER_LABEL[switched.to]??switched.to} 重试 · 正在生成`):run?.cursor?.phase==="judgment"?(run.cursor.judgmentKind || "正在判断"):run?.cursor?.waitingRun?"正在生成，完成后自动继续":run?.cursor?.phase==="images"?`素材已采用 ${data.imageProgress?.adopted??progress?.current??0}/${data.imageProgress?.total??progress?.total??0} 项`:run?.cursor?.phase==="review"?`${stage}独立评审`:run?.cursor?.phase==="repair"?"返修":run?.cursor?.phase==="judgment"?(run.cursor.judgmentKind==="素材用途匹配"?"正在匹配素材用途":run.cursor.judgmentKind || "正在判断"):"起草与检查");
  // 实测 124：显示本步已用时间（阶段开始或最近一次恢复运行起算），不是从创建起的总时长。
  const since=run?Math.max(run.cursor?.stageStartedAt ?? 0, run.cursor?.resumedAt ?? 0) || run.created_at:0;
  const elapsed=run?Math.max(0,Math.floor(Date.now()/1000-since)):0;
  const clock=`${Math.floor(elapsed/60).toString().padStart(2,"0")}:${(elapsed%60).toString().padStart(2,"0")}`;
  // 实测 133：操作按钮并排一行，避免状态条变高后把图片选择卡挤出面板。
  const endButton=run && !["done","cancelled","failed"].includes(run.state)?<button className="btn ghost" disabled={act.busy} onClick={()=>execute("cancel_continuous")}>结束连续制作</button>:null;
  const issues=(data.issues??[]).filter((i:any)=>['provisional','missing','accepted'].includes(i.state));
  return <section className="continuous-status" aria-label="连续制作进度">
    {imaging && data.imageProgress && <div className="small"><b>本集累计出图请求</b>{requests.length?Array.from(new Set(requests.map(r=>r.provider+" · "+r.model))).map(key=>{const rows=requests.filter(r=>r.provider+" · "+r.model===key);return <p key={key}>{channelNames[rows[0].provider]??rows[0].provider} · {rows[0].model} · {rows.map(r=>(requestStates[r.state]??r.state)+" "+r.n).join("，")}</p>;}):<p>尚未发起请求</p>}{data.imageProgress.latestError && <p>最近一次出图错误 · {data.imageProgress.latestError.title ?? "图片请求"} · {data.imageProgress.latestError.error}</p>}</div>}
    {data.execution && !imaging && <ModelReply provider={data.execution.provider} model={data.execution.reported_model} requestedModel={data.execution.requested_model}><span className="tiny muted">{run?.state==="running"?"当前任务":"最近任务"} · {run?.cursor?.phase==="judgment"?run.cursor.judgmentKind:data.execution.purpose==="revise"?"新返修任务":data.execution.purpose==="create"?"起草任务":"检查任务"}{data.execution.status==="succeeded"?" · 回包已保存":data.execution.status==="failed"?" · 执行失败":""}</span></ModelReply>}
    {checkingPrompt ? <p role="status">正在核对已保存的分段，尚未重新派单。</p> :
      resumedPrompt && <p role="status">{data.execution.status==="queued" ? "补正任务已排队。" :
        data.execution.status==="running" ? "已重新派单，正在补正未完成段。" :
        data.execution.status==="failed" ? "已重新派单，本次补正未通过。" :
        data.execution.status==="succeeded" ? "补正稿已保存。" : null}</p>}
    {data.expert&&<p className="small continuous-expert">专家：{PROVIDER_LABEL[data.expert.provider]??data.expert.provider} · {data.expert.model??"默认型号"}</p>}
    {run?.cursor.expertUnavailable&&<p className="small">专家不可用，按现有流程处理 · <a href="#/sys/executors">连接设置</a></p>}
    {!!issues.length&&<details><summary>未解决 {issues.filter((i:any)=>i.state==='provisional').length} 条 · 缺项 {issues.filter((i:any)=>i.state==='missing').length} 项</summary>
      {issues.map((i:any)=><div key={i.id}><b>{i.title} · {i.state==='accepted'?'导演已接受':i.state==='missing'?'缺项':'AI 暂用，未解决'}</b><p>{i.text}</p>
        {i.state==='provisional'&&<button className="btn" disabled={act.busy} onClick={()=>act.run(async()=>{await cmd('accept_material_issue',{issue_id:i.id});await reload();})}>保留这个问题</button>}
        <a className="btn" href={`#/e/${data.episodeId}/assets`}>查看素材</a></div>)}
    </details>}
    {run?.mode==="fix" && run.cursor.fixStatus && <p>{run.cursor.fixStatus}</p>}
    {data.skipVideoGeneration && data.textDelivered && (!run || ["done","cancelled"].includes(run.state))?
      <p>交付核验已完成 · 不生成视频。<a href={`#/e/${data.episodeId}/delivery`}>查看图文交付</a></p>:
      run?.state==="done" && run.target_stage==="delivery"?<p>{run.reason}</p>:!run || ["done","cancelled"].includes(run.state)?<>
      {run && <p>{run.reason}</p>}
      <b className="continuous-start-title">交给 AI 往下做</b>
      <div className="continuous-start">
        <button className="btn" disabled={act.busy} onClick={()=>execute("start_continuous")}>继续做到 06 故事审查</button>
        <button className="btn primary" disabled={act.busy} onClick={()=>execute("start_continuous","delivery")}>{data.skipVideoGeneration?"继续到 11 交付核验":"继续到精剪"}</button>
      </div>
      <p className="muted small">{data.skipVideoGeneration?"完成 11 后可下载图文包，可自行生成和剪辑。":"选定目标后，专家自动选稿、审片并推进到目标阶段。"}</p>
      {data.methodNotice && <div><p>{data.methodNotice}</p><details><summary>查看本集方法</summary>{FILM_STAGES.slice(0,6).map(([stage])=><ProjectMethodSync key={stage} pid={data.projectId} eid={data.episodeId} stage={stage}/>)}</details></div>}
    </>:run.state==="running"?<>
      <p>专家自动推进 · {stage} · {action} · 本步已用 {clock}</p>
      <div className="row continuous-actions"><button className="btn" disabled={act.busy || !!run.pause_requested} onClick={()=>execute("pause_continuous")}>{run.pause_requested?"本次调用结束后暂停":"暂停"}</button>{endButton}</div>
    </>:<>
      <p>{gridRetry?run.reason:resubmitUnknown?unknownReason+"当前接口无法查询原请求。会沿用已保存的分段，补发会创建新请求，原请求是否计费仍未知。":segmentMessage(run.reason,segProg)}</p>
      {data.execution?.id && !imaging && !gridRetry && <>
        {run.state==="failed" && !resubmitUnknown && <p className="small">可直接沿用原模型和通道。恢复时先核对已保存的内容，只续做未完成项。</p>}
        <CorrectionChecks runId={data.execution.id} status={data.execution.status}/>
      </>}
      {gridRetry&&<p className="small">沿用原图和修图提示词，只补发一次。未取回的图不计新版，旧请求是否计费仍未知。</p>}
      {data.assetRetries?.length ? <AssetRetry panel reload={reload} offer={{episodeId:data.episodeId,continuousId:run.id,images:data.assetRetries}}/>
        : <ContinuousRecoveryNote run={run} all/>}{run.cursor?.productHold && <details><summary>查看专家暂停依据</summary>
        <p>受影响的画面 · {run.cursor.productHold.decision.sceneQuote}</p>
        <p>已核对 · {run.cursor.productHold.decision.checkedInputs}</p>
        <p>替代拍法 · {run.cursor.productHold.decision.alternatives}</p>
        <p>补充后继续 · {run.cursor.productHold.decision.needed}</p>
      </details>}<div className="row continuous-actions">{run.cursor?.productHold && run.state==="waiting_external" &&
        <button className="btn" disabled={act.busy} onClick={()=>execute("pause_continuous")}>保持手动暂停</button>}
        {gridRetry?<button className="btn primary" disabled={act.busy} onClick={retryGrid}>仅补发 {gridRetry.segment} 九宫格修图并继续</button>:
          run.state==="failed" && !data.assetRetries?.length && <button className="btn primary" disabled={act.busy || !!checkingPrompt} onClick={resubmitUnknown?resubmit:promptFailure?resumePrompt:resumeStopped}>{resubmitUnknown?"补发未完成请求并继续":"从已有稿件恢复"}</button>}
        {run.state==="paused"&&<button className="btn primary" disabled={act.busy} onClick={()=>execute("resume_continuous")}>{run.cursor?.expertRuleHold?"放行当前版本并继续":"恢复我的任务"}</button>}{endButton}</div>
    </>}
    {run?.cursor.kickoffAdjustment && <>
      <button className="btn ghost" onClick={()=>setShowAdjustment(true)}>查看开工调整</button>
      {showAdjustment && createPortal(<Modal onClose={()=>setShowAdjustment(false)}>
        <div className="spread"><h2>开工调整</h2><button className="btn" onClick={()=>setShowAdjustment(false)}>关闭</button></div>
        {(["before","after"] as const).map(key=><section key={key}><h3>{key==="before"?"调整前":"调整后"}</h3>
          <p className="chat-prose">{directorText(run.cursor.kickoffAdjustment[key])}</p></section>)}
      </Modal>,document.body)}
    </>}
    <ErrorLine error={act.error}/>
  </section>;
}

export function ContinuousChoice({run,eid,pid,onCompare,reload}:{run:any;eid:string;pid:string;onCompare:(route:string)=>void;reload:()=>void|Promise<void>}) {
  return null;
}
