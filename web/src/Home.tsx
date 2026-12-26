import {SkipVideo,VideoProfiles} from "./VideoProfiles";
import {RoleModelSelect, remakeSlot, type Slot} from "./RoleModelSelect";
import { ArchiveControls } from "./ArchiveControls";
import { nextEpisodeCode } from "./episodeNumbers";
import { showNewEpisode } from "./episodePages";
import {ExecutorPlanFields,useExecutorPlan} from "./ExecutorDefaults";
import {useStoryImport} from "./storyExcerpt";
/* eslint-disable @typescript-eslint/no-explicit-any */
import { ResourceBrowser, type Excerpt, type PaletteChoice } from "./Resources";
import { ResearchReference, TopicResearch, type ReferenceDraft } from "./TopicResearch";
import { Kickoff, kickoffVideo, type KickoffPreset } from "./Project";
import { addDirectorFiles, clipboardFiles, DirectorFiles, useDirectorCommand, isPicture } from "./DirectorFiles";
import { TopicRuntimeTag, runtimeLabel, useManualRuntime, type TopicRuntime } from "./TopicRuntime";
import { isKickoffTopic } from "./topics";
import { FileInput, PencilLine, Plus, PackageOpen, Film, Palette, NotebookPen, Ratio, ChevronDown, ArrowUp, Sparkles, type LucideIcon } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { AttentionTag, useAttention } from "./Attention";
import { blob, q, cmd, upload, importManuscript, remakeApi, ApiError, commandId } from "./api";
import {OpenProjectFolder, SaveProjectFolder} from "./ProjectFolders";
import { resourceOwner, type useProjectList } from "./projectNavigation";
import { ErrorLine, Modal, PROVIDER_LABEL, go, useAction, useQuery } from "./ui";

const TABS: [string, string, LucideIcon][] = [["import", "导入故事稿 / 剧本", FileInput], ["idea", "从一个想法开始", PencilLine],
  ["episode", "给项目开一集", Plus], ["delivery", "图文交付", PackageOpen], ["reference", "从参考片写剧本", Film],
  ["remake", "拉片对标改造", Sparkles]];
const CHIPS = ["/ 从候选选题开一集", "/ 选题研究", "/ 承接上一集开新一集", "/ 审一份已有故事稿", "/ 修改进行中的一段"];
async function ensureProject(pid: string, name: string, id?:string) {
  if (!pid) throw new Error("请选择项目");
  if (pid !== "__new" && !pid.startsWith("__new:")) return pid;
  const config = pid.startsWith("__new:") ? pid.slice(6) : "_template";
  return (await cmd("create_project", { config_id: config, command_id:id ?? commandId(), name: config === "_template" ? name : undefined })).projectId;
}

