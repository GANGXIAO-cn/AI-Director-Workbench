export type Rework = {
  number:number;
  change:string;
  review?:{reason?:string;usableStart?:number;usableEnd?:number;observations?:string[]};
};

function Note({note}:{note:Rework}){
  const r=note.review;
  return <div className="rework-body">
    {r?.reason && <div className="rework-field"><span className="rework-label">返工原因</span><p>{r.reason}</p></div>}
    <div className="rework-field"><span className="rework-label">本段局部审片修改意见</span><p>{note.change}</p></div>
    {!!r?.observations?.length && <details className="rework-obs"><summary>逐时段审片记录（{r.observations.length} 条）</summary>
      <ul>{r.observations.map((line,i)=><li key={i}>{line}</li>)}</ul></details>}
  </div>;
}

export function ReworkNotes({notes,segment}:{notes:Rework[];segment:string}){
  const latest=notes.at(-1);
  if(!latest)return null;
  const r=latest.review;
  const usable=r?.usableStart!=null && r.usableEnd!=null
    ? (r.usableEnd>r.usableStart ? `原片可用 ${r.usableStart}–${r.usableEnd} 秒` : "本轮没有可用区间")
    : "";
  return <section className="rework-notes" aria-label={segment+" 返工记录"}>
    <div className="rework-latest">
      <div className="rework-head">
        <strong>{segment} · 第 {latest.number} 次返工</strong>
        {usable && <span className="tag">{usable}</span>}
      </div>
      <Note note={latest}/>
    </div>
    {notes.length>1 && <div className="rework-history-list">
      {notes.slice(0,-1).reverse().map(note=>{
        const nr=note.review;
        const nu=nr?.usableStart!=null && nr.usableEnd!=null
          ? (nr.usableEnd>nr.usableStart ? `原片可用 ${nr.usableStart}–${nr.usableEnd} 秒` : "本轮没有可用区间")
          : "";
        return <details key={note.number} className="rework-history">
          <summary><span>第 {note.number} 次返工</span>{nu && <span className="tag">{nu}</span>}</summary>
          <Note note={note}/>
        </details>;
      })}
    </div>}
  </section>;
}
