import { FeedbackPanel, PublishedReminder } from "./SocialPublisher";
import {RoleModelSelect} from "./RoleModelSelect";
import { EpisodeBrowser } from "./EpisodeBrowser";
import { showNewEpisode, useEpisodePages } from "./episodePages";
import { nextEpisodeCode } from "./episodeNumbers";
import {ExecutorPlanFields,useExecutorPlan} from "./ExecutorDefaults";

import {ResourceBrowser} from "./Resources";
import {useStoryImport} from "./storyExcerpt";
import { KickoffCheck } from "./KickoffCheck";
import { CooperationSelect } from "./Cooperation";
import { Wrench } from "lucide-react";
import { DirectorFiles, useDirectorCommand } from "./DirectorFiles";
import { runtimeLabel } from "./TopicRuntime";
import { ProjectPresets } from "./ProjectPresets";
import { useProjectRoute } from "./projectNavigation";
import {specLabels,specChoices} from "./specs";
/* eslint-disable @typescript-eslint/no-explicit-any */
import { useEffect, useRef, useState } from "react";
import { blob, cmd } from "./api";
import { ErrorLine, Modal, Pills, SegBar, Tag, fmtMs, useAction, useQuery } from "./ui";

export default function Project({ id }: { id: string }) {
  const { hash, active } = useProjectRoute();
  const pages = useEpisodePages(id, active);
  const o = pages.normal;
  const [kick, setKick] = useState<{ episodeId?: string; displayCode?:string; leftoverFacts?:string[]; idea?: string; importId?: string; topicId?: string } | null>(null);
  const [adding, setAdding] = useState(false);
  const act = useAction();
  useEffect(() => {
    if (!active) return;
    const scoped = "kickoff-prefill:"+id;
    const key = sessionStorage.getItem(scoped) ? scoped : "kickoff-prefill";
    const pre = sessionStorage.getItem(key);
    if (pre) {
      let input;
      try { input = JSON.parse(pre); } catch { /* ignore invalid session data */ }
      if (input?.projectId === id) { sessionStorage.removeItem(key); setKick(input); }
    }
  }, [id, active, hash]);
  useEffect(() => {
    const k = new URLSearchParams(hash.split("?")[1] ?? "").get("kick");
    if (k) setKick({ episodeId: k });
  }, [hash]);
  if (!o.data) return <div className="page">{o.error ? <p role="alert">{o.error} <button className="btn" onClick={o.reload}>重新读取</button></p> : "读取中…"}</div>;
  const { project, counts, settings, todos, activeEpisode } = o.data;
  const remakes = pages.remake.data?.counts;
  const nextCode = () => nextEpisodeCode(project.reservedEpisodeCodes);
  const addEpisode = (code:string,facts:string) => setKick({displayCode:code || nextCode(),leftoverFacts:facts.split("\n").map(x=>x.trim()).filter(Boolean)});
  return (
    <div ref={pages.root}>
      <div className="spread project-heading">
        <a href="#/projects">全部项目</a>
        <div className="row">
          <a className="chip" href="#/sys/executors"><Wrench size={14} aria-hidden="true"/> 技能与分工</a>
          <a className="chip" href={`#/p/${id}/preset`}>规格预设</a>
          <span className="chip">Codex</span><span className="chip">Antigravity</span>
        </div>
      </div>
      <div className="page project-overview">
        <div className="spread project-header">
          <div>
            <h1>{project.name}</h1>
            <div className="muted small" style={{ marginTop: 6 }}>
              普通 {counts.all} 集{remakes && remakes.all > 0 ? ` · 拉片 ${remakes.all} 集` : ""} · 各集规格可以不同 · 制作中 {counts.producing + (remakes?.producing ?? 0)} 集
            </div>
          </div>
          <div className="row">
            {/* 实测 124：设定从待办行移到标题右侧按钮，待办行只放待办。 */}
            <a className="btn" href={`#/p/${id}/settings`} title={`每集必须遵守 ${settings.required} 条 · 默认遵守，可按剧情调整 ${settings.variable} 条；各集只读引用，改动只对之后的集生效`}>设定 {settings.total} 条 ›</a>
            <a className="btn" href={`#/p/${id}/groups`}>≡ 连续故事</a>
            <button className="btn primary" onClick={() => setAdding(true)} disabled={act.busy}>＋ 新增一集</button>
          </div>
        </div>
        <FeedbackPanel key={id} pid={id}/>
        <div className="spread project-subbar">
          <div className="row project-links">
            {[["free", "自由对话"], ["library", "复用资产库"], ["knowledge", "知识库"], ["topics", "选题池"], ["baseline", "制作基准"]].map(([k, l]) => (
              <a key={k} className="btn ghost" href={`#/p/${id}/${k}`}>{l}</a>))}
          </div>
          {todos.length === 0 && <div className="muted small project-todo-empty">没有待办 · 可以新增一集，或查看已交付的集。</div>}
        </div>
        {adding && <AddEpisode code={nextCode()} onClose={() => setAdding(false)} onAdd={(c: string, f: string, kick: boolean) => {
          setAdding(false);
          if (kick) addEpisode(c, f);
          else act.run(async () => { await cmd("create_episode", { project_id: id, display_code: c, leftover_facts: f.split("\n").map((x) => x.trim()).filter(Boolean) }); showNewEpisode(id); dispatchEvent(new Event("projects-changed")); });
        }} />}
        {todos.length > 0 && <div className="project-todos">
          {todos.map((t: any, i: number) => t.kind === "continuous" ? (
            <div key={i} className="card amber project-todo-card">
              <div className="row"><Tag tone="amber">等候外部服务</Tag><b>{t.displayCode}</b></div>
              <div className="muted small project-card-detail">{t.reason}</div>
              <div className="project-todo-action"><a className="btn primary" href={`#/e/${t.episodeId}/${t.stage || "story"}`}>{t.action} ›</a></div>
            </div>) : (
            <div key={i} className={`card ${t.kind === "closure" ? "cyan" : "amber"} project-todo-card`}>
              <div className="row"><Tag tone={t.kind === "closure" ? "cyan" : "amber"}>{t.kind === "closure" ? "下一步" : "缺口"}</Tag><b>{t.title}</b></div>
              <div className="muted small project-card-detail">{t.kind === "closure" ? "可逐条查看出处，写进设定或只留台账。" : "只阻塞依赖它的段；其他段可以继续。"}</div>
              <div className="project-todo-action"><a className="btn primary" href={t.kind === "closure" ? `#/p/${id}/closure/${t.objectId}` : t.kind==="reconcile" ? `#/e/${t.episodeId}/assets?batch=${t.objectId}` : `#/e/${t.episodeId}/space`}>{t.action} ›</a></div>
            </div>))}
        </div>}
        <EpisodeBrowser key={pages.browserKey} pages={pages} renderEpisode={(e, archived) =>
          <EpisodeCard e={e} projectId={id} archived={archived} onKick={() => setKick({episodeId:e.id})} reload={o.reload} />
        }/>
        <ErrorLine error={act.error} />
      </div>
      {kick && <Kickoff projectId={id} prefill={kick} onClose={() => { setKick(null); o.reload(); }} />}
      {activeEpisode && <a className="chip project-assistant-link" href={`#/e/${activeEpisode.id}/${activeEpisode.currentStage || "story"}`}>导演助手 · {activeEpisode.display_code}</a>}
    </div>
  );
}

