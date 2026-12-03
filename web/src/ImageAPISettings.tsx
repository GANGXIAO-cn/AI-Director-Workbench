import { useEffect, useState } from "react";
import { Check } from "lucide-react";
import { GeminiPrice } from "./Providers";
import { cmd } from "./api";
import { ErrorLine, Tag, useAction } from "./ui";

export function ImageAPISettings({ provider, settings, reload }: { provider:string; settings:any; reload:()=>Promise<any> }) {
  const [limit,setLimit]=useState(String(settings.maxConcurrency));
  const [saved,setSaved]=useState(false);
  const act=useAction();
  useEffect(()=>setLimit(String(settings.maxConcurrency)),[settings.maxConcurrency]);
  const value=Number(limit);
  return <section className="set-card">
    <div className="set-card-head">
      <div>
        <h2>API并发限额</h2>
        <p className="set-card-desc">每批使用所选的直连生图通道。此值限制该通道同时进行的请求数，切换通道或型号时沿用。各通道分别计数，CLI 按原有方式出图。</p>
      </div>
    </div>
    <div className="set-inline-field">
      <label className="set-field" style={{maxWidth: 220}}>
        <span className="rh-label">同时出图上限（1–64）</span>
        <input aria-label="API并发限额" type="number" min={1} max={64} step={1}
          value={limit} onChange={e=>{setLimit(e.target.value);setSaved(false);}}/>
      </label>
    </div>
    <div className="set-card-footer">
      <button className="btn primary" disabled={act.busy || !Number.isInteger(value) || value<1 || value>64}
        onClick={()=>act.run(async()=>{await cmd("save_image_provider_settings",{provider,max_concurrency:value});await reload();setSaved(true);})}>保存限额</button>
      {saved && <span className="rh-notice" role="status"><Check size={14}/>已保存</span>}
      <ErrorLine error={act.error}/>
    </div>
  </section>;
}

export function GeminiImageSettings({settings, reload}: {settings:any; reload:()=>Promise<any>}) {
  const [connection,setConnection]=useState<string|null>(null);
  const [priceModel,setPriceModel]=useState("");
  const act=useAction();
  return <section className="set-card">
    <h2>Gemini 生图连接与计价</h2>
    <div className="row">
      <label>生图连接 <select value={connection ?? settings.connectionId ?? ""} onChange={e=>setConnection(e.target.value)}>
        <option value="">官方默认连接</option>{settings.connections.map((c:any)=><option key={c.id} value={c.id}>{c.name}</option>)}
      </select></label>
      <button className="btn" disabled={act.busy || connection===null || connection===settings.connectionId}
        onClick={()=>act.run(async()=>{await cmd("save_image_provider_settings",{provider:"gemini-image-api",connection_id:connection});await reload();setConnection(null);setPriceModel("");})}>保存连接</button>
      <Tag tone={settings.keyConfigured?"green":"amber"}>{settings.keyConfigured?"已配置凭证":"待配置连接或密钥"}</Tag>
    </div>
    <ErrorLine error={act.error}/>
    {settings.billingProvider && <details><summary>生图型号计价与费用限额</summary>
      <select value={priceModel} onChange={e=>setPriceModel(e.target.value)}><option value="">选择生图型号</option>
        {settings.billingModels.map((m:string)=><option key={m}>{m}</option>)}</select>
      {priceModel && <GeminiPrice key={settings.billingProvider+priceModel} provider={settings.billingProvider} model={priceModel}/>}
    </details>}
  </section>;
}
