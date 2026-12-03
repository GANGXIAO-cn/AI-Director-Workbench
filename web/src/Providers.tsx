import type {ModelType} from "./imageModel";
import { useState } from "react";
import { cmd, setCliPath, setProviderKey } from "./api";
import { ExecutorConnection } from "./ExecutorConnection";
import { ExecutorDefaults } from "./ExecutorDefaults";
import { ErrorLine, PROVIDER_LABEL, pickable, Tag, useAction, useQuery } from "./ui";

const kinds = {language: "语言", image: "生图", vision: "识图", video: "读视频", audio: "音频", "effort:low": "推理 low", "effort:medium": "推理 medium", "effort:high": "推理 high", "effort:xhigh": "推理 xhigh", "effort:max": "推理 max"} as const;
type Category = keyof typeof kinds;
type Model = {id: string; categories: Category[]; profile?: ModelType};
type Provider = {id: string; revision: number; name: string; address: string; auth: string; protocol?: string; proxy?: string; keyConfigured: boolean; envName: string;
  models: Model[]; customModels?: Model[]; checkedAt: number | null; syncedAt: number | null; diagnostic: string | null};
const categories = Object.keys(kinds) as Category[];
const effortCategories = categories.filter(c=>c.startsWith("effort:"));
const useCategories = categories.filter(c=>!c.startsWith("effort:"));
const when = (t: number) => new Date(t * 1000).toLocaleString();

type ManagedSource = {
  binding?: string;
  label?: string;
  connection?: {revision: number; proxy: string; model: string | null; effort: string | null};
  models: {id: string | null; label: string; enabled: boolean; profile?:ModelType; efforts?: (string | null)[]; source?: string; status?: string}[];
};

