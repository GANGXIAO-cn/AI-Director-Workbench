import {useEffect,useState} from "react";
import {Check,Eye,EyeOff,KeyRound,Pencil,Plus} from "lucide-react";
import {videoApi} from "./api";
import {useAction, ErrorLine} from "./ui";

type Profile = {name:string;site:string;instance:string;capacity:number;pool:string;poolCapacity:number;connected:boolean;isDefault?:boolean};
const instanceNames: Record<string, string> = {
  default: "Standard（24 GB）",
  plus: "Plus（48 GB）",
  ultra: "Ultra（84 GB）",
};
const emptyAccount = {name:"",site:"https://www.runninghub.ai",instance:"plus",capacity:1,pool:"",pool_capacity:1,key:""};

function formatSite(site: string) {
  return site.replace(/^https?:\/\/(www\.)?/, "").replace(/\/$/, "");
}

export function RunningHubKeys({embedded=false}:{embedded?:boolean}={}){
  const [profiles,setProfiles]=useState<Profile[]>([]);
  const [account,setAccount]=useState(emptyAccount);
  const [editing,setEditing]=useState(false);
  const [showKey,setShowKey]=useState(false);
  const [notice,setNotice]=useState("");
  const [error,setError]=useState("");
  const act=useAction();
  useEffect(()=>{let live=true;videoApi<Profile[]>("GET","accounts").then(rows=>{if(live)setProfiles(rows);})
    .catch(e=>{if(live)setError(String(e));});return ()=>{live=false;};},[]);
  function select(p?:Profile){
    setEditing(!!p);setNotice("");setShowKey(false);
    setAccount(p?{...p,key:"",pool_capacity:p.poolCapacity}:{...emptyAccount,site:profiles[0]?.site??emptyAccount.site});
  }
  return <section className="rh-page">
    {embedded ? (
      <div className="spread">
        <p className="rh-subtitle" style={{margin:0}}>配置视频生成使用的 RunningHub 账户与并发配额，密钥统一保存在服务器 .env 中。</p>
        <button type="button" className="btn rh-add-btn" onClick={()=>select()}>
          <Plus size={14}/>新增 Key
        </button>
      </div>
    ) : (
      <header className="rh-header">
        <div>
          <h2>RunningHub API Key 管理</h2>
          <p className="rh-subtitle">配置视频生成使用的 RunningHub 账户与并发配额，密钥统一保存在服务器 .env 中。</p>
        </div>
        <button type="button" className="btn rh-add-btn" onClick={()=>select()}>
          <Plus size={14}/>新增 Key
        </button>
      </header>
    )}

    {error&&<p className="error">{error}</p>}

    <div className="rh-list">
      {profiles.length===0 && !error && (
        <div className="rh-empty">暂未配置 RunningHub 账户，请在下方填写并保存第一个 Key。</div>
      )}
      {profiles.map(p=>{
        const isEditingThis = editing && account.name === p.name;
        return <div className={`rh-card${p.isDefault?" is-default":""}${isEditingThis?" is-editing":""}`} key={p.name}>
          <div className="rh-card-info">
            <div className="rh-card-title">
              <KeyRound size={15} className="rh-card-icon"/>
              <strong>{p.name}</strong>
              <span className={`rh-status ${p.connected?"connected":"pending"}`}>
                <i className="rh-dot"/>{p.connected?"已连接":"待连接"}
              </span>
              {p.isDefault && <span className="rh-default-badge"><Check size={12}/>默认使用</span>}
            </div>
            <div className="rh-card-meta">
              <span className="rh-meta-item" title={p.site}>站点 {formatSite(p.site)}</span>
              <span className="rh-meta-item">档位 {instanceNames[p.instance] ?? p.instance}</span>
              <span className="rh-meta-item">并发 {p.capacity}</span>
              {p.pool && <span className="rh-meta-item">共享池 {p.pool}（总并发 {p.poolCapacity}）</span>}
            </div>
          </div>
          <div className="rh-card-actions">
            {!p.isDefault && <button type="button" className="btn rh-default-btn" disabled={act.busy} onClick={()=>act.run(async()=>{
              const rows = await videoApi<Profile[]>("PUT", `accounts/${encodeURIComponent(p.name)}/default`);
              setProfiles(rows);
              setNotice(`已将「${p.name}」设为默认使用的 Key`);
            })}>设为默认</button>}
            <button type="button" className={`btn rh-edit-btn${isEditingThis?" is-active":""}`} onClick={()=>select(p)}>
              <Pencil size={13}/>{isEditingThis?"编辑中":"编辑"}
            </button>
          </div>
        </div>;
      })}
    </div>

    <form className="rh-form" onSubmit={e=>{e.preventDefault();act.run(async()=>{
      if(!editing && profiles.some(p=>p.name===account.name.trim())) throw new Error("账户别名已存在，可编辑现有 Key 或使用其他别名");
      const saved=await videoApi<{savedKeyToConfig?:boolean}>("PUT","accounts",account);setAccount({...account,key:""});setEditing(true);setShowKey(false);
      setProfiles(await videoApi<Profile[]>("GET","accounts"));setNotice(account.key && !saved.savedKeyToConfig ? "当前运行的是旧服务，本次密钥仅在内存中。新版服务启动后可保存到配置文件。" : "账户已保存");
    });}}>
      <div className="rh-form-head">
        <div>
          <h3>{editing?`编辑账户 · ${account.name}`:"新增 RunningHub Key"}</h3>
          <p className="rh-form-hint">{editing?"修改站点、档位或并发配额；如无需更换密钥，API Key 留空即可。":"填写账户别名与 API Key，保存后即可用于视频生成任务。"}</p>
        </div>
        {editing && <button type="button" className="btn ghost" onClick={()=>select()}>取消编辑</button>}
      </div>

      <div className="rh-form-grid">
        <label className="rh-field">
          <span className="rh-label">账户别名</span>
          <input required disabled={editing} placeholder="例如：企业Key、H3" value={account.name} onChange={e=>setAccount({...account,name:e.target.value})}/>
        </label>

        <label className="rh-field">
          <span className="rh-label">站点</span>
          <select value={account.site} onChange={e=>setAccount({...account,site:e.target.value})}>
            {["https://www.runninghub.ai","https://www.runninghub.cn"].map(s=><option key={s}>{s}</option>)}
          </select>
        </label>

        <label className="rh-field rh-field-full">
          <span className="rh-label-row">
            <span className="rh-label">API Key</span>
            <span className="rh-label-tip">保存到服务器 .env</span>
          </span>
          <div className="rh-key-input">
            <input required={!editing} placeholder={editing?"留空沿用当前 Key":"粘贴 RunningHub API Key"} type={showKey?"text":"password"} autoComplete="off" value={account.key} onChange={e=>setAccount({...account,key:e.target.value})}/>
            <button type="button" className="rh-eye-btn" aria-label={showKey?"隐藏 API Key":"显示 API Key"} onClick={()=>setShowKey(v=>!v)}>
              {showKey?<EyeOff size={15}/>:<Eye size={15}/>}
            </button>
          </div>
        </label>

        <label className="rh-field">
          <span className="rh-label">档位</span>
          <select value={account.instance} onChange={e=>setAccount({...account,instance:e.target.value})}>
            {Object.entries(instanceNames).map(([value,label])=><option key={value} value={value}>{label}</option>)}
          </select>
        </label>

        <label className="rh-field">
          <span className="rh-label">此 Key 并发数</span>
          <input type="number" min={1} value={account.capacity} onChange={e=>setAccount({...account,capacity:Number(e.target.value)})}/>
        </label>

        <label className="rh-field">
          <span className="rh-label-row">
            <span className="rh-label">共享额度账户名</span>
            <span className="rh-label-tip">可留空</span>
          </span>
          <input placeholder="多 Key 共用同一账号额度时填写" value={account.pool} onChange={e=>setAccount({...account,pool:e.target.value})}/>
        </label>

        {account.pool && <label className="rh-field">
          <span className="rh-label">共享总并发</span>
          <input type="number" min={1} value={account.pool_capacity} onChange={e=>setAccount({...account,pool_capacity:Number(e.target.value)})}/>
        </label>}
      </div>

      <div className="rh-form-footer">
        <button type="submit" className="btn primary" disabled={act.busy}>保存账户</button>
        {notice && <span className="rh-notice" role="status"><Check size={14}/>{notice}</span>}
        <ErrorLine error={act.error}/>
      </div>
    </form>
  </section>;
}