function AddEpisode({ code, onClose, onAdd }: any) {
  const [c, setC] = useState(code);
  const [f, setF] = useState("");
  return (
    <Modal onClose={onClose} width={460}>
      <h2>新增一集</h2>
      <p className="muted small">新集读取已确认设定；开工时再选独立成集或承接前集。</p>
      <div className="formrow"><span className="muted">集号</span><input value={c} onChange={(e) => setC(e.target.value)} /></div>
      <div className="formrow"><span className="muted">本集遗留事实</span><textarea placeholder="（可选）每行一条，例：厨房门上了锁" value={f} onChange={(e) => setF(e.target.value)} /></div>
      <div className="row actions-end"><button className="btn" onClick={onClose}>取消</button>
        <button className="btn" onClick={() => onAdd(c, f, false)}>只新增</button>
        <button className="btn primary" onClick={() => onAdd(c, f, true)}>新增并去开工</button></div>
    </Modal>
  );
}

function EpisodeCard({ e, projectId, archived, onKick, reload }: { e: any; archived:boolean; projectId: string; onKick: () => void; reload: () => void }) {
  const [editing, setEditing] = useState(false);
  const [facts, setFacts] = useState((e.leftover_facts ?? []).join("\n"));
  const act = useAction();
  // 实测 124：封面用本集已采用的主场景等图；没有图时显示集号与一句话故事。
  const cover = blob(e.cover);
  const delivered = Boolean(e.currentDelivered || e.deliveries.some((d: any) => d.scope === "full"));
  const targetStage = e.currentStage || e.aiStage || "story";
  return (
    <div className="epcard">
      <div className={"thumb"+(cover?"":" thumb-text")} style={{ backgroundImage: cover ? `url(${cover})` : undefined }}>{cover ? "" : <><b>{e.display_code}</b><span>{e.oneline || (e.kickoff_id ? "故事构思中" : "尚未开工")}</span></>}</div>
      <div className="epcard-body">
        <div className="epcard-head">
          <div className="row">{archived && <Tag>已归档</Tag>}<Tag tone={e.tone}>{e.label}</Tag>{e.receivedFeedback && <PublishedReminder/>}</div>
          <div className="epcard-title" title={`${e.display_code} · ${e.title || "未命名"}`}>{e.display_code} · {e.title || "未命名"}</div>
          <div className="muted small epcard-meta">{e.segments ? `${e.segments} 段 · ${fmtMs(e.totalMs)}${!e.filmCompleted && e.currentStageLabel ? ` · ${e.currentStageLabel}` : ""}` : e.kickoff_id ? (e.currentStageLabel || "01 故事方向") : "尚未开工"}{!archived && <> · <span style={{ cursor: "pointer", textDecoration: "underline dotted" }} onClick={() => setEditing(!editing)}>遗留：{e.leftover_facts?.length ? e.leftover_facts.join("；") : "补录"}</span></>}</div>
          {editing && <div className="row" style={{ marginTop: 6 }}><textarea style={{ minHeight: 40, flex: 1 }} value={facts} onChange={(x) => setFacts(x.target.value)} placeholder="每行一条遗留事实" />
            <button className="btn" onClick={() => act.run(async () => { await cmd("record_leftovers", { episode_id: e.id, facts: facts.split("\n").map((x: string) => x.trim()).filter(Boolean), expected_revision: e.revision }); setEditing(false); reload(); })}>保存遗留</button></div>}
          <ErrorLine error={act.error} />
        </div>
        <div className="epcard-foot">
          <div className="epcard-progress"><SegBar total={e.progressTotal ?? 13} done={e.progress} now={!e.filmCompleted && !!e.kickoff_id} steps={e.progressSteps} /></div>
          <div className="row actions-end">
            {!archived && !e.kickoff_id && <button className="btn primary" onClick={onKick}>开工</button>}
            {delivered && <a className="btn" href={`#/e/${e.id}/delivery`}>交付页</a>}
            {!archived && delivered && e.closure && e.closure.state !== "confirmed" && <a className="btn" href={`#/p/${projectId}/closure/${e.closure.id}`}>收尾</a>}
            {e.kickoff_id && !e.filmCompleted && <a className="btn primary" href={`#/e/${e.id}/${targetStage}`}>{archived ? "查看剧集" : "继续"}</a>}
            {e.kickoff_id && e.filmCompleted && <a className="btn primary" href={`#/e/${e.id}/${targetStage}`}>查看成片</a>}
          </div>
        </div>
      </div>
    </div>
  );
}


