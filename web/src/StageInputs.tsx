import { Drawer } from "./Drawer";
import { ProductionTracking } from "./ProductionTracking";
import { useState } from "react";
import { blob } from "./api";
import { Modal, rno, useQuery } from "./ui";
import { FILM_STAGES } from "./workflow";

type Entry = {name:string; role:string; sha256:string; bytes:number; runId:string;
  upstreamVersion?: {display_no:number; stage:string}};
type Group = {key:string; label:string; items:Entry[]};

function groupLabel(group:Group) {
  if (group.key!=="decisions") return group.label;
  if (group.items.every(item=>item.role==="director_decisions")) return group.label;
  return group.items.some(item=>item.role==="director_decisions") ? "导演要求与决定" : "导演要求";
}

function upstream(entry: Entry) {
  const v = entry.upstreamVersion;
  return v ? (FILM_STAGES.find(([k])=>k===v.stage)?.[1].slice(3) ?? v.stage)+" "+rno(v.display_no) : "";
}

function InputDrawer({item, close}:{item:Entry; close:()=>void}) {
  const query = useQuery("input_text", {run_id:item.runId, sha256:item.sha256});
  return <Drawer label={item.name} close={close}>
    {query.error && <p role="alert">{query.error}</p>}
    {query.data?.image ? <img src={blob(item.sha256)} alt={item.name}/> : <pre>{query.data?.text}</pre>}
  </Drawer>;
}

export function InputGroups({groups}:{groups:Group[]}) {
  const [item, select] = useState<Entry|null>(null);
  return <>{groups.map(g=><section key={g.key}><h4>{groupLabel(g)}</h4><ul>{g.items.map((entry,i)=><li key={i}>
    <button className="link" onClick={()=>select(entry)}>{entry.name}</button> {upstream(entry)} · {entry.bytes} 字节
    {' '}<a href={blob(entry.sha256)} download={entry.name} title={entry.sha256}>下载</a>
  </li>)}</ul></section>)}
    {item && <InputDrawer item={item} close={()=>select(null)}/>}
  </>;
}

export function StageInputs({eid,versionId,art,close}:{eid:string;versionId:string;art:any;close:()=>void}) {
  const {data,error}=useQuery("version_inputs",{version_id:versionId});
  const groups:Group[]=data?.groups ?? [];
  const version=art.versions.find(v=>v.id===versionId);
  const summary = !data ? "读取中…" : groups.length ? "本稿读取了："+groups.map(g=>{
    const versions=g.items.map(upstream).filter(Boolean);
    return groupLabel(g)+" "+g.items.length+" 份"+(versions.length?"（"+versions.join("、")+"）":"");
  }).join(" · ") : "无创作任务输入";
  return <Modal onClose={close} width={760}>
    <div className="spread" style={{ marginBottom: 10 }}>
      <h2 style={{ margin: 0 }}>本步用了什么</h2>
      <button className="btn" onClick={close}>关闭</button>
    </div>
    <div className="muted small" style={{ marginBottom: 14 }}>{summary}</div>
    {error && <p role="alert">{error}</p>}
    {data?.derivedFrom && <p className="small">手工编辑，基于 {rno(data.derivedFrom.display_no)}；下列为其起草时读取的内容。</p>}
    <ProductionTracking eid={eid} versionId={versionId}/>
    <InputGroups groups={groups}/>
    {version?.content.supplements?.map((s,i)=><p key={i}>本稿新报制作补充 · {s.subject} · {s.statement} · {s.scenes?.join("、")}</p>)}
  </Modal>;
}
