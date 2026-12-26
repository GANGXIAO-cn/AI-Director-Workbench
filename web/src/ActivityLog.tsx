import { useState } from "react";
import { ScrollText } from "lucide-react";
import { CorrectionChecks } from "./CorrectionChecks";
import { Modal, useQuery } from "./ui";

type ApiReceipt = {
  clientRequestId: string; requestId?: string; status?: number; responseHeadersMs?: number; responseCompleteMs?: number;
  timeoutPhase?: string; transportError?: string; elapsedMs?: number;
  streaming?: boolean; firstEventMs?:number; firstTextMs?:number; lastEventMs?:number; outputChars?:number;
  startedAt?:number; model?:string; reportedModel?:string; effort?:string; serviceTier?:string;
  totalMs?:number; lastTextMs?:number; textDurationMs?:number;
  background?:boolean; acceptedMs?:number; responseStatus?:string; recovering?:boolean; recovered?:boolean;
  retrievalCount?:number; retrieveStatus?:number; disconnectedMs?:number;
  waitingResult?:boolean; retrieved?:boolean; resultWaitMs?:number;
  usage?:{prompt_tokens?:number;completion_tokens?:number;total_tokens?:number;
    prompt_tokens_details?:{cached_tokens?:number;cache_write_tokens?:number};
    completion_tokens_details?:{reasoning_tokens?:number}}; errorPhase?:string;
};
type Receipt = {id:string;project:string;episode:string|null;batch:string|null;time:number|null;label:string;
  status:string;reason:string;needsReconcile:boolean;hasPrivateDetail:boolean;hasChecks?:boolean;apiReceipts?:ApiReceipt[]};
const warning="请先核对通道回执。此时重发可能重复扣费。";
const date=(time:number|null)=>time===null ? "时间未记录" : new Date(time*1000).toLocaleString();
const timeoutLabels: Record<string,string> = {
  connection_pool:"等待可用连接超时", connect:"连接 API 超时", send_request:"发送请求超时",
  response_headers:"等待响应头超时", response_body:"读取回包超时", response_stream:"接收流式结果超时",
};
const duration = (ms:number) => ms < 1000 ? `${ms} 毫秒` : ms < 60000
  ? `${+(ms / 1000).toFixed(2)} 秒` : `${Math.floor(ms / 60000)} 分 ${+((ms % 60000) / 1000).toFixed(2)} 秒`;

function apiReceiptSummary(trace:ApiReceipt) {
  const fields:string[] = [];
  if (trace.startedAt !== undefined) fields.push(`开始 ${date(trace.startedAt)}`);
  if (trace.model) fields.push(`所选模型 ${trace.model}`);
  if (trace.reportedModel) fields.push(`服务方报告模型 ${trace.reportedModel}`);
  if (trace.effort) fields.push(`推理强度 ${({low:"低",medium:"中",high:"高"} as Record<string,string>)[trace.effort]??trace.effort}`);
  fields.push(`实际服务档位 ${trace.serviceTier??"未提供／未记录"}`);
  if (trace.totalMs !== undefined) fields.push(`本次调用总耗时 ${duration(trace.totalMs)}`);
  if (trace.background) fields.push("后台任务（断线后查询原任务，不重新生成）");
  if (trace.acceptedMs !== undefined) fields.push(`取得任务编号 ${duration(trace.acceptedMs)}`);
  if (trace.waitingResult) fields.push("正在等待后台任务完成");
  if (trace.resultWaitMs !== undefined) fields.push(`受理至取回结果 ${duration(trace.resultWaitMs)}`);
  if (trace.recovering) fields.push("正在查询原任务结果");
  if (trace.recovered) fields.push("已通过查询取回原任务结果");
  if (trace.retrievalCount !== undefined) fields.push(`原任务查询 ${trace.retrievalCount} 次`);
  if (trace.status !== undefined) fields.push(`HTTP ${trace.status}`);
  if (trace.responseHeadersMs !== undefined) fields.push(`收到响应头 ${duration(trace.responseHeadersMs)}`);
  if (trace.streaming) fields.push("流式接收");
  else if (trace.streaming === false) fields.push("非流式，完成后一次取回");
  if (trace.firstEventMs !== undefined) fields.push(`首次返回 ${duration(trace.firstEventMs)}`);
  if (trace.firstTextMs !== undefined) fields.push(`等待首段正文 ${duration(trace.firstTextMs)}`);
  if (trace.textDurationMs !== undefined) fields.push(`首段至末段正文 ${duration(trace.textDurationMs)}`);
  if (trace.outputChars !== undefined) fields.push(`已收到 ${trace.outputChars} 字符`);
  if (trace.usage?.prompt_tokens !== undefined) fields.push(`输入 ${trace.usage.prompt_tokens} Token`);
  if (trace.usage?.completion_tokens !== undefined) fields.push(`输出（含推理）${trace.usage.completion_tokens} Token`);
  const reasoning=trace.usage?.completion_tokens_details?.reasoning_tokens;
  fields.push(`其中推理 ${reasoning===undefined?"未提供／未记录":`${reasoning} Token`}`);
  const cached=trace.usage?.prompt_tokens_details?.cached_tokens;
  fields.push(`缓存命中 ${cached===undefined?"未提供／未记录":`${cached} Token`}`);
  const written=trace.usage?.prompt_tokens_details?.cache_write_tokens;
  if (written !== undefined) fields.push(`缓存写入 ${written} Token`);
  if (trace.usage?.total_tokens !== undefined) fields.push(`合计 ${trace.usage.total_tokens} Token（推理已计入）`);
  if (trace.responseCompleteMs !== undefined) fields.push(`读完回包 ${duration(trace.responseCompleteMs)}`);
  if (trace.timeoutPhase) fields.push(timeoutLabels[trace.timeoutPhase] ?? "请求超时");
  else if (trace.transportError) fields.push(({response_headers:"等待响应头时连接中断",response_body:"读取回包时连接中断",response_stream:"接收流式结果时连接中断",response_retrieve:"查询原任务时连接中断"} as Record<string,string>)[trace.errorPhase??""]??"请求传输异常");
  if (trace.disconnectedMs !== undefined) fields.push(`连接中断发生于 ${duration(trace.disconnectedMs)}`);
  if (trace.elapsedMs !== undefined) fields.push(`失败前已用时 ${duration(trace.elapsedMs)}`);
  fields.push(`请求编号 ${trace.clientRequestId}`);
  if (trace.requestId) fields.push(`服务方请求编号 ${trace.requestId}`);
  return fields.join(" · ");
}

