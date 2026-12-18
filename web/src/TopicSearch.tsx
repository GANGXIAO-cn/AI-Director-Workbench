type Item = {
  id:string; title:string; url:string; source:string; related?:{source:string;url:string;published:string}[]; until:string; kind:string;
  published:string; event:string; fact:string; uncertainty:string;
};
export type ResearchSearch = {
  briefVersion?:number;durationSeconds?:number;events?:unknown[];includedEver?:string[];
  counts?:{returned:number;verified:number;rejected:number;merged:number;trimmed:number;
    multiSource:number;ignoredLinks:number;unparsed?:boolean;reasons:Record<string,number>};
  repairs?:{position:number;error:string}[];focus?:string[];included?:string[];lastInput?:{characters:number;estimatedTokens:number;outputReserve:number;capacity?:number};receivedChars?:number;
  state:string; model?:string; time?:string; queries?:string[]; items?:Item[];
  google?:{text:string; suggestions:string; links:{url:string;title?:string}[]};
};
export type HotspotUse = {sources:string[];reason:string};

const labels:Record<string,string> = {
  oversize:"返回内容过长，已用本地资料",off:"本轮关闭",local:"此型号暂用本地资料",pending:"搜索请求已发出，等待核对",
  unverified:"未取得搜索回执，已用本地资料",failed:"查询失败，已用本地资料",
  expired:"原资料已过期，续做使用本地资料",empty:"已查，无可用热点",ready:"已查，有可用来源",google:"Gemini 独立联网展示"
};

function Source({item}:{item:Item}){
  return <a href={item.url} target="_blank" rel="noopener noreferrer">{item.title} · {item.source}</a>;
}

export function Inspiration({use,search}:{use?:HotspotUse;search?:ResearchSearch}){
  if(!use || !search?.items?.length) return null;
  if(!use.sources.length) return use.reason
    ? <details className="research-reason"><summary>热点未采用 · {use.reason}</summary></details>
    : <p className="research-note">热点未采用 · 理由缺失</p>;
  return <><h4>热点启发</h4>{use.reason ? <p>{use.reason}</p> : <p className="research-note">热点借鉴说明缺失</p>}
    {search.items.filter(i=>use.sources.includes(i.id)).map(item=><p key={item.id}><Source item={item}/></p>)}</>;
}

type CardEvidence = {receivedHotspots?:string[];eligibleHotspots?:string[];hotspotUse?:HotspotUse};
const reasonNames:Record<string,string> = {
  missingDate:"缺报道日期",badDate:"日期无效",outsideWindow:"超出适用期",source:"来源无法核对",
  length:"超过长度限制",unsafe:"夹带链接或指令",mixed:"多项说法来源不清",format:"资料不完整"
};

function SearchSummary({search,cards}:{search:ResearchSearch;cards:CardEvidence[]}) {
  const result=search.counts;
  if (!result || result.unparsed) return null;
  const received=new Set([...cards.flatMap(c=>c.receivedHotspots ?? []),...(search.includedEver ?? search.included ?? [])]);
  const used=cards.filter(c=>c.hotspotUse?.sources.length).length;
  const groups=new Map<string,number[]>();
  cards.forEach((card,index)=>{
    if (!card.receivedHotspots || !card.eligibleHotspots || !search.items?.length) return;
    const expired=search.items.length-card.eligibleHotspots.length;
    const limited=card.eligibleHotspots.length-card.receivedHotspots.length;
    const status=[`收到 ${card.receivedHotspots.length} 件`, expired>0 && `${expired} 件已过期`, limited>0 && `${limited} 件受容量限制`].filter(Boolean).join("，");
    groups.set(status,[...(groups.get(status) ?? []),index+1]);
  });
  const reasons=Object.entries(result.reasons);
  return <>
    <div className="small research-totals">
      返回 {result.returned} 条 · 核验通过 {result.verified} 件 · 带入构思 {received.size} 件 · {cards.length ? used+" 张卡借鉴" : "等待成卡"}
    </div>
    {result.rejected>0 && <div className="small muted">未通过 {result.rejected} 条 · {reasons.map(([key,n])=>`${reasonNames[key] ?? key} ${n} 条`).join("、")}</div>}
    {(groups.size>1 || received.size<(search.items?.length ?? 0)) && [...groups].map(([status,position])=><div className="small muted" key={status}>
      {groups.size>1 ? `第 ${position.join("、")} 张 · ` : ""}{status}
    </div>)}
    <details className="small muted"><summary>查询详情{search.durationSeconds!=null && ` · ${search.durationSeconds} 秒`}</summary>
      <p>搜索动作 {search.events?.length ?? 0} 次 · 多来源 {result.multiSource} 条 · 未匹配网址 {result.ignoredLinks} 个 · 合并重复 {result.merged} 条 · 超出保留数量 {result.trimmed} 件</p>
      {search.queries?.map((query,i)=><p key={i}>{query}</p>)}
    </details>
  </>;
}