function projectName(p:any, list:any[]) {
  return list.some(other=>other.id!==p.id && other.name===p.name) ? p.name+" · "+p.episodes+" 集 · "+p.id.slice(0,4) : p.name;
}
export default function Home({ tab, projects, rememberProject, referenceDraft, initialTopic, consumeTopic }: { initialTopic:any; consumeTopic:()=>void; referenceDraft:ReferenceDraft; tab?: string; projects: ReturnType<typeof useProjectList>; rememberProject:(id:string)=>void }) {
  const [mode, setMode] = useState(TABS.some(([k]) => k === tab) ? tab! : "idea");
  const [text, setText] = useState("");
  const [projectId, setProjectId] = useState<string>(initialTopic?.project_id ?? "");
  const [pop, setPop] = useState<"" | "style" | "topic" | "settings" | "project">(referenceDraft.value?"topic":"");
  const [pictures,setPictures] = useState<File[]>([]);
  const startEpisode=useDirectorCommand();
  const newProjectRequest=useRef<{key:string;id:string}|null>(null);
  const [imageKickoff,setImageKickoff] = useState<any>(null);
  const [importFile, setImportFile] = useState<File | null>(null);
  const [referenceFile, setReferenceFile] = useState<File | null>(null);
  const [referencePreviewUrl, setReferencePreviewUrl] = useState<string>("");
  const [draggingVideo, setDraggingVideo] = useState(false);
  useEffect(() => {
    if (!referenceFile) { setReferencePreviewUrl(""); return; }
    const url = URL.createObjectURL(referenceFile);
    setReferencePreviewUrl(url);
    return () => URL.revokeObjectURL(url);
  }, [referenceFile]);
  const modelCatalog = useQuery<any>("model_catalog", {video_only:true});
  const imageProviders = useQuery<any>("image_providers");
  const defaultImageChannel = useQuery<any>("system_image_channel");
  const [remakeModelKey, setRemakeModelKey] = useState("");
  const [effortOverride, setRemakeEffort] = useState<string | null>(null);
  const writingCatalog = useQuery<any>("model_catalog");
  const [writerOverride, setWriter] = useState<Slot | null>(null);
  const writer = writerOverride ?? modelCatalog.data?.writingDefault ?? remakeSlot("");
  const defaultRemake = modelCatalog.data?.remakeDefault;
  const selectedModel = remakeModelKey || (defaultRemake ? JSON.stringify([defaultRemake.provider, defaultRemake.model]) : "");
  const remakeEffort = effortOverride ?? defaultRemake?.effort ?? "";
  const [remakeImageProvider, setRemakeImageProvider] = useState("");
  const [remakeImageModel, setRemakeImageModel] = useState("");
  const remakeImageModels:string[] = imageProviders.data?.[remakeImageProvider]?.capabilities?.models ?? [];
  const selectedImageModel=remakeImageModels.includes(remakeImageModel)?remakeImageModel:(imageProviders.data?.[remakeImageProvider]?.capabilities?.defaultModel ?? "");
  const [remakeAspect, setRemakeAspect] = useState("");
  const [remakeSessions, setRemakeSessions] = useState<any[]>([]);
  useEffect(() => {
    remakeApi<{ sessions?: any[] }>("GET", "sessions").then(d => { if (d?.sessions) setRemakeSessions(d.sessions); }).catch(() => {});
  }, []);
  useEffect(() => {
    if (!remakeImageProvider && defaultImageChannel.data?.provider) {
      setRemakeImageProvider(defaultImageChannel.data.provider);
    }
  }, [defaultImageChannel.data, remakeImageProvider]);
  const [paletteCards,setPaletteCards]=useState<PaletteChoice[]>([]);
  const [choosingResearchOwner,setChoosingResearchOwner]=useState(false);
  const [original,setOriginal]=useState<Excerpt|null>(null);
  const storyImport=useStoryImport();
  const [styleNote, setStyleNote] = useState("");
  const [topic, setTopic] = useState<any>(initialTopic);
  useEffect(() => { if (initialTopic) consumeTopic(); }, [initialTopic, consumeTopic]);
  const [previous, setPrevious] = useState("");
  const [video,setVideo]=useState<Record<string,any>>({});
  const [validVideo,setValidVideo]=useState(true);
  const [preset,setPreset]=useState<KickoffPreset|null>(null);
  const [cooperation,setCooperation]=useState("advanced");
  const [runMode,setRunMode]=useState<"expert"|"manual">("expert");
  const [ratio, setRatio] = useState("");
  const {plan:executorPlan,setPlan:setExecutorPlan}=useExecutorPlan();
  const creator=executorPlan.create.provider, reviewer=executorPlan.review.provider;
  const [targetEpisode, setTargetEpisode] = useState("");
  const [purpose, setPurpose] = useState("story_source");
  const [code, setCode] = useState("");
  const [recognized, setRecognized] = useState<any[]>([]);
  const creating = projectId.startsWith("__new");
  const existing = !!projectId && !projectId.startsWith("__new");
  const project = useQuery<any>(existing ? "project_overview" : null, { project_id: projectId, home: true });
  const topics = useQuery<{items: any[]; usedCodes: string[]}>(existing ? "topics" : null, { project_id: projectId, picker: true });
  const configs=useQuery<any[]>("available_configs");
  const act = useAction();
  const list = projects.data ?? [];
  useEffect(() => { if (!projectId && projects.data) setProjectId(list.find((p) => p.id === localStorage.getItem("lastProject"))?.id ?? (list.length===1 ? list[0].id : list.length ? "" : "__new")); }, [projectId, projects.data]);
  const resourceTab = tab==="library" || tab==="topics";
  const owner = resourceOwner(list);
  useEffect(()=>{
    if (resourceTab && owner) go(`#/p/${owner}/${tab}`);
  },[resourceTab,owner,tab]);
  const configName = configs.data?.find(c => "__new:" + c.configId === projectId)?.name;
  const projectLabel = (list.some(p=>p.id===projectId) ? projectName(list.find(p=>p.id===projectId),list) : null) ?? (configName ? `新项目（${configName}）` : creating ? "新项目" : "选择项目");
  const projectReady = creating || (existing && project.data?.project.id === projectId);
  const listNotice = projects.error
    ? <div role="alert" className="error">项目列表读取失败 · {projects.error} <button className="btn" onClick={projects.reload}>重试项目列表</button></div>
    : !projects.data && <p role="status">正在读取项目列表…</p>;
  const nextCode = () => {
    const eps = project.data?.project.id === projectId ? project.data.project.reservedEpisodeCodes : [];
    return nextEpisodeCode(eps);
  };
  const episodes = project.data?.project.id === projectId ? project.data.episodes : [];
  const opened = episodes.filter((e: any) => e.kickoff_id);
  const destination = opened.find((e: any) => e.id === targetEpisode) ?? opened[opened.length - 1];
  const kickoffMode = ["idea","episode","import"].includes(mode);
  const topicFor = async(pid:string) => topic && !topic.id ? (await cmd("add_topic",{project_id:pid,code:topic.code,premise:topic.premise,runtime:topic.runtime,command_id:topic.pending})).topicId : topic?.id;
  const values=preset?.values ?? project.data?.project?.spec_preset;
  const prefill = { video, style: styleNote, paletteCards, ratio, creator, reviewer, executorPlan,
    mode:runMode, predecessorId:previous, presetName:preset?.name, cooperation };
  const kickoffSettings = {
    executor_plan:executorPlan, cooperation_mode:cooperation,
    ...(preset ? {preset_name:preset.name,preset_revision:preset.rev} : {}),
    palette_ids:paletteCards.map(c=>c.id),
    spec_overrides:{...kickoffVideo(values,video),...(ratio?{aspectRatio:ratio}:{}),...(styleNote?{style:styleNote}:{})}
  };
  const selectProject = (pid: string) => {
    if(pid===projectId)return;
    setPreset(null);setVideo({});setValidVideo(true);setPictures([]); if(!pid.startsWith("__new"))rememberProject(pid); setProjectId(pid); setRecognized([]); setTopic(null); setPrevious(""); setTargetEpisode("");
  };
  const selectMode = (value: string) => { if (value !== mode) {setTopic(null); setPrevious("");} setMode(value); setPop(""); act.clear(); };
  const openKickoff = (pid:string, values:Record<string,unknown>) => {
    if (pictures.length) {
      setProjectId(pid);
      setImageKickoff({...values,projectId:pid});
    } else {
      sessionStorage.setItem("kickoff-prefill:"+pid,JSON.stringify({...values,projectId:pid}));
      go(`#/p/${pid}`);
    }
  };
  const attachPictures = (incoming:File[]) => act.run(async()=>{
    const files = addDirectorFiles(pictures,incoming,true);
    if (!kickoffMode) selectMode("idea");
    setPictures(files);
  });
  const shortcut = (index: number) => act.run(async () => {
    if (index === 0) { selectMode("episode"); setPop("topic"); }
    if (index === 1) {
      if (!existing) {setPop("topic");return;}
      go(`#/p/${projectId}/topics`);
    }
    if (index === 2) {
      if (!opened.length) throw new Error("当前项目还没有可承接的已开工集");
      selectMode("episode"); setPrevious(opened[opened.length - 1].id);
    }
    if (index === 3) selectMode("import");
    if (index === 4) {
      const ep = [...opened].reverse().find(e => e.state !== "delivered");
      if (!ep) throw new Error("当前项目还没有进行中的剧集");
      const view = await q("episode_view", {episode_id:ep.id});
      const stages = view.workflow.stages.map(([id]:[string,string])=>id);
      const start = view.kickoff?.sourceIntent === "locked_screenplay" ? stages.indexOf("script") : 0;
      const next = stages.slice(start).find((stage:string)=>!view.skippedStages[stage] &&
        !view.artifacts.some((a:any)=>a.stage === stage && a.adopted_version_id));
      go(`#/e/${ep.id}/${next || "delivery"}`);
    }
  });
  const [quickStarting,setQuickStarting]=useState(false);
  const send = () => act.run(async () => {
    if (mode === "idea" || mode === "episode") {
      if(referenceDraft.value){setPop("topic");throw new Error("已选素材，请先选择按原文拍、研究备选题或取消引用。");}
      if (mode === "idea" && !topic && !original && !text.trim()) throw new Error("请输入一句话想法或选择一张选题卡");
      const key=JSON.stringify([projectId,text,mode,topic?.id,original?.path,original?.offset]);
      if(newProjectRequest.current?.key!==key)newProjectRequest.current={key,id:commandId()};
      const pid = await ensureProject(projectId, text.slice(0, 12) || original?.title || "新项目",newProjectRequest.current.id);
      const importId=await storyImport(pid,original);
      const topicId=await topicFor(pid);
      const goal=importId ? ["按所选原文剧情改编本集故事稿。",text.trim()].filter(Boolean).join("\n") : topic ? text : "";
      if(runMode==="manual"){
        const displayCode=code || (pid === projectId ? nextCode() : "E01");
        const setup={...prefill,displayCode,importId,idea:topic||importId ? undefined : text,topicId,goal};
        if(!text.trim()&&!topic&&!importId){openKickoff(pid,setup);return;}
        try {
          const r=await startEpisode("start_episode",{episode_id:null,project_id:pid,display_code:displayCode,
            source_type:importId?"import":topic?"topic":"idea",source_import_id:importId,idea_text:topic||importId?undefined:text,topic_id:topicId,goal,
            relation:previous?"continue":"independent",predecessor_ids:previous?[previous]:[],
            ...kickoffSettings,start_story:true},pictures);
          showNewEpisode(pid);
          rememberProject(pid);referenceDraft.change(null);setText("");setPictures([]);newProjectRequest.current=null;go("#/e/"+r.episodeId+"/story");
        } catch(error) {
          if(error instanceof ApiError && error.status===409){setImageKickoff({...setup,projectId:pid});}
          throw error;
        }
        return;
      }
      setQuickStarting(true);
      try {
        const result=await startEpisode("quick_start",{project_id:pid,idea:text,selections:{
          topicId,source_import_id:importId,source_intent:"adapt",goal,
          ...kickoffSettings,
          relation:previous?"continue":"independent",predecessor_ids:previous?[previous]:[]
        }},pictures);
        rememberProject(pid);referenceDraft.change(null);setText("");setPictures([]);newProjectRequest.current=null;
        showNewEpisode(pid);
        go("#/e/"+result.episodeId+"/story");
      } finally {setQuickStarting(false);}
    } else if (mode === "import") {
      const file = importFile;
      if (!file) throw new Error("请先选择故事稿或剧本文件");
      const pid = await ensureProject(projectId, file.name.replace(/\.[^.]+$/, "").slice(0, 12));
      const fresh = pid !== projectId;
      setProjectId(pid);
      const displayCode=code || (fresh ? "E01" : nextCode());
      const r = await importManuscript(pid,file,purpose);
      setRecognized([{ name: file.name, purpose, episode:displayCode, projectId: pid, ...r }]);
    } else if (mode === "reference") {
      const file = referenceFile;
      if (!file) throw new Error("请选择本地参考片");
      const pid = await ensureProject(projectId, text.slice(0, 12) || "参考片项目");
      setProjectId(pid);
      const src = await upload("reference", file, { projectId: pid });
      if (src.state !== "readable") throw new Error("原片不可读：" + JSON.stringify(src.probe));
      const pack = await cmd("create_pack", { source_id: src.sourceId, request: text });
      go(`#/p/${pid}/ref/${pack.packId}`);
    } else if (mode === "remake") {
      const file = referenceFile;
      if (!file) throw new Error("拉片模式仅支持上传影片，请先选择本地参考片");
      const listed = Object.entries(modelCatalog.data?.text ?? {}).some(([provider, source]: any) =>
        source.models.some((m: any) => JSON.stringify([provider, m.id]) === selectedModel));
      if (!listed) throw new Error("请选择已启用的看画面型号");
      if (!writingCatalog.data?.text?.[writer.provider]?.models.some((m:any) => m.id === writer.model)) throw new Error("请选择已启用的写文字型号");
      const pid = await ensureProject(projectId, text.slice(0, 12) || "拉片对标项目");
      setProjectId(pid);
      const projObj = list.find((p: any) => p.id === pid);
      const fd = new FormData();
      fd.append("file", file);
      fd.append("projectId", pid);
      fd.append("projectName", projObj?.name || "PUGGY ROOM");
      fd.append("initialInstructions", text);
      fd.append("modelsJson", JSON.stringify({
        visionModel: selectedModel,
        promptModel: JSON.stringify([writer.provider,writer.model]),
        visionEffort: remakeEffort, writingEffort: writer.effort ?? "",
        imageProvider: remakeImageProvider || defaultImageChannel.data?.provider || "",
        imageModel: selectedImageModel,
        targetAspect: remakeAspect || "",
        imageAspect: remakeAspect || "",
      }));
      const created = await remakeApi<{ id: string }>("POST", "sessions", undefined, fd);
      rememberProject(pid);
      showNewEpisode(pid,"remake");
      go(`#/remake/${created.id}`);
    } else if (mode === "delivery") {
      if (!destination) throw new Error("请先选择有已开工剧集的项目");
      go(`#/e/${destination.id}/delivery`);
    }
  });
  const attention = useAttention(); // 实测 121：须在所有提前 return 之前调用，否则切换页面时 hooks 数量不一致导致白屏
  if (resourceTab) return <main className="main page"><h1>{tab==="library" ? "选择要查看资产库的项目" : "选择要查看选题池的项目"}</h1>
    {listNotice}{list.map(p=><a className="setting-link" key={p.id} href={`#/p/${p.id}/${tab}`}>{p.name}</a>)}
    {projects.data && !list.length && <a href="#/">创建项目</a>}</main>;
  if (tab==="projects" || tab==="deliveries") return <div className="app"><main className="main page"><h1>{tab==="projects"?"项目":"本地交付包"}</h1>
    {listNotice}{tab==="projects" && <><OpenProjectFolder/><ArchiveControls reload={projects.reload}/></>}
    {tab==="projects"?<div className="director-grid">{list.map(p=><ProjectCard p={p} key={p.id}/>)}</div>:list.map(p=><section key={p.id}><h2>{p.name}</h2>{p.deliveries?.length?p.deliveries.map((d:any)=><p key={d.id}><a href={`#/e/${d.episode_id}/delivery?delivery=${encodeURIComponent(d.id)}`}>{d.display_code} · {d.title || p.name} · {d.scope==="full"?"整集":"限定段落"} · {new Date(d.created_at*1000).toLocaleString()}</a></p>):<p>暂无交付记录</p>}</section>)}</main></div>;
  const recent = list.filter(p => p.recentVisible).flatMap(project => project.recent.map((episode:any) => ({episode, project})))
    .sort((a,b) => b.episode.created_at - a.episode.created_at).slice(0,5);
  return (
    <div className="app">
      <main className="main home">
        <div className="hero">
          <h1>和导演助手聊聊这一集</h1>
          <div className="bigbox" style={{ position: "relative" }}
            onPaste={e=>{
              const files = clipboardFiles(e.clipboardData);
              if (files.length) {e.preventDefault();attachPictures(files);}
            }}
            onDragEnter={e=>{if(Array.from(e.dataTransfer.types || []).includes("Files")) { e.preventDefault(); setDraggingVideo(true); }}}
            onDragOver={e=>{if(Array.from(e.dataTransfer.types || []).includes("Files")) { e.preventDefault(); e.dataTransfer.dropEffect = "copy"; setDraggingVideo(true); }}}
            onDragLeave={e=>{if(!e.currentTarget.contains(e.relatedTarget as Node)) setDraggingVideo(false);}}
            onDrop={e=>{
              setDraggingVideo(false);
              if(!e.dataTransfer.files.length) return;
              e.preventDefault();
              e.stopPropagation();
              const files = Array.from(e.dataTransfer.files);
              if (files.every(isPicture)) {attachPictures(files);return;}
              if(files.length !== 1) { act.run(async()=>{throw new Error("每次请选择一份稿件或参考片");}); return; }
              const file = files[0];
              const isVideoFile = file.type.startsWith("video/") || /\.(mp4|mov|m4v|mkv|webm|avi)$/i.test(file.name);
              if (isVideoFile) {
                if (mode !== "reference" && mode !== "remake") selectMode("remake");
                setReferenceFile(file);
                return;
              }
              if(!/\.(md|txt|docx|pdf)$/i.test(file.name)) { act.run(async()=>{throw new Error("支持拖入视频（MP4/MOV）或稿件（MD/TXT/DOCX/PDF）");}); return; }
              selectMode("import"); setImportFile(file);
            }}>
            <div className="tabs5">{TABS.map(([k, label, Icon]) => (
              <button key={k} className={mode === k ? "on" : ""} onClick={() => selectMode(k)}><Icon size={14} aria-hidden="true"/>{label}</button>))}</div>
            <div className="row" style={{ padding: 14, alignItems: "flex-start", flexWrap: "nowrap" }}>
              {(mode === "import" || mode === "reference" || mode === "remake") && (
                <label key={mode} className="drop" title={mode === "import" ? importFile?.name : referenceFile?.name} style={{ cursor: "pointer", overflow: "hidden", position: "relative", padding: mode !== "import" && referencePreviewUrl ? 0 : undefined, borderColor: draggingVideo ? "#4c7dfc" : undefined, background: draggingVideo ? "rgba(76,125,252,0.12)" : undefined }}>
                  <input type="file" style={{ display: "none" }} accept={mode === "import" ? ".md,.txt,.docx,.pdf" : "video/*,.mp4,.mov,.m4v,.mkv,.webm"} onChange={(e) => (mode === "import" ? setImportFile : setReferenceFile)(e.target.files?.[0] ?? null)} />
                  {mode !== "import" && referencePreviewUrl ? (
                    <div style={{ position: "relative", width: "100%", height: "100%", minHeight: 120, background: "#000", display: "flex", alignItems: "center", justifyContent: "center" }}>
                      <video
                        src={referencePreviewUrl + "#t=0.1"}
                        muted
                        playsInline
                        preload="metadata"
                        style={{ width: "100%", height: "100%", maxHeight: 132, objectFit: "cover", display: "block" }}
                      />
                      <div style={{ position: "absolute", left: 0, right: 0, bottom: 0, padding: "4px 8px", background: "linear-gradient(transparent, rgba(0,0,0,0.82))", color: "#fff", fontSize: 11, textAlign: "left" }}>
                        <div style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{referenceFile?.name}</div>
                        <div style={{ fontSize: 10, color: "#93c5fd" }}>点击或拖入更换影片</div>
                      </div>
                    </div>
                  ) : (
                    <div style={{ width: "100%", overflow: "hidden", padding: "0 8px", boxSizing: "border-box" }}>
                      <div>＋</div>
                      <div style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", marginTop: 4 }}>
                        {mode === "import" ? importFile?.name ?? "选择故事稿 / 剧本" : "点击或拖入本地影片"}
                      </div>
                      <div className="tiny" style={{ marginTop: 4 }}>{mode === "remake" ? "支持拖入 MP4 / MOV（独立 5 步）" : mode === "reference" ? "支持拖入 MP4 / MOV，默认研究全片" : "可拖入 MD、TXT、DOCX 或 PDF"}</div>
                    </div>
                  )}
                </label>
              )}
              {mode === "delivery" ? <label>选择交付的集　<select value={destination?.id ?? ""} onChange={e => setTargetEpisode(e.target.value)}>
                {!opened.length && <option value="">本项目尚无已开工集</option>}{opened.map((e: any) => <option key={e.id} value={e.id}>{e.display_code} · {e.title || e.label}</option>)}</select></label> :
              <textarea style={{ border: 0, background: "transparent", minHeight: 120 }} value={text} onChange={(e) => setText(e.target.value)}
                placeholder={mode === "remake" ? "输入初步改造要求（选填）：例：把白猫换 LEO、橘猫换 MILO；第 3、5 段加上女主人坐旁边笑着围观；原片蓝色猫碗换成黄色陶瓷碗" : mode === "import" || ((original || topic) && ["idea","episode"].includes(mode)) ? "补充本集要求（选填）" : mode === "reference" ? "希望借鉴什么？例：借检票亭里认人的节奏，把故事放到末班渡轮上" :
                  `${nextCode()}：谁想做什么，遇到了什么意外？`} />}
            </div>
            {kickoffMode && <span className="muted tiny" style={{marginLeft:14}}>可粘贴或拖入故事参考图（PNG、JPEG）</span>}
            {kickoffMode && <DirectorFiles files={pictures} remove={i=>setPictures(pictures.filter((_,n)=>n!==i))}/>}
            {["idea","episode"].includes(mode) && (original || topic || previous) && <div className="row" style={{padding:"0 14px 10px"}}>
              {original && <button className="chip" onClick={()=>setOriginal(null)}>按原文拍 · 《{original.title}》 · 第 {original.offset+1}–{original.offset+Array.from(original.text).length} 字 ×</button>}
              {topic && <button className="chip picked-topic" title={topic.premise} onClick={() => setTopic(null)}>选题 {topic.code} {topic.runtime && runtimeLabel(topic.runtime)}<span>{topic.title || topic.premise}</span> ×</button>}
              {previous && <button className="chip" onClick={() => setPrevious("")}>承接 {opened.find((e: any) => e.id === previous)?.display_code} ×</button>}</div>}
            {mode === "import" && (
              <div className="row" style={{ padding: "0 14px 10px" }}>
                <select value={purpose} onChange={(e) => setPurpose(e.target.value)}>
                  <option value="story_source">故事稿 → 故事来源</option><option value="script_source">剧本 → 故事来源</option>
                </select>
                <input placeholder={`归到 ${nextCode()}`} value={code} onChange={(e) => setCode(e.target.value)} style={{ width: 120 }} />
                <span className="muted small">开工时选择作为改编来源，或将完整定稿直接整理为05剧本。</span>
              </div>
            )}
            <div className="row home-controls">
              <button className="btn ghost" onClick={() => setPop(pop === "project" ? "" : "project")}>{projectLabel}<ChevronDown size={14} aria-hidden="true"/></button>
              {mode === "remake" && (() => {
                return <>
                  <RoleModelSelect label="看画面" catalog={modelCatalog.data} slot={remakeSlot(selectedModel,remakeEffort)}
                    onChange={slot=>{setRemakeModelKey(JSON.stringify([slot.provider,slot.model]));setRemakeEffort(slot.effort ?? "");}} />
                  <RoleModelSelect label="写文字" catalog={writingCatalog.data} slot={writer} onChange={setWriter} />
                  <select
                    className="chip"
                    value={remakeImageProvider || defaultImageChannel.data?.provider || ""}
                    onChange={e => {setRemakeImageProvider(e.target.value);setRemakeImageModel("");}}
                    title="采用「图像通道」中已配置的生图通道"
                  >
                    {Object.entries(imageProviders.data ?? {}).map(([key, item]: any) => (
                      <option key={key} value={key}>
                        生图：{item?.capabilities?.label || key}
                      </option>
                    ))}
                    {!Object.keys(imageProviders.data ?? {}).length && (
                      <option value="">正在读取生图通道…</option>
                    )}
                  </select>
                  {remakeImageModels.length>0 && <select className="chip" aria-label="拉片生图型号"
                    value={selectedImageModel} onChange={e=>setRemakeImageModel(e.target.value)}>
                    {remakeImageModels.map(m=><option key={m}>{m}</option>)}
                  </select>}
                  <select
                    className="chip"
                    value={remakeAspect}
                    onChange={e => setRemakeAspect(e.target.value)}
                    title="可把任意比例原片转为目标成片画幅（如 9:16 转 16:9）"
                  >
                    <option value="">画幅：跟随原片</option>
                    <option value="9:16">画幅：9:16（竖屏）</option>
                    <option value="16:9">画幅：16:9（横屏）</option>
                    <option value="3:4">画幅：3:4（竖版）</option>
                    <option value="4:3">画幅：4:3（横版）</option>
                    <option value="1:1">画幅：1:1（方形）</option>
                  </select>
                </>;
              })()}
              {kickoffMode && <button className="btn ghost" onClick={() => setPop(pop === "style" ? "" : "style")}><Palette size={14} aria-hidden="true"/>风格{paletteCards.length ? " · "+paletteCards.map(c=>c.name).join("、") : styleNote && " · " + styleNote.slice(0,12)}</button>}
              {["idea","episode"].includes(mode) && <button className="btn ghost" onClick={() => setPop(pop === "topic" ? "" : "topic")}><NotebookPen size={14} aria-hidden="true"/>选题{topic && " · " + topic.code}</button>}
              {kickoffMode && <><button className="chip" onClick={() => setPop("settings")}><Ratio size={14} aria-hidden="true"/>{ratio || values?.aspectRatio || "9:16"}</button>
                <button className="btn ghost home-settings" title={`规格预设 · ${PROVIDER_LABEL[creator]} 写 / ${PROVIDER_LABEL[reviewer]} 审 · ${runMode === "manual" ? "手工" : "专家"}`} onClick={() => setPop(pop === "settings" ? "" : "settings")}><span>规格预设{preset && preset.name!=="default"?" · "+preset.name:""}{video.skipVideoGeneration?" · 不生成视频":""} · {PROVIDER_LABEL[creator]} 写 / {PROVIDER_LABEL[reviewer]} 审 · {runMode === "manual" ? "手工" : "专家"}</span></button></>}
              {["idea","episode"].includes(mode)?<div className="quick-start-actions">
                <button data-home-submit className="btn primary" disabled={act.busy || !projectReady || !validVideo} onClick={()=>send()}>{quickStarting?"正在开拍…":"一句话开拍"}</button>
              </div>:<button className="btn primary" style={{ borderRadius: "50%", width: 34, height: 34, padding: 0 }} data-home-submit aria-label="继续" disabled={act.busy || !projectReady || (mode === "delivery" && !destination)} onClick={()=>send()}><ArrowUp size={17} aria-hidden="true"/></button>}
            </div>
            {pop && <Popover kind={pop} close={() => {setPop(choosingResearchOwner&&pop==="project"?"topic":"");if(pop!=="project")setChoosingResearchOwner(false);}} projects={list} projectId={projectId} setProjectId={selectProject}
              topicQuery={topics} projectLabel={projectLabel} configs={configs} listNotice={listNotice}
              key={pop + projectId} project={project.data} topics={(topics.data?.items ?? []).filter(t => t.project_id === projectId)} pickTopic={(t: any) => { if (t.episode_id) { go(`#/e/${t.episode_id}/story`); return; } referenceDraft.change(null);setOriginal(null);setTopic(t); setPop(""); }}
              referenceDraft={referenceDraft} onOriginal={(part:Excerpt)=>{setOriginal(part);setTopic(null);referenceDraft.change(null);setPop("");}} researchOnOpen={choosingResearchOwner} chooseOwner={()=>{setChoosingResearchOwner(true);setPop("project");}}
              addTopic={async (code: string, premise: string, runtime:TopicRuntime) => {
                if(creating){referenceDraft.change(null);setOriginal(null);setTopic({code,premise,runtime,pending:commandId()});setPop("");return;}
                const pid = projectId;
                if (pid !== projectId) setProjectId(pid);
                const r = await cmd("add_topic",{project_id:pid,code,premise,runtime});
                referenceDraft.change(null);setOriginal(null);setTopic({id:r.topicId,code:r.code || code,premise,runtime}); if (pid === projectId) await topics.reload(); setPop("");
              }} styleNote={styleNote} paletteCards={paletteCards} saveStyle={(v: string,cards:PaletteChoice[]) => {setStyleNote(v); setPaletteCards(cards); setPop("");}}
              settings={{video,setVideo,setValidVideo,preset:values,ratio,executorPlan,setExecutorPlan,runMode,setRatio,setRunMode,quick:["idea","episode"].includes(mode),
                advanced:["idea","episode"].includes(mode)?()=>act.run(async()=>{
                  if(referenceDraft.value){setPop("topic");throw new Error("请先确定所选原文的用途");}
                  const pid=await ensureProject(projectId,text.trim().slice(0,12)||"新项目");
                  if(pid!==projectId){setProjectId(pid);rememberProject(pid);}
                  setPop("");setImageKickoff({...prefill,projectId:pid,displayCode:code||(pid===projectId?nextCode():"E01"),
                    importId:await storyImport(pid,original),idea:topic||original?undefined:text,topicId:await topicFor(pid),goal:original?"按所选原文剧情改编。"+text:topic?text:""});
                }):undefined}} />}
          </div>
          {existing && project.error && <p role="alert" className="error">当前项目读取失败 · {project.error} <button className="btn" onClick={project.reload}>重试当前项目</button></p>}
          {imageKickoff && <Kickoff projectId={imageKickoff.projectId} prefill={imageKickoff} pictures={pictures}
            onClose={()=>setImageKickoff(null)}
            onReturn={s=>{
              setPreset(s.preset);setVideo(s.video);setRatio(s.ratio);setRunMode(s.mode);
              setCooperation(s.cooperation);setExecutorPlan(s.executorPlan);setValidVideo(s.validVideo);
              setImageKickoff(null);setPop("settings");
            }}/>}
          {["idea","episode"].includes(mode) && !validVideo && !pop &&
            <p role="alert" className="error">请打开本集生成设置，核对视频通道与画幅。</p>}
          <ErrorLine error={act.error} />
          {mode === "import" && recognized.some(r => r.projectId === projectId) && (
            <div className="card line" style={{ maxWidth: 900, margin: "14px auto", textAlign: "left" }}>
              <h3>识别与归位</h3>
              {recognized.filter(r => r.projectId === projectId).map((r) => (
                <div key={r.importId} className="spread">
                  <div>{r.name} → {r.episode} · {r.purpose === "script_source" ? "剧本（故事来源）" : "故事稿（故事来源）"} · {r.extractionMethod && r.extractionMethod+" · "}{r.parseStatus === "parsed" ? <><span className="ok">已解析</span>{r.diagnostic && <span> · {r.diagnostic}</span>}</> : <span className="error">{r.diagnostic}</span>}{r.preview && <details><summary>查看提取正文（前 800 字符）</summary><pre style={{whiteSpace:"pre-wrap"}}>{r.preview}</pre></details>}</div>
                  <button className="btn primary" disabled={r.parseStatus !== "parsed"} onClick={() => openKickoff(r.projectId,{ ...prefill,goal:text,displayCode:r.episode,importId:r.importId })}>去开工 {r.episode}</button>
                </div>))}
            </div>
          )}
          <div className="row" style={{ justifyContent: "center", marginTop: 22 }}>
            {CHIPS.map((c,i) => <button key={c} className="btn ghost" style={{ borderRadius: 20 }} onClick={() => shortcut(i)}>{c}</button>)}
          </div>
        </div>
        {attention.length > 0 && <section aria-label="正在等候外部服务" className="attention-list"><h2>正在等候外部服务</h2><div className="home-project-grid">{attention.map(a =>
          <a key={a.episodeId} className="epcard col attention-card" href={`#/e/${a.episodeId}/${a.stage || "story"}`}>
            <strong>{a.displayCode}{a.title && " · " + a.title} <AttentionTag item={a}/></strong>
            <span className="muted small">{a.projectName} · {a.reason}</span>
          </a>)}</div></section>}
        <div className="spread" style={{ marginTop: 30 }}><h2>最近项目</h2><a className="muted small" href="#/projects">全部 ›</a></div>
        {listNotice}
        <div className="home-project-grid">
          {list.filter(p => p.recentVisible).sort((a,b)=>b.recentAt-a.recentAt).map((p) => <ProjectCard key={p.id} p={p} />)}
        </div>
        {(recent.length > 0 || remakeSessions.length > 0) && <section aria-label="最近剧集"><h2>最近剧集</h2><div className="home-project-grid">
          {remakeSessions.slice(0, 4).map(rm => (
            <a key={rm.id} className="epcard col" href={`#/remake/${rm.id}`} style={{ borderColor: "rgba(76,125,252,0.55)" }}>
              <strong><span style={{ fontSize: 10, padding: "1px 6px", borderRadius: 4, background: "#4c7dfc", color: "#fff", marginRight: 6 }}>拉片模式</span>{rm.title}</strong>
              <span className="muted small">{rm.projectName} · 第 {rm.step} / 5 步 · {rm.segmentCount} 段</span>
            </a>
          ))}
          {recent.map(({episode, project}) =>
          <a key={episode.id} className="epcard col" href={`#/e/${episode.id}/${episode.currentStage || (episode.state === "delivered" ? "delivery" : "story")}`}>
            <strong>{episode.display_code}{episode.title && " · " + episode.title} <AttentionTag item={attention.find(a=>a.episodeId===episode.id)}/></strong><span className="muted small">{project.name} · {episode.currentStageLabel || (episode.state === "delivered" ? "查看交付" : "打开故事稿")}</span>
          </a>)}</div></section>}
      </main>
    </div>
  );
}

