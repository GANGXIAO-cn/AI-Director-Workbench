import { useState } from "react";
import { useQuery } from "./ui";

type Waiting = {card:string; requires:string};
type Problem = {message:string; owner:string; status:string};
type Check = {
  attempt:number; count:number; passed:boolean; sent:boolean; phase:string;
  used?:number; limit?:number; remaining?:number; allowed?:boolean;
  expected?:number; missingCount?:number; received?:number; checked?:number; waitingCount?:number;
  reason?:string; progress?:string; problems?:Problem[]; resolved?:string[]; waiting?:Waiting[];
};
type Report = {groups:{label:string;rows:Check[]}[]; incomplete:boolean};
const owners:Record<string,string> = {
  writer:"作家补交", identity:"先核对指向", scope:"先确认范围", expert:"原专家核对",
  system:"系统核对", external:"等待原回执", role:"原任务"
};
const states:Record<string,string> = {pending:"仍待处理", new:"新发现", unverified:"待核实"};

function Counts({row}:{row:Check}) {
  if (row.received === undefined) return null;
  return <div>实收 {row.received} 张，已检查 {row.checked} 张
    {row.expected !== undefined && <> · 明确点名 {row.expected} 张，缺交 {row.missingCount} 张</>}
    {!!row.waitingCount && <> · 等待上游 {row.waitingCount} 处</>}
  </div>;
}

function WaitingList({items}:{items?:Waiting[]}) {
  if (!items?.length) return null;
  return <ul>{items.map((item,i)=><li key={i}>{item.card} 等待 {item.requires}，不为这条等待另派返修</li>)}</ul>;
}

export function AssetFindings({check,errors}:{check?:{
  received:number; checked:number; expected?:string[]; missing?:string[]; waiting:Waiting[];
  canRepair:boolean; issues:Problem[];
};errors:string[]}) {
  const list = check?.issues?.length ? check.issues : errors.map(message=>({message,owner:""}));
  const render = (p:{owner:string;message:string},i:number)=><li key={i}>{owners[p.owner] && <b>{owners[p.owner]} · </b>}{p.message}</li>;
  return <>
    {check && <p>实收 {check.received} 张，已检查 {check.checked} 张
      {check.expected && <> · 明确点名 {check.expected.length} 张，缺交 {check.missing?.length ?? 0} 张</>}
    </p>}
    <ul>{list.slice(0,3).map(render)}</ul>
    {list.length > 3 && <details><summary>展开其余 {list.length - 3} 条</summary><ul>{list.slice(3).map(render)}</ul></details>}
    <WaitingList items={check?.waiting}/>
    {check && !check.canRepair && <p>请先核对上面的依据或指向。已保留原稿，尚未发出补正请求。</p>}
  </>;
}

// This panel has no write commands. The activity log requests counts only.
export function CorrectionChecks({runId,summary=false,status}:{runId?:string;summary?:boolean;status?:string}) {
  const [open,setOpen]=useState(false);
  const report = useQuery<Report>(open && runId ? "run_checks" : null,{run_id:runId,summary},[status]);
  if (!runId) return null;
  return <details className="small" onToggle={e=>setOpen(e.currentTarget.open)}>
    <summary>{summary?"查看补正次数":"查看收稿与补正明细"}</summary>
    {open && <>
      {report.error ? <p>暂时读不到检查记录，原操作不受影响。</p> : !report.data ? <p>正在读取检查记录…</p> :
        <>
          {report.data.incomplete && <p>部分记录无法核对，未计为通过。</p>}
          {!report.data.groups.length && <p>本次暂无可核对的明细，请以当前任务状态为准。</p>}
          {report.data.groups.map((group,i)=><div key={i}>
            {group.label ? <b>{group.label}</b> : report.data!.groups.length > 1 && <b>第 {i+1} 组</b>}
            {group.rows.map(row=><div className="card" key={row.attempt}>
              <b>第 {row.attempt} 份回稿 · {row.passed?"本次检查通过":row.count ? row.count+" 项待核对":"检查未完成"}</b>
              <Counts row={row}/>
              {row.used !== undefined && <div>自动补正已用 {row.used} / {row.limit} 次{row.sent?" · 已发出下一次补正":""}</div>}
              {!summary && <>
                {row.reason && !row.passed && <div>{row.allowed && !row.sent ? "本轮未查到后续派发记录" : row.reason}</div>}
                {row.progress && row.progress!==row.reason && <div>{row.progress}</div>}
                {!!row.problems?.length && <ul>{row.problems.map((p,n)=><li key={n}>
                  {states[p.status] ? states[p.status]+" · " : ""}{owners[p.owner]??"待核对"} · {p.message}
                </li>)}</ul>}
                {!!row.resolved?.length && <details><summary>已复核通过 {row.resolved.length} 项</summary>
                  <ul>{row.resolved.map((msg,n)=><li key={n}>{msg}</li>)}</ul></details>}
                <WaitingList items={row.waiting}/>
              </>}
            </div>)}
          </div>)}
        </>}
    </>}
  </details>;
}