export function TopicSearch({search,cards=[]}:{search:ResearchSearch;cards?:CardEvidence[]}){
  const google=search.google;
  return <section className="sp-panel">
    <div className="small">美国热点 · {labels[search.state]} {search.model}
      {search.time && " · "+new Date(search.time).toLocaleString("zh-CN")}</div>
    {!!search.focus?.length && <div className="small muted">本轮查找 · {search.focus.join("、")}</div>}
    <SearchSummary search={search} cards={cards}/>
    {!!search.repairs?.length && <details className="small muted">
      <summary>本轮补卡记录</summary>
      {search.repairs.map(r=><p key={r.position}>第 {r.position} 张 · {r.error}</p>)}
    </details>}
    {search.lastInput && <details className="small muted">
      <summary>最近一次构思 · {search.lastInput.characters.toLocaleString()} 字符
        {search.state==="ready" && (search.included?.length ? " · 带入 "+search.included.length+" 条热点" : " · 未带入热点")}</summary>
      估算输入 {search.lastInput.estimatedTokens.toLocaleString()} 个词元，预留回答 {search.lastInput.outputReserve.toLocaleString()} 个词元。
      {search.lastInput.capacity ? "型号容量 "+search.lastInput.capacity.toLocaleString()+"。" : "型号容量未确认。"}
      {search.receivedChars!=null && "搜索回复 "+search.receivedChars.toLocaleString()+" 字符。"}
    </details>}
    {search.state==="google" && !google && <p>原搜索结果仅供发起查询的会话临时查看。</p>}
    {google && <section aria-label="Google 搜索结果">
      <div style={{whiteSpace:"pre-wrap"}}>{google.text}</div>
      <p>{google.links.map((link,i)=><a key={i} href={link.url} target="_blank" rel="noopener noreferrer">{link.title || link.url} </a>)}</p>
      <iframe title="Google 搜索建议" sandbox="allow-popups allow-popups-to-escape-sandbox"
        referrerPolicy="no-referrer" style={{border:0,width:"100%"}} srcDoc={google.suggestions}/>
    </section>}
    {!!search.items?.length && <details><summary>公开来源与适用时间（{search.items.length} 条）</summary>
      {!search.counts && !!search.queries?.length && <p className="small muted">{search.queries.join(" · ")}</p>}
      {search.items.map(item=><div className="sp-group" key={item.id}>
        <Source item={item}/><p>{item.fact}</p>
        {item.related?.map(r=><p key={r.url}><a href={r.url} target="_blank" rel="noopener noreferrer">{r.source} · {r.published}</a></p>)}
        <p className="muted small">美国 · {item.kind} · 报道 {item.published}
          {item.event!=="-" && " · 事件 "+item.event} · 参考至 {item.until} · {item.uncertainty}</p>
      </div>)}</details>}
  </section>;
}