function ProjectCard({ p }: { p: any }) {
  const [menu, setMenu] = useState(false);
  const [savingFolder,setSavingFolder] = useState(false);
  const [editing, setEditing] = useState(false);
  const [name, setName] = useState(p.name);
  const [original, setOriginal] = useState(p.name);
  const wrapper = useRef<HTMLDivElement>(null);
  const act = useAction();
  useEffect(() => {
    if (!menu) return;
    const outside = (e: PointerEvent) => { if (!wrapper.current?.contains(e.target as Node)) setMenu(false); };
    const escape = (e: KeyboardEvent) => { if (e.key === "Escape") setMenu(false); };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("keydown", escape);
    return () => { document.removeEventListener("pointerdown", outside); document.removeEventListener("keydown", escape); };
  }, [menu]);
  const changed = () => dispatchEvent(new Event("projects-changed"));
  const ep=p.recent?.[0];
  const cover=blob(p.cover);
  return (
    <div className="project-card-wrap" ref={wrapper} onContextMenu={e=>{if (!editing) { e.preventDefault(); setMenu(true); }}}>
    <a className="projcard" href={`#/p/${p.id}`}>
      <div className="cover" style={{ backgroundImage: cover ? `linear-gradient(transparent 50%, rgba(0,0,0,.7)), url(${cover})` : undefined }}>
        {ep && <span className={`tag ${ep.tone ?? ""}`} style={{ position: "absolute", left: 10, top: 10 }}>{ep.label || (ep.state==="delivered"?"已交付":"制作中")}</span>}
        <div className="t">{p.name}</div>
      </div>
      <div className="muted small">{p.episodes} 集 · 设定 {p.settingsCount} 条 · {ep ? `${ep.display_code} · ${ep.label || (ep.state==="delivered"?"已交付":"制作中")}` : "尚未开工"}</div>
    </a>
    <button className="btn card-actions" aria-label={`管理项目 ${p.name}`} aria-expanded={menu}
      onClick={()=>setMenu(!menu)}>⋯</button>
    {menu && <div className="card-menu">
      <button className="btn" onClick={()=>{setOriginal(p.name);setName(p.name);setMenu(false);setEditing(true);act.clear();}}>重命名</button>
      <button className="btn" onClick={()=>{setMenu(false);setSavingFolder(true);}}>另存独立项目</button>
      <button className="btn" disabled={act.busy} onClick={()=>act.run(async()=>{
        await cmd("set_recent_visibility", {project_id:p.id, visible:!p.recentVisible}); setMenu(false); changed();
      })}>{p.recentVisible ? "从最近项目移除" : "恢复到最近项目"}</button>
    </div>}
    {savingFolder && <SaveProjectFolder pid={p.id} name={p.name} close={()=>setSavingFolder(false)}/>}
    {editing && <Modal width={380} onClose={()=>setEditing(false)}><form onSubmit={e=>{e.preventDefault();act.run(async()=>{
      await cmd("rename_project",{project_id:p.id, name, expected_name:original});setEditing(false);changed();
    });}}>
      <label className="col">项目名称<input autoFocus value={name} onChange={e=>setName(e.target.value)}/></label>
      <div className="row"><button type="submit" className="btn primary" disabled={act.busy || !name.trim()}>保存名称</button>
      <button type="button" className="btn" onClick={()=>setEditing(false)}>取消</button></div>
      <ErrorLine error={act.error}/>
    </form></Modal>}
    {!editing && <ErrorLine error={act.error}/>}
    </div>
  );
}