import {SkipVideo, VideoProfiles, useDefaultTemplateChange} from "./VideoProfiles";
type VideoChoice = {musicChannel?:string;videoChannel?:string;videoProfileId?:string;skipVideoGeneration?:boolean};
export type KickoffPreset = {name:string;rev:number;values:Record<string,any>};
type KickoffSettings = {
  preset:KickoffPreset; video:VideoChoice; ratio:string; mode:"manual"|"expert";
  executorPlan:any; cooperation:string; validVideo:boolean;
};

// Resolve each field independently. Older presets did not store a template.
export function kickoffVideo(preset:VideoChoice | undefined, video:VideoChoice) {
  return {
    ...(video.musicChannel && video.musicChannel!=="default" ? {musicChannel:video.musicChannel}:{}),
    videoChannel:video.videoChannel || preset?.videoChannel || "default",
    videoProfileId:video.videoProfileId || preset?.videoProfileId || "h3",
    skipVideoGeneration:!!video.skipVideoGeneration,
  };
}

export function Kickoff({ projectId, prefill, onClose, onReturn, pictures=[] }: {
  projectId: string; prefill: any; onClose: () => void; onReturn?:(settings:KickoffSettings)=>void; pictures?:File[]
}) {
  const { go } = useProjectRoute();
  const submit = useDirectorCommand();
  const storyImport=useStoryImport();
  const [browseOriginal,setBrowseOriginal]=useState(false);
  const [source, setSource] = useState<"idea" | "topic" | "import">(prefill.importId ? "import" : prefill.topicId ? "topic" : "idea");
  const [idea, setIdea] = useState(prefill.idea ?? "");
  const [goal,setGoal] = useState(prefill.goal ?? "");
  const [relation, setRelation] = useState(prefill.predecessorId ? "continue" : "independent");
  const [pre, setPre] = useState(prefill.predecessorId ?? "");
  const [importId, setImportId] = useState(prefill.importId ?? "");
  const [topicId, setTopicId] = useState(prefill.topicId ?? "");
  const [cooperation, setCooperation] = useState(prefill.cooperation ?? "advanced");
  const [mode, setMode] = useState<"manual" | "expert">(prefill.mode ?? "manual");
  const {plan:executorPlan,setPlan:setExecutorPlan}=useExecutorPlan(prefill.executorPlan);
  const creator=executorPlan.create.provider, reviewer=executorPlan.review.provider;
  const cm=executorPlan.create, rm=executorPlan.review;
  const [conflictBlocked,setConflictBlocked]=useState(false);
  const [sourceIntent,setSourceIntent]=useState("adapt");
  const [managePresets,setManagePresets]=useState(false);
  const [video,setVideo]=useState<VideoChoice>(prefill.video||{});
  const [validVideo,setValidVideo]=useState<boolean|null>(null);
  const [ratioOverride,setRatioOverride]=useState(prefill.ratio || "");
  const [presetName,setPresetName]=useState(prefill.presetName ?? "default");
  const preview = useQuery<any>("kickoff_preview", { episode_id: prefill.episodeId ?? null, project_id:projectId, display_code:prefill.displayCode, relation: relation === "continue" && pre ? "continue" : "independent", predecessor_ids: relation === "continue" && pre ? [pre] : [] });
  useDefaultTemplateChange(projectId,preview.reload);
  const topics = useQuery<{items:any[]}>("topics", { project_id: projectId, picker:true });
  const catalog = useQuery<any>("model_catalog");
  const act = useAction();
  useEffect(() => { if (preview.data && !importId && source === "import") setImportId(preview.data.imports.find((i:any) => i.parse_status === "parsed")?.id || ""); }, [preview.data, importId, source]);
  useEffect(() => { if (preview.data?.imports.some((i:any)=>i.parse_status === "parsed") && !prefill.idea && !prefill.topicId) setSource("import"); }, [preview.data?.imports.length]);
  if (!preview.data) return null;
  const p = preview.data;
  const chosen=p.presets.find((item:any)=>item.name===presetName) ?? p.presets[0];
  const effectiveSpec={...chosen.values,...kickoffVideo(chosen.values,video),...(prefill.style?{style:prefill.style}:{}),...(ratioOverride?{aspectRatio:ratioOverride}:{})};
  const validRatio=Object.keys(specChoices.aspectRatio).includes(effectiveSpec.aspectRatio);
  const duration=Number(effectiveSpec.segmentMaxSeconds ?? 15);
  const validDuration=Number.isInteger(duration)&&duration>=5&&duration<=15;
  const required = p.settings.filter((s: any) => s.strength === "required").length;
  const checkSource={project_id:projectId,display_code:p.episode.display_code,episode_id:prefill.episodeId ?? null,
    source_type:source,idea_text:source==="idea"?idea:"",goal:source==="idea"?"":goal,
    source_import_id:source==="import"?importId:null,topic_id:source==="topic"?topicId:null};
  const hasSource=Boolean(source==="idea"?idea.trim():source==="topic"?topicId:importId);
  const start = () => act.run(async () => {
    const started=await submit("start_episode", {
      episode_id: prefill.episodeId ?? null, project_id:projectId, display_code:prefill.displayCode, leftover_facts:prefill.leftoverFacts, source_type: source, executor_plan: executorPlan,
      palette_ids:prefill.paletteCards?.map((c:{id:string})=>c.id),
      preset_name:chosen.name,preset_revision:chosen.rev,cooperation_mode:cooperation,start_story:mode==="manual",
      spec_overrides: { ...kickoffVideo(chosen.values,video), ...(prefill.style ? { style: prefill.style } : {}), ...(ratioOverride ? {aspectRatio:ratioOverride} : {}) },
      goal: source === "idea" ? "" : goal,
      source_import_id: source === "import" ? importId : undefined, idea_text: source === "idea" ? idea : undefined,
      source_intent: source === "import" ? sourceIntent : "adapt",
      topic_id: source === "topic" ? topicId : undefined, relation: relation === "continue" && pre ? "continue" : "independent",
      predecessor_ids: relation === "continue" && pre ? [pre] : [],
    }, pictures);
    if (!prefill.episodeId) showNewEpisode(projectId);
    if (mode === "expert") await cmd("start_continuous", {episode_id:started.episodeId,target_stage:"delivery"});
    go(`#/e/${started.episodeId}/${started.initialStage || "story"}`);
  });
  const previous = [...p.predecessorsAvailable].sort((a,b) => a.display_code.localeCompare(b.display_code, "zh", {numeric:true}));
  const lastPre = previous.at(-1);
  return (
    <Modal onClose={()=>{if (!act.busy) onClose();}}>
      <div className="spread"><h2 style={{ fontSize: "1.38rem" }}>开工 · {p.episode.display_code}</h2>{lastPre && <Tag tone="cyan">按上一集预填</Tag>}</div>
      <p className="muted small">每一集开工时决定这一集怎么做。所有集走同一条流水线，这里只定本集的做法。</p>
      {source==="import" && <label>导入稿用途<select aria-label="导入稿用途" value={sourceIntent} onChange={e=>setSourceIntent(e.target.value)}>
        <option value="adapt">作为改编来源，从01开发</option><option value="locked_screenplay">完整剧本已定稿，直接整理05</option>
      </select></label>}
      <div className="formrow"><span className="muted">故事来源</span><div className="col">
        <Pills value={source} onChange={setSource} options={[["idea", "新想法"], ["topic", "选题池"], ["import", "导入故事稿 / 剧本"]]} />
        <div><button className="btn" onClick={()=>setBrowseOriginal(true)}>从知识库选原文拍</button></div>
        {browseOriginal&&<Modal width={960} onClose={()=>setBrowseOriginal(false)}><button className="btn" onClick={()=>setBrowseOriginal(false)}>返回开工</button>
          <ResourceBrowser kind="knowledge" storyPicker onChoose={part=>{setBrowseOriginal(false);act.run(async()=>{
            const id=await storyImport(projectId,part);setImportId(id);setSource("import");await preview.reload();
          });}}/></Modal>}
        {source === "idea" && <textarea value={idea} onChange={(e) => setIdea(e.target.value)} placeholder="一句话想法" />}
        {source === "topic" && topics.error && <p role="alert">{topics.error} <button className="btn" onClick={topics.reload}>重新读取</button></p>}
        {source === "topic" && !topics.data && !topics.error && <p role="status">正在读取项目选题…</p>}
        {source === "topic" && topics.data?.items.length === 0 && <p className="muted">还没有可用的选题卡。可以直接从知识库选原文拍，或输入新想法。</p>}
        {source === "topic" && !!topics.data?.items.length && <select value={topicId} onChange={(e) => setTopicId(e.target.value)}><option value="">选择选题卡</option>
          {topics.data.items.map((t) => <option key={t.id} value={t.id}>{t.code} · {t.runtime && runtimeLabel(t.runtime)+" · "}{t.title || t.premise}</option>)}</select>}
        {source === "import" && (p.imports.length ? <select value={importId} onChange={(e) => setImportId(e.target.value)}>
          {p.imports.map((i: any) => <option key={i.id} value={i.id} disabled={i.parse_status !== "parsed"}>{i.original_name}{i.parse_status !== "parsed" ? "（解析失败）" : ""}（{i.purpose === "script_source" ? "剧本" : "故事稿"}，作为故事来源）</option>)}</select>
          : <span className="muted small">本集没有导入材料。可在首页「导入故事稿 / 剧本」归位后再开工。</span>)}
      </div></div>
      {pictures.length>0 && <div className="formrow"><span>故事起草参考图</span><DirectorFiles files={pictures}/></div>}
      {source !== "idea" && <label className="formrow"><span className="muted">本集补充要求</span><textarea value={goal} onChange={e=>setGoal(e.target.value)}/></label>}
      <div className="formrow"><span className="muted">和前面各集的关系</span><div className="col">
        <div className="row">
          <button className={`pill ${relation === "independent" ? "on" : ""}`} onClick={() => setRelation("independent")}>独立成集</button>
          {previous.filter((e: any,i: number) => i >= previous.length - 3 || e.id === pre).map((e: any) => <button key={e.id} className={`pill ${relation === "continue" && pre === e.id ? "on" : ""}`} onClick={() => { setRelation("continue"); setPre(e.id); }}>承接 {e.display_code}</button>)}
          {p.canContinue && <a className="pill" href={`#/p/${projectId}/groups`}>与几集组成连续故事</a>}
        </div>
        {!p.canContinue && <span className="muted small">项目里还没有其他集，第 1 集只能独立成集。</span>}
        {relation === "continue" && pre && <span className="muted small">已带入 {p.predecessorsAvailable.find((e: any) => e.id === pre)?.display_code} 的遗留：{p.carriedFacts.join("；") || "无（可回项目页补录或改为独立）"}</span>}
      </div></div>
      <div className="formrow"><span className="muted">规格预设</span><div className="col">
        <div className="row"><select aria-label="本集使用的规格预设" value={chosen.name} onChange={e=>{setPresetName(e.target.value);setVideo({skipVideoGeneration:!!video.skipVideoGeneration});}}>
          {p.presets.map((item:any)=><option value={item.name} key={item.name}>{item.name==="default"?"项目默认":item.name} · {item.values.aspectRatio}</option>)}</select>
          <select aria-label="本集画幅覆盖" value={ratioOverride} onChange={e=>setRatioOverride(e.target.value)}><option value="">沿用预设画幅</option>{Object.keys(specChoices.aspectRatio).map(r=><option key={r} value={r}>{r}</option>)}</select>
          <SkipVideo value={video} change={setVideo}/>
          <button className="pill" onClick={()=>setManagePresets(true)}>管理预设</button></div>
        <VideoProfiles music pid={projectId} value={{...chosen.values,...video}} aspectRatio={effectiveSpec.aspectRatio}
          onValidityChange={setValidVideo} change={v=>setVideo({...video,videoChannel:v.videoChannel,videoProfileId:v.videoProfileId,musicChannel:v.musicChannel})}/>
        <span className="muted small">{!!prefill.paletteCards?.length && <span>本集色卡 · {prefill.paletteCards.map((c:{name:string})=>c.name).join("、")}　</span>}{prefill.style ? "本集风格：" + prefill.style : "沿用项目风格"}</span></div></div>
      <div className="formrow"><CooperationSelect value={cooperation} onChange={setCooperation}/></div>
      <div className="formrow"><span className="muted">运行模式</span><Pills value={mode} onChange={setMode} options={[["manual", "手工"], ["expert", "专家"]]} /></div>
      <div className="formrow"><span className="muted">模型分工</span><div className="col">
        <ExecutorPlanFields plan={executorPlan} onChange={setExecutorPlan}/>
        {reviewer === creator && <span className="muted small">单模型时必需审核仍另开会话，不取消。</span>}
      </div></div>
      <div className="card" style={{ margin: "14px 0" }}>
        <div className="small" style={{ marginBottom: 6 }}>本集会读取（只读）</div>
        <ul className="small" style={{ margin: 0, paddingLeft: 18, lineHeight: 1.8 }}>
          <li>设定 {p.settings.length} 条：{p.settings.length ? `每集必须遵守 ${required} 条会进入故事独审的检查项` : "设定为空，首集可独立成集"}</li>
          {relation === "continue" && pre && <li>前集遗留：{p.carriedFacts.join("；") || "无"}</li>}
          <li>规格：{Object.entries(effectiveSpec).filter(([k])=>!["videoProfileId","videoChannel","skipVideoGeneration","musicChannel"].includes(k)).map(([k,v])=>(specLabels[k] ?? k)+" "+(specChoices[k]?.[String(v)] ?? String(v))).join(" · ")}</li>
        </ul>
      </div>
      <div className="card">
        <Tag tone={validRatio && validDuration && validVideo?"green":validVideo===null?"":"red"}>
          {validVideo===null?"正在核对本集规格…":!validRatio || !validDuration || !validVideo?"请核对本集规格":
            video.skipVideoGeneration?"本集只交付图文包":"画幅和原拍摄段时长符合要求"}
        </Tag>
        {(!validRatio || !validDuration || validVideo===false) && <p className="small">
          {!validRatio && "画幅不受支持。"}{!validDuration && "原拍摄段上限须为 5–15 之间的整数秒。"}
          {validVideo===false && "请检查所选视频通道与画幅。"}
        </p>}
      </div>
      {required>0 && hasSource && <KickoffCheck key={JSON.stringify([checkSource,p.settingsRevision])} source={checkSource}
        provider={creator} model={cm.model} effort={cm.effort} onBlock={setConflictBlocked}/>}
      {managePresets&&<Modal width={1040} onClose={()=>{setManagePresets(false);preview.reload();}}>
        <button className="btn" onClick={()=>{setManagePresets(false);preview.reload();}}>返回开工设置</button>
        <ProjectPresets pid={projectId}/></Modal>}
      <ErrorLine error={act.error} />{act.error&&<button className="btn" onClick={()=>preview.reload()}>刷新开工预览</button>}
      <div className="row" style={{ justifyContent: "flex-end", marginTop: 16 }}>
        {onReturn && <button className="btn" disabled={act.busy || validVideo===null}
          title="只带回规格、画幅、视频、分工和运行模式，故事来源与正文保持首页原样"
          onClick={()=>onReturn({preset:chosen,video,ratio:ratioOverride,mode,executorPlan,cooperation,validVideo:!!validVideo})}>保留设置并返回</button>}
        <button className="btn" disabled={act.busy} onClick={onClose} title="放弃本次开工调整">取消</button>
        <button className="btn primary" disabled={act.busy || conflictBlocked || !validRatio || !validDuration || !validVideo || !hasSource} onClick={start}>{mode==="manual"?"开工并开始创作":"开工，进入专家模式"}</button>
      </div>
    </Modal>
  );
}

export function useChatModelSave(projectId:string, purpose:"free_chat"|"topic_research") {
  const pending = useRef(Promise.resolve());
  const [error,setError] = useState<{message:string}|null>(null);
  function commit(provider:string, model:string|null, effort:string|null) {
    if (!provider || (provider.startsWith("api:") && !model?.trim())) return;
    pending.current = pending.current.then(async () => {
      try { await cmd("save_chat_selection",{project_id:projectId,purpose,provider,model,effort}); setError(null); }
      catch (e) { setError({message:e instanceof Error ? e.message : String(e)}); }
    });
  }
  return {commit,flush:()=>pending.current,error};
}

export function ModelPick({label,provider,setProvider,sel,setSel,catalog,onCommit}:any) {
  return <RoleModelSelect label={label} slot={{...sel,provider}} catalog={catalog} onChange={slot=>{
    setProvider(slot.provider);
    setSel(slot);
    onCommit?.(slot.provider,slot.model,slot.effort);
  }}/>;
}