function LocalModelCard({provider, source, probeInfo, reload}: {
  provider: string;
  source: ManagedSource;
  probeInfo?: any;
  reload: () => Promise<void>;
}) {
  const act = useAction();
  const [customId, setCustomId] = useState("");
  const [showCustomInput, setShowCustomInput] = useState(false);
  const [openConn, setOpenConn] = useState(false);
  const [customPath, setCustomPath] = useState<string | null>(null);

  const enabledModels = source.models.filter(m => m.enabled);
  const availableToEnable = source.models.filter(m => !m.enabled);
  const term = customId.trim();

  const pathValue = customPath ?? probeInfo?.configured ?? "";
  const pathDirty = pathValue !== (probeInfo?.configured ?? "");

  function toggle(model: string | null, enabled: boolean) {
    act.run(async () => {
      await cmd("set_role_model_enabled", {provider, model, enabled, binding: source.binding});
      await reload();
    });
  }

  return (
    <section className="card line provider-card local-provider-card">
      <div className="provider-card-head">
        <div className="provider-title-group">
          <div className="row">
            <h2>{PROVIDER_LABEL[provider] ?? provider} · 本机</h2>
            <Tag tone="blue">本机 CLI</Tag>
            {probeInfo && (
              <Tag tone={probeInfo.version ? "green" : "amber"}>
                {probeInfo.status === "simulated" ? "模拟执行器" : probeInfo.version ? "已检测到程序" : "程序不可用"}
              </Tag>
            )}
            <Tag tone={enabledModels.length > 0 ? "green" : undefined}>已启用 {enabledModels.length} 个型号</Tag>
          </div>
          <div className="provider-meta-line">
            {probeInfo ? (
              <>
                <span className="muted">{probeInfo.version ?? "未检测到版本"}</span>
                <span className="meta-sep">·</span>
                <span className="muted">代理：{probeInfo.proxy ? "已传入" : "无"}</span>
                <span className="meta-sep">·</span>
                <span className="muted">独审隔离：{probeInfo.isolation === "session" ? "支持独立会话" : "待验证"}</span>
                {probeInfo.executable && (
                  <>
                    <span className="meta-sep">·</span>
                    <span className="mono muted tiny">{probeInfo.executable}</span>
                  </>
                )}
              </>
            ) : (
              <span className="muted tiny">沿用本机终端已登录的账号与推理档位</span>
            )}
          </div>
          {probeInfo?.missing_flags?.length > 0 && (
            <div className="small error">缺少参数：{probeInfo.missing_flags.join("、")}</div>
          )}
        </div>
        <div className="provider-head-actions">
          <button className="btn" disabled={act.busy} onClick={() => act.run(async () => {
            await cmd("refresh_cli_models", {provider});
            await reload();
          })}>刷新本机型号</button>
          <button className={`btn ${openConn ? "on" : ""}`} onClick={() => setOpenConn(!openConn)} aria-expanded={openConn}>
            连接与代理
          </button>
        </div>
      </div>

      {/* Collapsible Drawer: CLI Path, Login Verification, Proxy, Default Model */}
      {openConn && probeInfo && (
        <div className="provider-drawer local-conn-drawer">
          {probeInfo.status !== "simulated" && (
            <div className="provider-key-row">
              <label className="provider-key-label">
                <span>可执行文件路径</span>
                <input
                  value={pathValue}
                  placeholder="留空时自动探测"
                  onChange={e => setCustomPath(e.target.value)}
                />
              </label>
              <button className="btn" disabled={act.busy} onClick={() => act.run(async () => {
                await setCliPath(provider, pathValue);
                setCustomPath(null);
                await reload();
              })}>保存路径</button>
            </div>
          )}
          {source.connection && (
            <ExecutorConnection
              key={[probeInfo.executable, probeInfo.configured, probeInfo.checkedAt, source.connection.revision].join(":")}
              provider={provider}
              probe={probeInfo}
              pathDirty={pathDirty}
              settings={source.connection}
              models={source.models.map(m => ({id: m.id, label: m.label, efforts: m.efforts ?? [null]}))}
              reload={reload}
            />
          )}
        </div>
      )}

      {/* 下拉框选择启用型号 + 手动输入型号 */}
      <div className="local-model-picker-bar">
        <label className="local-model-select-wrap">
          <span className="muted small">启用本机型号</span>
          <select
            aria-label={`选择要启用的 ${PROVIDER_LABEL[provider] ?? provider} 型号`}
            value=""
            disabled={act.busy || availableToEnable.length === 0}
            onChange={e => {
              const raw = e.target.value;
              if (!raw) return;
              const pickedId = JSON.parse(raw) as string | null;
              toggle(pickedId, true);
            }}
          >
            <option value="">
              {availableToEnable.length > 0
                ? `从本机清单选择型号启用（还有 ${availableToEnable.length} 个可选）…`
                : "本机清单中的型号已全部启用"}
            </option>
            {availableToEnable.map(m => (
              <option key={JSON.stringify(m.id)} value={JSON.stringify(m.id)}>
                {m.label}{m.id && m.id !== m.label ? ` · ${m.id}` : ""}
              </option>
            ))}
          </select>
        </label>
        <button type="button" className={`btn ${showCustomInput ? "on" : ""}`} onClick={() => setShowCustomInput(!showCustomInput)}>
          {showCustomInput ? "收起手动输入" : "＋ 手动输入型号 ID"}
        </button>
      </div>

      {showCustomInput && (
        <div className="provider-toolbar">
          <label className="provider-search-input">
            <span className="sr-only">查找或添加型号</span>
            <input value={customId} onChange={e => setCustomId(e.target.value)} placeholder="输入清单外的本机型号 ID…" />
          </label>
          {term && (
            <button className="btn primary" disabled={act.busy} onClick={() => {toggle(term, true); setCustomId(""); setShowCustomInput(false);}}>
              启用型号 {term}
            </button>
          )}
        </div>
      )}

      {/* 已启用型号列表 */}
      <div className="local-enabled-list">
        {enabledModels.length > 0 ? (
          enabledModels.map(m => (
            <div key={JSON.stringify(m.id)} className="local-enabled-row">
              <div className="local-enabled-info">
                <strong className="local-enabled-label">{m.label}</strong>
                {m.profile && <span className="muted tiny">{m.profile.manual && !m.id ? "执行器默认" : m.profile.kind}</span>}
                {m.id && m.id !== m.label && <code className="model-chip-id">{m.id}</code>}
                {m.efforts && m.efforts.filter(Boolean).length > 0 && (
                  <span className="local-enabled-efforts" title="支持的推理强度">
                    档位：{m.efforts.filter(Boolean).join(" / ")}
                  </span>
                )}
              </div>
              <button
                type="button"
                className="btn ghost tiny local-disable-btn"
                disabled={act.busy}
                aria-label={`停用 ${m.label}`}
                onClick={() => toggle(m.id, false)}
              >
                停用
              </button>
            </div>
          ))
        ) : (
          <div className="local-empty-note muted small">尚未启用任何型号，请从上方下拉框中选择启用。</div>
        )}
      </div>

      <ErrorLine error={act.error} />
    </section>
  );
}