function NewEpisodeImageChannel() {
  const channel = useQuery<{provider:string|null;model:string|null}>("system_image_channel");
  const providers = useQuery<Record<string,{capabilities:{label?:string}}>>("image_providers");
  const id = channel.data?.provider;
  const label = id ? providers.data?.[id]?.capabilities.label || id : "未配置";
  return <div>生图通道　{channel.error || providers.error || (!channel.data || !providers.data ? "读取中…" : [label,channel.data.model].filter(Boolean).join(" · "))}</div>;
}

function Popover({ configs, listNotice, topicQuery, projectLabel, kind, close, projects, projectId, setProjectId, topics, pickTopic, addTopic, styleNote, paletteCards, saveStyle, onOriginal, chooseOwner, researchOnOpen, referenceDraft, settings }: any) {

  const style = { position: "static", width: "auto", margin: "0 14px 14px" } as const;
  const [draft, setDraft] = useState<string>(styleNote);
  const [picked,setPicked]=useState<PaletteChoice[]>(paletteCards);
  const [research,setResearch]=useState(!!researchOnOpen);

  const [browseDraft,setBrowseDraft]=useState(false);
  const existing=!!projectId&&!projectId.startsWith("__new");
  const manualRuntime=useManualRuntime();
  const [topicCode, setTopicCode] = useState("");
  const [premise, setPremise] = useState("");
  const act = useAction();
  if (kind === "project") return (
    <div className="pop" style={style}>
      <h3>选择项目</h3>{listNotice}
      <div className="row">{projects.map((p: any) => <button key={p.id} className={`pill ${p.id === projectId ? "on" : ""}`} onClick={() => { setProjectId(p.id); close(); }}>{projectName(p,projects)}</button>)}
        <button className={`pill ${projectId === "__new" ? "on" : ""}`} onClick={() => { setProjectId("__new"); close(); }}>＋ 新项目（设定为空）</button>
        {!!configs.data?.some((c:any)=>c.configId!=="_template") && <details><summary>用模板新建项目</summary>{configs.data?.filter((c: any) => c.configId !== "_template").map((c: any) => <button key={c.configId} className={`pill ${projectId === "__new:" + c.configId ? "on" : ""}`} onClick={() => { setProjectId("__new:" + c.configId); close(); }}>＋ 新项目（{c.name} 配置）</button>)}</details>}
      </div>
      {configs.error ? <p role="alert" className="error">项目配置读取失败 · {configs.error} <button className="btn" onClick={configs.reload}>重试项目配置</button></p>
        : !configs.data && <p role="status">正在读取项目配置…</p>}
    </div>);
  if (kind === "style") return (
    <div className="pop" style={style}>
      <h3>本集画面风格</h3>
      <ResourceBrowser kind="palette" episodePicker={{selected:picked,change:setPicked}} homePicker/>
      <label className="col">本集风格说明<input value={draft} onChange={e => setDraft(e.target.value)} placeholder="例如：清晨冷光，纸船保留暖红色" /></label>
      <div className="row"><button className="btn primary" onClick={() => saveStyle(draft.trim(),picked)}>应用到本集</button><button className="btn" onClick={() => saveStyle("",[])}>使用项目默认</button></div>
    </div>);
  if (kind === "topic") return (
    <div className="pop col" style={style}><h3>{projectLabel} · 选题池</h3>
      {existing&&!topicQuery.data&&!topicQuery.error&&<p role="status">正在读取项目选题…</p>}
      {topicQuery.error&&<span className="error">{topicQuery.error} <button className="btn" onClick={topicQuery.reload}>重新读取</button></span>}
      <div className="home-topic-list">{topics.filter(isKickoffTopic).map((t: any) =>
        <button key={t.id} className="btn ghost home-topic-option" onClick={() => pickTopic(t)}>
          <b>{t.code}</b><span>{t.title && <strong className="topic-option-title">{t.title}</strong>}<TopicRuntimeTag target={t.runtime}/><span className="topic-option-summary">{t.premise}</span></span><span>选用</span>
        </button>)}</div>
      {existing&&topicQuery.data&&!topics.some(isKickoffTopic)&&
        <span className="muted small">{topicQuery.data.usedCodes.length?"本项目目前没有可开工的候选卡。":"本项目还没有选题卡。"}可以填写故事前提新建一张，也可以展开选题研究。</span>}
      {referenceDraft.value&&<ResearchReference reference={referenceDraft.value} replace={()=>setBrowseDraft(true)} clear={()=>referenceDraft.change(null)}/>}
      {referenceDraft.value&&<div className="row"><button className="btn primary" onClick={()=>onOriginal(referenceDraft.value)}>按原文改编</button>
        <button className="btn" onClick={()=>existing?setResearch(!research):chooseOwner()}>{existing?"参考这段内容想新题":"选择已有项目研究备选题"}</button></div>}
      <div className="row"><input placeholder="编号（自动生成）" value={topicCode} onChange={e => setTopicCode(e.target.value)} /><input placeholder="故事想法" value={premise} onChange={e => setPremise(e.target.value)} /></div>
      {premise.trim() && manualRuntime.fields}
      <div className="row"><button className="btn primary" disabled={!projectId || !premise.trim() || act.busy} onClick={() => act.run(() => {
        if (topicQuery.data?.usedCodes.includes(topicCode.trim())) throw new Error("该选题编号已存在，请选择原卡或换一个编号");
        return addTopic(topicCode.trim(),premise.trim(),manualRuntime.read());
      })}>保存并选用</button>{projectId && !projectId.startsWith("__new") && <a className="btn" href={`#/p/${projectId}/topics`}>查看全部选题</a>}{!referenceDraft.value&&<button className="btn" onClick={()=>{setBrowseDraft(true);}}>从知识库选参考</button>}
        {existing&&!referenceDraft.value&&<button className="btn" aria-expanded={research} onClick={()=>setResearch(!research)}>{research?"收起选题研究":"让 AI 想选题"}</button>}</div>
      {existing&&research&&<TopicResearch projectId={projectId} poolChanged={topicQuery.reload} hidePicker referenceDraft={referenceDraft} onPick={pickTopic}/>}
      {browseDraft&&<Modal width={960} onClose={()=>setBrowseDraft(false)}><button className="btn" onClick={()=>setBrowseDraft(false)}>返回选题</button>
        <ResourceBrowser kind="knowledge" storyPicker onChoose={part=>{referenceDraft.change(part);setBrowseDraft(false);}}/></Modal>}<ErrorLine error={act.error} />
    </div>);
  return <div className="pop col" style={style}><h3>本集生成设置</h3>
    <div className="row" style={{gap:24}}><label>画幅　<select aria-label="画幅" value={settings.ratio} onChange={e => settings.setRatio(e.target.value)}><option value="">沿用预设（{settings.preset?.aspectRatio || "9:16"}）</option>{["9:16","16:9","1:1","2:3","3:2","3:4","4:3","21:9"].map(v => <option key={v}>{v}</option>)}</select></label>
    <SkipVideo value={settings.video} change={settings.setVideo}/></div>
    <ExecutorPlanFields plan={settings.executorPlan} onChange={settings.setExecutorPlan}/>
    <NewEpisodeImageChannel/>
    <VideoProfiles music pid={projectId} value={{...settings.preset,...settings.video}} aspectRatio={settings.ratio || settings.preset?.aspectRatio || "9:16"}
      onValidityChange={settings.setValidVideo} change={v=>settings.setVideo({...settings.video,videoChannel:v.videoChannel,videoProfileId:v.videoProfileId,musicChannel:v.musicChannel})}/>
    <label>运行模式　<select aria-label="运行模式" value={settings.runMode} onChange={e => settings.setRunMode(e.target.value)}><option value="expert">专家</option><option value="manual">手工</option></select></label>
    {settings.quick && <p className="muted small">{settings.video.skipVideoGeneration?"保留本集的起草与审核设置。":settings.runMode==="manual"?"开工后进入本集，由你逐阶段推进。":"专家自动选稿、派返修并推进到交片。开拍后可以关闭页面。"}</p>}
    {settings.advanced && <button className="btn" onClick={settings.advanced}>调整完整开工设置…</button>}
    <button className="btn primary" onClick={close}>完成</button></div>;
}
