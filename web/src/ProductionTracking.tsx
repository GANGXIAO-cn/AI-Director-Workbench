import { blob } from "./api";
import { decisionEvidence } from "./Decisions";
import { rno, Tag, useQuery } from "./ui";
import { FILM_STAGES } from "./workflow";

const labels = Object.fromEntries(FILM_STAGES);
const statusLabels = {
  pending: ["待看图", "amber"], linked: ["已关联", "blue"], assigned: ["制作要求", "blue"],
  verified: ["实图已核验", "green"], limited: ["有限制，可采用", "amber"],
  unverified: ["未核实", ""], defect: ["发现画面问题", "red"],
};
type Item = {
  stage: string; status: keyof typeof statusLabels; whereIds: string[]; sceneIds?: string[];
  reason: string; recordedAt: string; versionId: string; displayNo: number; requirement?: string;
  limitation?: string; usage?: string;
  images?: {name: string; number: number; cardId: string; sha256: string; adoptedBy?: string}[];
};
type Tracking = {
  reportNo?: number; reportVersionId?: string; displayNo?: number; current: boolean; reviewed?: boolean; derived?: boolean;
  decisions: {code: string; text: string; stage: string; scenes: string[]; provided: boolean; active: boolean; evidence: any[]}[];
  notes: {id: string; note: string; sceneIds: string[]; items: Item[]}[];
};

function Requirement({eid,item}: {eid:string; item: Item}) {
  const [status, tone] = statusLabels[item.status] ?? statusLabels.unverified;
  const locations = [...(item.sceneIds ?? []), ...item.whereIds];
  return <li>
    <div className="row"><strong>{labels[item.stage] ?? "待明确阶段"}</strong>
      <Tag tone={tone}>{item.stage !== "asset_design" && item.status === "pending" ? "待核对" : status}</Tag>
      {locations.length > 0 && <span>{[...new Set(locations)].join("、")}</span>}
      <small className="muted">记录于 <a href={`#/e/${eid}/${item.recordedAt}?v=${item.versionId}`} target="_blank" rel="noreferrer">
        {labels[item.recordedAt] ?? "原稿"} {rno(item.displayNo)}</a></small>
    </div>
    {item.requirement && <p>看图要求　{item.requirement}</p>}
    {item.images?.map(image=><div className="muted small" key={image.cardId}>
      {image.cardId} · <a href={blob(image.sha256)} target="_blank" rel="noreferrer">{image.name} 第{image.number}版</a>
      {image.adoptedBy==="director" ? " · 导演已采用" : image.adoptedBy==="workbench" ? " · 工作台已采用" : ""}
    </div>)}
    {item.reason && <p>{item.reason}</p>}
    {item.limitation && !item.reason.includes(item.limitation) && <p>尚不能确认　{item.limitation}</p>}
    {item.usage && !item.reason.includes(item.usage) && <p>采用办法　{item.usage}</p>}
  </li>;
}

export function ProductionTracking({eid, versionId, worksheetKey}: {
  eid: string; versionId?: string; worksheetKey?: string;
}) {
  const {data,error} = useQuery<Tracking>("production_note_status",
    {episode_id:eid, version_id:versionId}, [worksheetKey]);
  if (error) return <p role="alert">无法读取制作依据　{error}</p>;
  if (!data) return <p className="muted small">正在读取制作依据…</p>;
  const worksheet = worksheetKey !== undefined;
  const notes = worksheet ? data.notes.flatMap(n=>{
    const items = n.items.filter(i=>i.stage==="asset_design");
    return items.length || !n.items.length ? [{...n,items}] : [];
  }) : data.notes;
  if (!notes.length && (worksheet || !data.decisions.length)) return null;
  const pending = notes.flatMap(n=>n.items).filter(i=>i.status==="pending" || i.status==="defect").length;
  return <section className="production-tracking" aria-label="制作依据">
    {!worksheet && !!data.decisions.length && <section>
      <h3>导演要求与本稿依据</h3>
      <p className="muted small">{rno(data.displayNo)} · {data.current ? "当前采用稿" : "非当前采用稿"}
        {data.reviewed && " · 本版有独审记录"}。下方分别列出创作时收到的要求和可查到的正文依据。</p>
      {data.decisions.map(d=><article key={d.code}>
        <div className="row"><strong>{d.code} · {labels[d.stage]}</strong><span>{d.scenes.join("、") || "整集"}</span>
          <Tag tone={d.provided ? "blue" : ""}>{d.provided ? (data.derived ? "来源稿已收到" : "已提供给本次创作") : "本次未查到发送记录"}</Tag>
          {!d.active && <Tag>已撤销或替换</Tag>}</div>
        <p>{d.text}</p>
        {d.evidence.flatMap((n,i)=>decisionEvidence(n).map((point,j)=><blockquote key={i+"-"+j}>
          {n.segmentId || point.where || "原稿说明"}　{point.quote || n.reason}</blockquote>))}
      </article>)}
    </section>}
    {!!notes.length && <details open={!worksheet || pending>0}>
      <summary>制作提醒 · {notes.length} 条{pending>0 && " · 待核对 "+pending+" 项"}</summary>
      <p className="muted small">来源　<a href={`#/e/${eid}/stress?v=${data.reportVersionId}`} target="_blank" rel="noreferrer">06 故事审查 {rno(data.reportNo)}</a> · {data.current ? "按当前采用稿列出各项依据" : "只显示这份稿件当时的记录"}</p>
      {notes.map(n=><article key={n.id}>
        <div className="row"><strong>{n.id}</strong><small className="muted">{n.sceneIds.join("、") || "未限定场次"}</small></div>
        <p>{n.note}</p>
        {n.items.length ? <ul>{n.items.map((item,i)=><Requirement eid={eid} item={item} key={i}/>)}</ul> :
          <span className="muted small">尚无可核对的关联记录</span>}
      </article>)}
    </details>}
  </section>;
}