function ProviderForm({current, done, cancel}: {current?: Provider; done: () => Promise<void>; cancel: () => void}) {
  const act = useAction();
  const [name, setName] = useState(current?.name ?? "");
  const [address, setAddress] = useState(current?.address ?? "");
  const [protocol, setProtocol] = useState(current?.protocol ?? "openai");
  const [proxy, setProxy] = useState(current?.proxy ?? "off");
  const [proxyMode, setProxyMode] = useState(["off","system"].includes(proxy) ? proxy : "custom");
  const [auth, setAuth] = useState(current?.auth ?? "bearer");
  return (
    <form className="card line provider-edit-form" onSubmit={event => {
      event.preventDefault();
      act.run(async () => {
        await cmd("save_provider", {name, address, auth, protocol, proxy: proxyMode === "custom" ? proxy : proxyMode, provider_id: current?.id, revision: current?.revision});
        await done();
        cancel();
      });
    }}>
      <h3>{current ? `编辑服务商 · ${current.name}` : "添加新的 API 服务商"}</h3>
      <div className="provider-form-grid">
        <label className="col small">
          <span>服务商名称</span>
          <input required maxLength={120} placeholder="如：DeepSeek / OpenAI / 本地 Ollama" value={name} onChange={e => setName(e.target.value)} />
        </label>
        <label className="col small">
          <span>接口类型</span>
          <select value={protocol} onChange={e => {
            setProtocol(e.target.value);
            if (e.target.value === "gemini") {setAddress("https://generativelanguage.googleapis.com/v1beta");setAuth("bearer");}
          }}><option value="openai">OpenAI 兼容接口</option><option value="gemini">Google Gemini 原生接口</option></select>
        </label>
        <label className="col small">
          <span>代理</span>
          <select value={proxyMode} onChange={e=>setProxyMode(e.target.value)}>
            <option value="off">不使用代理</option><option value="system">跟随系统代理</option><option value="custom">指定本机代理</option>
          </select>
          {proxyMode==="custom" && <input required placeholder="http://127.0.0.1:7890" value={proxy==="off"||proxy==="system"?"":proxy} onChange={e=>setProxy(e.target.value)} />}
        </label>
        <label className="col small">
          <span>接口基址 (Base URL)</span>
          <input required type="url" placeholder="https://api.example.com/v1" value={address} onChange={e => setAddress(e.target.value)} />
        </label>
        <label className="col small">
          <span>鉴权方式</span>
          <select value={auth} onChange={e => setAuth(e.target.value)}>
            <option value="bearer">{protocol==="gemini"?"Google API Key":"Bearer 密钥"}</option>
            <option value="local">本地免鉴权</option>
          </select>
        </label>
      </div>
      {current && (address !== current.address || auth !== current.auth || protocol !== current.protocol) && (
        <p className="provider-warn-note">更换基址或鉴权方式后，需要重新配置密钥并拉取目录，旧型号分类会清空。</p>
      )}
      <ErrorLine error={act.error} />
      <div className="row" style={{marginTop: 10}}>
        <button className="btn primary" disabled={act.busy}>保存服务商</button>
        <button type="button" className="btn" onClick={cancel}>取消</button>
      </div>
    </form>
  );
}

