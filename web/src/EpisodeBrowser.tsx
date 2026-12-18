import { useEffect, useState, type ReactNode } from "react";
import { Archive, ArchiveRestore, ChevronLeft, ChevronRight, ListChecks, Search, Undo2, X } from "lucide-react";
import { PublishedReminder } from "./SocialPublisher";
import { cmd, remakeApi } from "./api";
import type { PageQuery, useEpisodePages } from "./episodePages";
import { ErrorLine, Modal, SegBar, Tag, fmtMs, useAction } from "./ui";

type Pages = ReturnType<typeof useEpisodePages>;
type Notice = {ids:string[]; archived:boolean; label:string};
const filters = [["all","全部"], ["producing","制作中"], ["finished","已成片"], ["archived","已归档"]] as const;
const modes = [["normal","普通模式"], ["remake","拉片模式"]] as const;

export function EpisodeBrowser({pages, renderEpisode}:{
  pages:Pages; renderEpisode:(e:any, archived:boolean)=>ReactNode;
}) {
  const {mode, result, query, change} = pages;
  const archived = query.status === "archived";
  const [search, setSearch] = useState(query.search);
  const [batch, setBatch] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [confirm, setConfirm] = useState(false);
  const [notice, setNotice] = useState<Notice|null>(null);
  const act = useAction();
  const data = result.data;
  const items = data?.episodes ?? data?.sessions ?? [];
  const visible = items.filter(e => archived || !e.running).map(e => e.id as string);
  const pageSelected = visible.length > 0 && visible.every(id => selected.has(id));
  const total = data?.total ?? 0;
  const page = data?.page ?? query.page;
  const last = Math.max(1, Math.ceil(total / query.pageSize));
  const verb = archived ? "恢复" : "归档";
  const loading = result.pending || search.trim() !== query.search;
  const busy = act.busy || loading;

  useEffect(() => {
    if (search.trim() === query.search) return;
    const timer = window.setTimeout(() => change({search:search.trim()}), 200);
    return () => window.clearTimeout(timer);
  }, [search, query.search]);
  useEffect(() => {
    if (!notice) return;
    const timer = window.setTimeout(() => setNotice(null), 8000);
    return () => window.clearTimeout(timer);
  }, [notice]);

  function clearBatch() {
    setBatch(false);
    setSelected(new Set());
    setConfirm(false);
  }
  function select(ids:string[], value:boolean) {
    setSelected(prev => {
      const next = new Set(prev);
      for (const id of ids) value ? next.add(id) : next.delete(id);
      return next;
    });
  }
  function update(ids:string[], archive:boolean, label:string, undo=false) {
    if (!ids.length || act.busy) return;
    setConfirm(false);
    void act.run(async () => {
      if (mode === "normal") {
        await cmd("set_archived", {kind:"episode", ids, archived:archive});
        dispatchEvent(new Event("projects-changed"));
      } else {
        await remakeApi("POST", "sessions/archive", {projectId:pages.id, ids, archived:archive});
        dispatchEvent(new Event("remake-archive-changed"));
      }
      clearBatch();
      setNotice(undo ? null : {ids, archived:archive, label});
      result.reload();
    });
  }

  return <>
    <div className="project-mode-tabs" role="tablist" aria-label="剧集制作模式">
      <div className="project-mode-tablist">
        {modes.map(([key,title]) => <button key={key} type="button" role="tab" aria-selected={mode===key}
          className={"project-mode-tab"+(mode===key?" active":"")} disabled={act.busy}
          onClick={() => { if (mode !== key) pages.switchMode(key); }}>
          {title}<span className="project-mode-count">{pages[key].data?.counts.all ?? "…"}</span>
        </button>)}
      </div>
      <span className="muted small project-mode-hint">{mode==="normal" ? "完整 01–13 流程" : "独立 5 步对标改造"}</span>
    </div>
    <section role="tabpanel" aria-label={mode==="normal" ? "普通剧集" : "拉片剧集"}>
      <div className="spread episode-tools">
        <div className="row episode-filters" role="group" aria-label="剧集状态">
          {filters.map(([key,name]) => <button key={key} className="pill" aria-pressed={query.status===key}
            disabled={act.busy} onClick={() => {clearBatch(); act.clear(); change({status:key});}}>
            {name} <span>{data?.counts[key] ?? "…"}</span>
          </button>)}
        </div>
        <div className="row episode-controls">
          <label className="episode-search">
            <Search size={15} aria-hidden="true"/>
            <input type="search" aria-label="搜索集号或标题" placeholder="搜索集号或标题" value={search}
              disabled={act.busy} onChange={e=>{setSearch(e.target.value);setSelected(new Set());}}/>
          </label>
          <select aria-label="剧集排序" value={query.sort} disabled={act.busy}
            onChange={e=>change({sort:e.target.value as PageQuery["sort"]})}>
            <option value="newest">最新创建</option><option value="oldest">最早创建</option>
            <option value="code_desc">集号从大到小</option><option value="code_asc">集号从小到大</option>
          </select>
          <select aria-label="每页集数" value={query.pageSize} disabled={act.busy}
            onChange={e=>change({pageSize:Number(e.target.value)})}>
            {[20,50,100].map(n=><option key={n} value={n}>每页 {n} 集</option>)}
          </select>
          <button className="btn episode-manage" aria-pressed={batch} disabled={act.busy}
            onClick={()=>batch ? clearBatch() : setBatch(true)}>
            {batch ? <X size={15}/> : <ListChecks size={16}/>}{batch ? "退出管理" : "批量管理"}
          </button>
        </div>
      </div>
      {batch && <div className="spread episode-batch">
        <div className="row">
          <label><input type="checkbox" checked={pageSelected} disabled={busy || !visible.length || !!result.error}
            onChange={e=>select(visible,e.target.checked)}/>全选本页</label>
          <span>已选 {selected.size} 集</span>
          <button className="btn ghost" disabled={act.busy || !selected.size} onClick={()=>setSelected(new Set())}>清空选择</button>
          {!archived && <span className="muted small">运行中的剧集不参与归档</span>}
        </div>
        <button className="btn primary" disabled={!selected.size || busy || !!result.error} onClick={()=>setConfirm(true)}>{verb}所选</button>
      </div>}
      {confirm && <Modal width={400} onClose={()=>setConfirm(false)}>
        <h2>确认{verb}选中的 {selected.size} 集？</h2>
        <p className="ink2">{archived ? "恢复后回到日常列表，保留原有进度，不会自动开工。" :
          "归档后从日常列表移出，保留全部制作资料，随时可以恢复。"}
          {mode==="normal" && "关联选题按现有归档规则参与研究。"}</p>
        <div className="row actions-end">
          <button className="btn" onClick={()=>setConfirm(false)}>取消</button>
          <button className="btn primary" onClick={()=>update([...selected],!archived,selected.size+" 集")}>确认{verb}</button>
        </div>
      </Modal>}
      <ErrorLine error={act.error}/>
      {result.error ? <div className="error" role="alert">{result.error} <button className="btn" onClick={result.reload}>重新读取</button></div>
        : loading ? <p className="muted" role="status">正在读取剧集…</p>
        : !items.length ? <div className="rh-empty episode-empty">
          {query.search ? <>没有匹配的剧集 <button className="btn" onClick={()=>setSearch("")}>清除搜索</button></>
            : archived ? "还没有已归档的剧集。"
            : query.status !== "all" ? "暂无符合该状态的剧集。"
            : mode === "normal" ? "当前项目暂无普通模式剧集，点击右上角「＋ 新增一集」即可开始。"
            : "当前项目暂无拉片模式剧集，可在「创作」页选择「拉片对标改造」并指定本项目创建。"}
        </div>
        : <>
          <div className="project-episodes">
            {items.map(e => {
              const name = e.display_code || e.code || e.title;
              const locked = !archived && e.running;
              const checked = selected.has(e.id);
              return <div className={"episode-tile"+(checked?" selected":"")} key={e.id}>
                {mode==="normal" ? renderEpisode(e, archived) : <RemakeCard item={e} archived={archived}/>}
                {batch
                  ? <label className="episode-choice" title={locked?"运行中，暂不能归档":undefined}>
                      <input type="checkbox" checked={checked} disabled={act.busy || locked} aria-label={"选择 "+name}
                        onChange={event=>select([e.id],event.target.checked)}/>
                    </label>
                  : <button className="episode-archive" aria-label={verb+" "+name} title={locked?"运行中，暂不能归档":verb+"本集"}
                      onClick={()=>update([e.id],!archived,name)} disabled={act.busy || locked}>
                      {archived ? <ArchiveRestore size={16}/> : <Archive size={16}/>}
                    </button>}
              </div>;
            })}
          </div>
          <nav className="row episode-pagination" aria-label="剧集分页">
            <span className="ink2">共 {total} 集</span>
            {last>1 && <>
              <button className="btn" aria-label="上一页" disabled={page<=1 || busy} onClick={()=>change({page:page-1})}><ChevronLeft size={15}/></button>
              {Array.from(new Set([1,page-2,page-1,page,page+1,page+2,last])).filter(n=>n>=1 && n<=last).map((n,i,nums)=>
                <span className="row" key={n}>{i>0 && n-nums[i-1]>1 && <span className="muted">…</span>}
                  <button className="pill" aria-label={"第 "+n+" 页"} aria-current={page===n?"page":undefined}
                    disabled={busy} onClick={()=>change({page:n})}>{n}</button></span>)}
              <button className="btn" aria-label="下一页" disabled={page>=last || busy} onClick={()=>change({page:page+1})}><ChevronRight size={15}/></button>
            </>}
          </nav>
        </>}
      {notice && <div className="row episode-notice" role="status">
        {notice.label} 已{notice.archived?"归档":"恢复"}
        <button className="btn ghost" disabled={act.busy}
          onClick={()=>update(notice.ids,!notice.archived,notice.label,true)}><Undo2 size={14}/>撤销</button>
        <button className="btn ghost" aria-label="关闭提示" onClick={()=>setNotice(null)}><X size={15}/></button>
      </div>}
    </section>
  </>;
}

