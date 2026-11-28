import type { ReactNode } from "react";
import { ChatTime, PROVIDER_LABEL } from "./ui";

type Props = {roleLabel?:string; provider?:string; model?:string; requestedModel?:string; effort?:string; at?:number|null; children:ReactNode};

export function ModelReply({roleLabel,provider,model,requestedModel,effort,at,children}:Props) {
  const family = provider && (PROVIDER_LABEL[provider] ?? provider);
  const modelLabel = model || (provider !== "antigravity" && requestedModel ? `请求：${requestedModel}（服务商未回报）` : "");
  const title = [roleLabel,family,modelLabel,effort].filter(Boolean).join(" · ") || "助手";
  const version = model?.match(/\d+(?:\.\d+)?/)?.[0];
  const mark = version || (model || family || roleLabel || "AI").slice(0,2).toUpperCase();
  return <div className="model-reply">
    <span className="model-portrait" data-provider={provider} title={title} aria-hidden="true">{mark}</span>
    <div className="model-reply-content"><div className="model-byline"><span>{title}</span><ChatTime at={at}/></div>{children}</div>
  </div>;
}