export function GeminiPrice({provider,model}: {provider:string; model:string}) {
  const query=useQuery<any>("gemini_price",{provider_id:provider,model},[provider,model]);
  const act=useAction();
  const [changes,setChanges]=useState<Record<string,any>>({});
  const [verified,setVerified]=useState<Record<string,string>>({});
  if(!query.data) return <span className="small">{query.error ?? "读取计价设置…"}</span>;
  const policy={...query.data.policy,...changes};
  const set=(key:string,value:any)=>setChanges(current=>({...current,[key]:value}));
  return <div className="col small">
    <label><input type="checkbox" checked={policy.pricing} onChange={e=>set("pricing",e.target.checked)}/>按单价统计费用</label>
    <label><input type="checkbox" checked={policy.limited} onChange={e=>set("limited",e.target.checked)}/>启用该型号限额</label>
    {Object.entries({input:"基础输入单价",imageInput:"参考图输入单价（留空沿用基础输入）",videoInput:"视频输入单价（留空沿用基础输入）",audio:"音频输入单价（留空沿用输入）",output:"文字与思考输出单价",image:"图片输出单价",perImage1K:"1K 单图价（美元，仅未填图片 Token 单价时使用）",perImage2K:"2K 单图价（美元）",limit:"累计限额（美元）",maxOutput:"限额开启时最大输出 Token"}).map(([key,label])=>
      <label key={key}>{label}{["input","imageInput","videoInput","audio","output","image"].includes(key)?"（美元/百万 Token）":""}
        <input type="number" min={0} step="any" value={policy[key]??""} onChange={e=>set(key,key==="maxOutput"?Number(e.target.value):e.target.value)}/></label>)}
    <span>已结算 ${(query.data.settled/1e6).toFixed(6)} · 占用 ${(query.data.held/1e6).toFixed(6)} · 待核 {query.data.pending} 笔</span>
    <button className="btn" disabled={act.busy} onClick={()=>act.run(async()=>{
      await cmd("save_gemini_price",{provider_id:provider,model,policy});await query.reload();setChanges({});
    })}>保存计价与限额</button><ErrorLine error={act.error}/>
    {query.data.receipts.length>0 && <details><summary>最近请求与分项金额</summary>
      {query.data.receipts.map((r:any)=><div key={r.id} className="col small">
        <strong>{new Date(r.time*1000).toLocaleString()} · {({unknown:"待核",reserved:"执行中",settled:"已结算",verified:"账单已核",cancelled:"未计费"} as Record<string,string>)[r.state]}</strong>
        {Object.entries({input:"文字及未细分输入",imageInput:"参考图输入",videoInput:"视频输入",audio:"音频输入",output:"文字输出",thinking:"思考",image:"图片输出"}).map(([k,label])=>
          r.counts[k]>0 && <span key={k}>{label} {r.counts[k]} Token · {r.fees[k]===null?"单价未配置":"$"+(r.fees[k]/1e6).toFixed(6)}</span>)}
        {r.state==="unknown" && <label>核实账单金额（美元） <input type="number" min={0} step="any" value={verified[r.id]??""}
          onChange={e=>setVerified({...verified,[r.id]:e.target.value})}/>
          <button className="btn" disabled={!verified[r.id]||act.busy} onClick={()=>act.run(async()=>{
            await cmd("settle_gemini_bill",{provider_id:provider,model,request_id:r.id,dollars:verified[r.id]});await query.reload();
          })}>按账单结算</button></label>}
      </div>)}</details>}
  </div>;
}

