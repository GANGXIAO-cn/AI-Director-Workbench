import {useEffect,useState} from "react";
import {ExternalLink,Pencil,Workflow as WorkflowIcon} from "lucide-react";
import {videoApi} from "./api";
import {ErrorLine,useAction} from "./ui";

type Workflow = {kind:"h3"|"suno";name:string;workflow:string;url:string};

function WorkflowRow({item,saved,editable}:{item:Workflow;saved:(rows:Workflow[])=>void;editable:boolean}){
  const [draft,setDraft]=useState<string|null>(null);
  const act=useAction();
  return <div className={`rh-card${draft!==null?" is-editing":""}`}>
    <div className="rh-card-info">
      <div className="rh-card-title">
        <WorkflowIcon size={15} className="rh-card-icon"/>
        <strong>{item.name}</strong>
        <a className="set-wf-link" href={item.url} target="_blank" rel="noreferrer" aria-label={`打开 ${item.name} 工作流 ${item.workflow}`}>
          <span className="mono">{item.workflow}</span>
          <ExternalLink size={12}/>
        </a>
      </div>
      {draft!==null && <form className="set-wf-form" onSubmit={e=>{e.preventDefault();act.run(async()=>{
        saved(await videoApi<Workflow[]>("PUT","workflows/"+item.kind,{workflow:draft.trim()}));setDraft(null);
      });}}>
        <label className="set-wf-input-wrap">
          <span className="rh-label">在线工作流编号</span>
          <input autoFocus required pattern="[0-9]+" inputMode="numeric" placeholder="输入纯数字工作流编号" value={draft} onChange={e=>setDraft(e.target.value)}/>
        </label>
        <div className="row">
          <button type="submit" className="btn primary" disabled={act.busy}>保存</button>
          <button type="button" className="btn" disabled={act.busy} onClick={()=>setDraft(null)}>取消</button>
        </div>
      </form>}
      <ErrorLine error={act.error}/>
    </div>
    {editable && draft===null && <div className="rh-card-actions">
      <button type="button" className="btn rh-edit-btn" onClick={()=>{act.clear();setDraft(item.workflow);}}>
        <Pencil size={13}/>更换工作流
      </button>
    </div>}
  </div>;
}

export function RunningHubWorkflows({editable=false,embedded=false}:{editable?:boolean;embedded?:boolean}){
  const [rows,setRows]=useState<Workflow[]>([]);
  const [error,setError]=useState("");
  useEffect(()=>{
    let live=true;
    videoApi<Workflow[]>("GET","workflows").then(v=>{if(live)setRows(v);}).catch(e=>{if(live)setError(String(e));});
    return ()=>{live=false;};
  },[]);
  if (!editable) {
    return <section aria-label="在线工作流" className="card">
      <div className="spread"><h2>在线工作流</h2><a className="btn" href="#/sys/settings/workflows">管理工作流</a></div>
      <div className="rh-list" style={{marginTop:10}}>
        {rows.map(item=><WorkflowRow key={item.kind} item={item} editable={false} saved={setRows}/>)}
      </div>
      {error&&<p className="error">{error}</p>}
    </section>;
  }
  return <section aria-label="在线工作流" className="set-page">
    {embedded ? (
      <p className="rh-subtitle" style={{margin:0}}>管理视频生成（H3）与配乐生成（Suno）对应的 RunningHub 在线工作流编号，点击编号可在新窗口打开查看。</p>
    ) : (
      <header className="set-header">
        <div>
          <h1>在线工作流</h1>
          <p className="set-subtitle">管理视频生成（H3）与配乐生成（Suno）对应的 RunningHub 在线工作流编号，点击编号可在新窗口打开查看。</p>
        </div>
      </header>
    )}
    {error&&<p className="error">{error}</p>}
    <div className="rh-list">
      {rows.length===0 && !error && <div className="rh-empty">暂无已配置的在线工作流。</div>}
      {rows.map(item=><WorkflowRow key={item.kind} item={item} editable={editable} saved={setRows}/>)}
    </div>
  </section>;
}
