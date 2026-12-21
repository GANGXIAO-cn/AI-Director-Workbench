import { useState } from "react";
import { cmd } from "./api";
import { ErrorLine, useAction } from "./ui";

export type RetryImage = {key:string; title:string; requestId:string};
export type AssetRetryOffer = {episodeId:string; continuousId:string; images:RetryImage[]};

export function AssetRetry({offer, needKey, panel=false, reload}:{
  offer?:AssetRetryOffer; needKey?:string; panel?:boolean; reload:()=>void|Promise<void>
}) {
  const act=useAction();
  const [submitted,setSubmitted]=useState<string[]>([]);
  const items=offer?.images.filter(item=>!needKey || item.key===needKey) ?? [];
  if(!offer || !items.length || (!panel && !needKey && items.length<2))return null;
  const busy=act.busy || items.some(item=>submitted.includes(item.requestId));
  const send=(selected:RetryImage[])=>{
    const titles=selected.map(item=>"• "+item.title).join("\n");
    if(!window.confirm(`确认补发以下 ${selected.length} 张图片？\n${titles}\n\n原请求结果未知，可能重复计费。每张只补发一次，已返回的图片不会重做。`))return;
    const ids=selected.map(item=>item.requestId);
    void act.run(async()=>{
      await cmd("resume_continuous",{continuous_id:offer.continuousId,retry_asset_requests:ids,
        command_id:"asset-retry:"+ids.join(",")});
      setSubmitted(ids);
      await reload();
    });
  };
  return <div className="small" aria-label="07 手动补发">
    {panel && <p>原请求结果未知，补发可能重复计费。发送前会再次核对原图。</p>}
    {items.length>1 && <button className="btn primary" disabled={busy} onClick={()=>send(items)}>
      补发全部未返回图片（{items.length} 张）</button>}
    {(panel || needKey) && items.map(item=><div className="row wrap" key={item.requestId}>
      {panel && <span>{item.title}</span>}
      <button className="btn" disabled={busy} onClick={()=>send([item])}>仅补发此图</button>
    </div>)}
    {busy && <p role="status">正在核对补发请求…</p>}
    <ErrorLine error={act.error}/>
  </div>;
}