function RemakeCard({item:rm, archived}:{item:any; archived:boolean}) {
  const title = rm.code && !rm.title?.startsWith(rm.code) ? rm.code+" · "+rm.title : rm.title;
  return <div className="epcard">
    <div className="thumb remake-thumb">
      <video src={`/api/remake/sessions/${rm.id}/media/source#t=0.1`} muted playsInline preload="metadata" />
    </div>
    <div className="epcard-body">
      <div className="epcard-head">
        <div className="row">
          {archived && <Tag>已归档</Tag>}
          <Tag tone={rm.finished?"green":"amber"}>{rm.finished ? "已成片" : `第 ${rm.step} / 5 步`}</Tag>{rm.receivedFeedback && <PublishedReminder/>}
        </div>
        <div className="epcard-title" title={title}>{title}</div>
        <div className="muted small epcard-meta">{rm.segmentCount} 段 · {fmtMs(Math.round((rm.duration || 0) * 1000))} · {rm.stepLabel}</div>
      </div>
      <div className="epcard-foot">
        <div className="epcard-progress"><SegBar total={5} done={rm.step} now={rm.step<5}/></div>
        <div className="row actions-end"><a className="btn primary" href={`#/remake/${rm.id}`}>{archived ? "查看拉片" : "继续拉片"}</a></div>
      </div>
    </div>
  </div>;
}