export function ActivityLog({projects,current}:{projects:{id:string;name:string}[];current?:string}) {
  const [open,setOpen]=useState(false);
  return <><button className="btn activity-open" onClick={()=>setOpen(true)}><ScrollText size={16} aria-hidden="true"/>执行日志</button>
    {open && <LogPanel projects={projects} initial={current||""} close={()=>setOpen(false)}/>}</>;
}

function LogPanel({projects,initial,close}:{projects:{id:string;name:string}[];initial:string;close:()=>void}) {
  const [project,setProject]=useState(initial);
  const [page,setPage]=useState(0);
  const [copied,setCopied]=useState(false);
  const [manual,setManual]=useState("");
  const log=useQuery<{items:Receipt[];hasMore:boolean}>("activity_log",{project_id:project||null,offset:page*40});
  function clearCopy() {setCopied(false);setManual("");}
  async function copy() {
    const value=(log.data?.items??[]).flatMap(r=>[
      [date(r.time),r.label,r.status,r.reason,"记录 "+r.id,r.hasPrivateDetail?"原始诊断已隐藏":"",
        r.needsReconcile?warning:""].filter(Boolean).join(" · "),
      ...(r.apiReceipts??[]).map(apiReceiptSummary),
    ]).join("\n");
    clearCopy();
    try {await navigator.clipboard.writeText(value);setCopied(true);}
    catch {setManual(value);}
  }
  return <Modal width={820} onClose={close}><div className="spread"><h2>执行日志</h2><button className="btn" onClick={close}>关闭日志</button></div>
    <div className="row"><select aria-label="日志项目" value={project} onChange={e=>{setProject(e.target.value);setPage(0);clearCopy();}}>
      <option value="">全部项目</option>{projects.map(p=><option key={p.id} value={p.id}>{p.name}</option>)}</select>
      <button className="btn" onClick={()=>{clearCopy();void log.reload();}}>刷新日志</button>
      <button className="btn" disabled={!log.data?.items.length} onClick={copy}>复制本页脱敏日志</button>{copied&&<span role="status">已复制</span>}</div>
    {manual&&<label>手动复制脱敏日志<textarea readOnly value={manual} onFocus={e=>e.target.select()}/></label>}
    {log.error && <p className="error">{log.error}</p>}
    {!log.data && !log.error && <p>正在读取日志…</p>}
    {log.data?.items.length===0 && <p>尚无执行记录。</p>}
    {log.data?.items.map(r=><article className="card activity-row" key={r.id}>
      <div className="spread"><b>{r.label} · {r.status}</b><small>{date(r.time)}</small></div>
      <p>{r.reason}</p>{r.needsReconcile&&<p className="amber">{warning}</p>}
      {r.hasChecks && <CorrectionChecks runId={r.id} summary status={r.status}/>}
      {!!r.apiReceipts?.length && <details><summary>API 调用记录</summary>
        {r.apiReceipts.map(trace=><p className="small" key={trace.clientRequestId}>{apiReceiptSummary(trace)}</p>)}
      </details>}
      <div className="row muted tiny">{projects.find(p=>p.id===r.project)?.name} · 记录 {r.id.slice(0,8)}
        {r.hasPrivateDetail && <span>原始诊断已隐藏</span>}
        {r.batch&&r.episode&&<a className="btn" href={`#/e/${r.episode}/assets?batch=${r.batch}`} onClick={close}>查看批次回执</a>}</div>
    </article>)}
    {(page>0||log.data?.hasMore)&&<div className="row"><button className="btn" disabled={!page} onClick={()=>{setPage(page-1);clearCopy();}}>上一页</button>
      <span>第 {page+1} 页</span><button className="btn" disabled={!log.data?.hasMore} onClick={()=>{setPage(page+1);clearCopy();}}>下一页</button></div>}
  </Modal>;
}