function ProviderCard({p, source, reload}: {p: Provider; source?: ManagedSource; reload: () => Promise<void>}) {
  const act = useAction();
  const [priceModel,setPriceModel]=useState<string|null>(null);
  const [openKeyBox, setOpenKeyBox] = useState(!p.keyConfigured && p.auth === "bearer");
  const [edit, setEdit] = useState(false);
  const [key, setKey] = useState("");
  const [filter, setFilter] = useState("all");
  const [search, setSearch] = useState("");
  const [showAllCatalog, setShowAllCatalog] = useState(false);
  const [pending, setPending] = useState<{id: string; categories: Category[]} | null>(null);

  const inspect = (sync: boolean) => act.run(async () => {
    try { await cmd("read_provider_models", {provider_id: p.id, revision: p.revision, sync}); } finally { await reload(); }
  });

  const enabled = new Set(source?.models.filter(m => m.enabled).map(m => m.id));
  const downloadedIds = new Set(p.models.map(m => m.id));
  const mergedMap = new Map<string, Model>();
  for (const m of p.models) mergedMap.set(m.id, {...m, categories: Array.isArray(m.categories) ? m.categories : []});
  for (const cm of p.customModels ?? []) {
    if (!mergedMap.has(cm.id)) mergedMap.set(cm.id, {...cm, categories: Array.isArray(cm.categories) ? cm.categories : []});
  }
  const allKnownModels: Model[] = Array.from(mergedMap.values());
  const enabledModels = allKnownModels.filter(m => enabled.has(m.id));
  const term = search.trim();

  // Models to display in the unified table:
  // If user is searching, filtering, or toggled "showAllCatalog" (or no models are enabled yet), show matching from allKnownModels.
  // Otherwise default to showing enabled models first so the card stays clean, with a toggle for the full catalog.
  const isFiltering = term.length > 0 || filter !== "all" || showAllCatalog || enabledModels.length === 0;
  const baseList = isFiltering ? allKnownModels : enabledModels;
  const visibleModels = baseList
    .filter(m => {
      if (filter === "enabled") return enabled.has(m.id);
      if (filter === "unknown") return m.profile?.manual && !m.profile.uses.length;
      if (filter.startsWith("type:")) return m.profile?.kind === filter.slice(5);
      if (filter.startsWith("effort:") && !m.profile?.levels.includes(filter.slice(7))) return false;
      if (useCategories.includes(filter as Category)) return m.profile?.uses.includes(filter);
      if (filter !== "all") return m.categories.includes(filter as Category);
      return true;
    })
    .filter(m => m.id.toLowerCase().includes(term.toLowerCase()))
    .sort((a, b) => Number(enabled.has(b.id)) - Number(enabled.has(a.id)));

  function toggleModelEnabled(modelId: string | null, nextEnabled: boolean) {
    if (!source) return;
    act.run(async () => {
      await cmd("set_role_model_enabled", {provider: "api:" + p.id, model: modelId, enabled: nextEnabled, binding: source.binding});
      await reload();
    });
  }

  function setCategory(m: Model, c: Category, checked: boolean) {
    const applicable = m.categories.filter(v => !v.startsWith("effort:") || m.profile?.levels.includes(v.slice(7)));
    const next = checked ? [...applicable, c] : applicable.filter(v => v !== c);
    setPending({id: m.id, categories: next});
    act.run(async () => {
      try { await cmd("label_provider_model", {provider_id: p.id, revision: p.revision, model: m.id, categories: next, prior: m.categories}); }
      finally { await reload(); setPending(null); }
    });
  }

  function categoryChip(m: Model, c: Category, label: string, isEffort = false) {
    const active = (pending?.id === m.id ? pending.categories : m.categories).includes(c);
    const canLabel = downloadedIds.has(m.id) || enabled.has(m.id);
    return (
      <label key={c} className={`cat-pill ${active ? "on" : ""} ${isEffort ? "effort-pill" : "use-pill"} ${!canLabel ? "disabled" : ""}`} title={!canLabel ? "请先勾选启用该自定义型号后再设置档位" : undefined}>
        <input type="checkbox" disabled={act.busy || !canLabel} checked={active} onChange={e => setCategory(m, c, e.target.checked)} />
        <span>{label}</span>
      </label>
    );
  }

  const statusOk = p.checkedAt !== null && !p.diagnostic;

  return (
    <section className="card line provider-card api-provider-card">
      {/* Header: Name, URL, Key Status, Connection Actions */}
      <div className="provider-card-head">
        <div className="provider-title-group">
          <div className="row">
            <h2>{p.name}</h2>
            <Tag tone={p.auth === "local" ? "blue" : p.keyConfigured ? "green" : "amber"}>
              {p.auth === "local" ? "本地免鉴权" : p.keyConfigured ? "密钥已配置" : "密钥未配置"}
            </Tag>
            <Tag tone={enabled.size > 0 ? "blue" : undefined}>已启用 {enabled.size} 个型号</Tag>
          </div>
          <div className="provider-meta-line">
            <span className="mono">{p.address}</span>
            <span className="meta-sep">·</span>
            <span role="status" className={p.diagnostic ? "error" : "muted"}>
              {p.checkedAt === null ? "尚未测试连接" : (p.diagnostic || "模型目录可达") + " · " + when(p.checkedAt)}
            </span>
            <span className="meta-sep">·</span>
            <span className="muted">
              {p.syncedAt === null ? "尚未保存模型目录" : `最近成功拉取 ${when(p.syncedAt)} · ${p.models.length} 个型号`}
            </span>
          </div>
        </div>

        <div className="provider-head-actions">
          <button className="btn" disabled={act.busy} onClick={() => inspect(false)}>测试连接 · 不生成</button>
          <button className="btn" disabled={act.busy} onClick={() => inspect(true)}>拉取全部模型</button>
          <button className={`btn ${openKeyBox || edit ? "on" : ""}`} onClick={() => {setOpenKeyBox(!openKeyBox); setKey("");}} aria-expanded={openKeyBox}>
            配置与模型
          </button>
        </div>
      </div>

      {/* Collapsible Drawer: API Key & Edit Provider Info */}
      {openKeyBox && (
        <div className="provider-drawer">
          <div className="provider-drawer-bar">
            {p.auth === "bearer" ? (
              <div className="provider-key-row">
                <label className="provider-key-label">
                  <span>API 密钥（保存到服务器 .env）</span>
                  <input type="password" autoComplete="new-password" placeholder={p.keyConfigured ? "输入新密钥以覆盖现有配置…" : "粘贴 API Key…"} value={key} onChange={e => setKey(e.target.value)} />
                </label>
                <button className="btn primary" disabled={!key || act.busy} onClick={() => act.run(async () => {
                  const saved = await setProviderKey(p.id, p.revision, key);
                  setKey("");
                  if (!saved.savedToConfig) throw new Error("当前运行的是旧服务，本次密钥仅在内存中。新版服务启动后可保存到配置文件。");
                  await reload();
                })}>应用密钥</button>
                <span className="small muted">连接变量 <code>{p.envName}</code>（服务端保存后重启继续生效）</span>
              </div>
            ) : (
              <span className="small muted">当前服务商为本地免鉴权连接。</span>
            )}
            <button className="btn" onClick={() => setEdit(!edit)}>{edit ? "收起编辑" : "编辑服务商"}</button>
          </div>
          {edit && <ProviderForm current={p} done={reload} cancel={() => setEdit(false)} />}
        </div>
      )}

      {/* Unified Model Management Toolbar */}
      <div className="provider-model-section">
        <div className="provider-toolbar">
          <label className="provider-search-input">
            <span className="sr-only">查找或添加型号</span>
            <input value={search} onChange={e => setSearch(e.target.value)} placeholder="搜索型号 ID，或直接输入新 ID 回车/点击启用…" />
          </label>
          {term && !source?.models.some(m => m.id === term) && (
            <button className="btn primary" disabled={act.busy} onClick={() => {toggleModelEnabled(term, true); setSearch("");}}>
              ＋ 启用型号 {term}
            </button>
          )}
          <label className="provider-filter-select">
            <span className="muted small">筛选分类</span>
            <select value={filter} onChange={e => setFilter(e.target.value)}>
              <option value="all">全部</option>
              <option value="enabled">仅看已启用 ({enabled.size})</option>
              {Array.from(new Set(allKnownModels.map(m=>m.profile?.kind).filter(Boolean))).map(kind=><option key={kind} value={"type:"+kind}>{kind}</option>)}
              {categories.map(c => <option key={c} value={c}>{kinds[c]}</option>)}
              <option value="unknown">未分类</option>
            </select>
          </label>
          {allKnownModels.length > enabledModels.length && enabledModels.length > 0 && (
            <button className="btn" onClick={() => setShowAllCatalog(!showAllCatalog)}>
              {showAllCatalog ? `只看已启用 (${enabledModels.length})` : `展开全部目录型号 (${allKnownModels.length})`}
            </button>
          )}
        </div>

        {/* Unified Table: Enable Checkbox + Model ID + Reasoning Effort Tiers + Purpose Tags */}
        {allKnownModels.length > 0 ? (
          <div className="provider-table-wrap">
            <table className="table provider-unified-table">
              <thead>
                <tr>
                  <th style={{width: 72}}>启用</th>
                  <th>型号 ID</th>
                  <th>可选推理档位</th>
                  <th>模型用途</th>
                </tr>
              </thead>
              <tbody>
                {visibleModels.map(m => {
                  const isEnabled = enabled.has(m.id);
                  return (
                    <tr key={m.id} className={isEnabled ? "model-row-enabled" : "model-row-disabled"}>
                      <td>
                        <label className="model-enable-check">
                          <input
                            type="checkbox"
                            checked={isEnabled}
                            disabled={act.busy}
                            aria-label={`启用 ${m.id}`}
                            onChange={e => toggleModelEnabled(m.id, e.target.checked)}
                          />
                          <span className="sr-only">{m.id}</span>
                        </label>
                      </td>
                      <td>
                        <div className="model-id-cell">
                          <strong className="mono">{m.id}</strong>
                          {m.profile && <span className="muted tiny">{m.profile.kind}</span>}
                          {p.protocol==="gemini" && <button className="btn tiny" onClick={()=>setPriceModel(priceModel===m.id?null:m.id)}>计价与限额</button>}
                          {priceModel===m.id && <GeminiPrice provider={p.id} model={m.id}/>}
                          {isEnabled && <Tag tone="green">已启用</Tag>}
                        </div>
                      </td>
                      <td>
                        <div className="cat-pill-group">
                          {m.profile?.levels.length ? effortCategories.filter(c=>m.profile?.levels.includes(c.slice(7))).map(c => categoryChip(m,c,c.slice(7),true))
                            : <span className="muted tiny">{m.profile?.role ? "使用模型默认" : "不适用"}</span>}
                        </div>
                      </td>
                      <td>
                        <div className="cat-pill-group">
                          {m.profile?.manual ? useCategories.map(c => categoryChip(m,c,kinds[c],false))
                            : <span>{m.profile?.uses.map(c=>kinds[c as Category]).join(" · ") || m.profile?.kind || "待识别"}</span>}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            {!visibleModels.length && <p className="muted small" style={{padding: "12px 10px", margin: 0}}>没有符合筛选条件的型号。</p>}
          </div>
        ) : (
          <div className="provider-empty-models">
            <p className="muted small">
              尚未拉取到模型目录。您可以点击右上角 <strong>「拉取全部模型」</strong>，或在上方搜索框直接输入型号 ID 手动启用。
            </p>
          </div>
        )}

        <div className="provider-card-foot">
          <span className="small muted">
            已识别型号自动显示用途。自定义型号可补充用途，供筛选及制作时选择。
          </span>
          {!statusOk && p.diagnostic && <span className="small error">诊断提示：{p.diagnostic}</span>}
        </div>
      </div>

      <ErrorLine error={act.error} />
    </section>
  );
}

export function Providers() {
  const providers = useQuery<Provider[]>("api_providers");
  const probe = useQuery<any>("probe");
  const [add, setAdd] = useState(false);
  const policy = useQuery<{quotaRetryPolicy: string; text: Record<string, ManagedSource>}>("model_catalog", {management: true});
  const reload = async () => {
    await Promise.all([providers.reload(), policy.reload(), probe.reload()]);
    window.dispatchEvent(new Event("model-catalog-changed"));
  };
  const change = useAction();

  const localEntries = Object.entries(policy.data?.text ?? {}).filter(([p]) => !p.startsWith("api:") && pickable([p]).length);

  return (
    <section className="providers">
      <header className="providers-page-head spread">
        <div>
          <h1>我的模型服务</h1>
          <p className="muted">在一处统一配置默认角色分工、本机 CLI 执行器连接与第三方 API 服务商。勾选启用的型号与推理档位可直接在上方分工和制作对话中使用。</p>
        </div>
        <button className="btn" disabled={change.busy} onClick={() => change.run(reload)}>重新检测本机程序</button>
      </header>

      {/* 1. 顶部整合：默认角色分工（写稿 / 独审 / 专家） */}
      <ExecutorDefaults horizontal />

      <div className="providers-section-head">
        <div>
          <h2>服务商与型号管理</h2>
          <p className="muted small">管理本机 CLI（含登录验证与代理配置）与第三方 API 服务商。按型号类型显示用途和可配置的推理档位。</p>
        </div>
        <div className="row">
          {policy.data && (
            <label className="cli-policy-picker">
              <span className="small muted">CLI 限流后</span>
              <select disabled={change.busy} value={policy.data.quotaRetryPolicy} onChange={e => {
                const mode = e.target.value;
                change.run(async () => { await cmd("set_quota_retry_policy", {policy: mode}); await policy.reload(); });
              }}>
                <option value="manual_cli">手动选择原 CLI 或其他本机 CLI 重试</option>
                <option value="same_cli">只允许原 CLI 手动重试</option>
              </select>
            </label>
          )}
          <button className="btn primary" onClick={() => setAdd(!add)}>添加服务商</button>
        </div>
      </div>
      <ErrorLine error={change.error} />

      {add && <ProviderForm done={reload} cancel={() => setAdd(false)} />}
      {(providers.error || policy.error || probe.error) && <p className="error">{providers.error || policy.error || probe.error}</p>}

      <div className="local-providers-grid">
        {localEntries.map(([p, source]) => (
          <LocalModelCard
            key={p}
            provider={p}
            source={source}
            probeInfo={probe.data?.[p]}
            reload={async () => {
              await Promise.all([policy.reload(), probe.reload()]);
              window.dispatchEvent(new Event("model-catalog-changed"));
            }}
          />
        ))}
      </div>

      {providers.data?.length === 0 && !add && <div className="card line empty">尚未添加任何 API 服务商，点击右上角「添加服务商」即可接入。</div>}

      <div className="api-providers-list">
        {providers.data?.map(p => (
          <ProviderCard key={p.id + ":" + p.envName} p={p} source={policy.data?.text["api:" + p.id]} reload={reload} />
        ))}
      </div>
    </section>
  );
}
