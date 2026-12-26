import { ExportPackage, useExportProject } from "./SocialPublisher";
import {RoleModelSelect, remakeSlot} from "./RoleModelSelect";
import { useCallback, useEffect, useRef, useState } from "react";
import { ArrowLeft, Check, MessageSquare, Package, RefreshCw, SlidersHorizontal, X } from "lucide-react";
import { remakeApi, videoApi } from "./api";
import { Modal, usePoll, useQuery } from "./ui";
import { RemakeAnalysisProgress, ObservationState, type AnalysisProgress } from "./RemakeAnalysisProgress";
import { FourPlatformCopyPanel } from "./FourPlatformCopyPanel";

type RemakeSegment = {
  id: string;
  order: number;
  start: number;
  end: number;
  duration: number;
  cutSource: string;
  label: string;
  clipPath?: string;
};

type RemakeAsset = {
  id: string;
  category: "character" | "scene" | "prop" | "added_role";
  title: string;
  origName: string;
  origClipUrl?: string;
  captionPending?: boolean;
  captionError?: string;
  imageVersions?: string[];
  actionMode: "replace" | "generate" | "keep" | "remove";
  boundAssetName: string;
  boundAssetNote: string;
  boundImagePath?: string;
  boundImageUrl?: string;
  boundLibraryId?: string;
  promptDesc: string;
  segments: string[];
  isAddedRole?: boolean;
  addedActionBySegment?: Record<string, string>;
};

type ProjectLibItem = {
  id: string;
  name: string;
  category: string;
  usage: string;
  sha256: string;
  imageUrl: string;
};

type Comparison = {status:string; startedAt?:number; finishedAt?:number; evidence?:string; error?:string; suggestion?:string; originalPrompt?:string; changeNote?:string};
type RemakeState = {
  id: string;
  title: string;
  projectId: string;
  projectName: string;
  initialInstructions: string;
  models: {
    visionModel: string;
    promptModel: string;
    visionEffort?: string;
    writingEffort?: string;
    imageProvider: string;
    imageModel?: string;
    targetAspect?: string;
    imageAspect: string;
    videoChannel: string;
  };
  step: number;
  analysisProgress?: AnalysisProgress;
  video: { duration: number; width: number; height: number; fps: number; aspect: string; filename: string };
  cutAnalysis: { threshold: number; sceneCuts: number[]; silencePoints: number[]; waveform: number[] };
  segments: RemakeSegment[];
  assets: RemakeAsset[];
  prompts: Record<string, {
    segmentId: string;
    duration: number;
    bindings: Array<{ pictureLabel: string; subjectLabel: string; assetId: string; name: string; category: string; imageUrl?: string }>;
    promptText: string;
    lockedHeader?:string;
    aiWritten?: boolean;
    validation: { ok: boolean; errors: string[]; boundCount: number; maxImages: number };
  }>;
  videos: Record<string, {
    segmentId: string;
    status: string;
    statusText?: string;
    version: number;
    versionLabel: string;
    selectedVersion?: number;
    versions?: Array<{ version: number; versionLabel: string; videoPath: string; comparison?: Comparison; createdAt?: number }>;
    duration: number;
    channel: string;
    account?: string;
    taskId?: string;
    canResubmitVideo?: boolean;
    retryToken?: string;
    startedAt?: number;
    finishedAt?: number | null;
    elapsedSec?: number;
    retryCount?: number;
    error?: string;
  }>;
  h3Package?: {
    filename: string;
    path: string;
    segmentCount: number;
    assetCount: number;
    sizeBytes: number;
    createdAt: number;
  } | null;
  bgm?: {
    channel?:string;
    canRecover?:boolean;
    terminal?:boolean;
    status: string;
    statusText?: string;
    prompt?: string;
    exclude?: string;
    audioPath?: string;
    useInFinecut?: boolean;
    gainDb?: number;
    account?: string;
    taskId?: string;
    startedAt?: number;
    finishedAt?: number | null;
    elapsedSec?: number;
    retryCount?: number;
    error?: string;
  } | null;
  finecut: {
    captionStyle: "brand" | "ticket" | "classic" | "off";
    captions: Array<{ t0: number; t1: number; text: string; kicker?: string }>;
    includeBrandOutro: boolean;
    outputVideo: string | null;
    renderedAt?: number;
  };
  publishCopyError?: string;
  publishCopy: {
    platforms: Record<"tiktok" | "facebook" | "instagram" | "youtube", {
      platform: string;
      title: string;
      description: string;
      hashtags: string;
      tags: string;
    }>;
    markdown: string;
  } | null;
  assistantChat?: Array<{
    id: string;
    role: "user" | "assistant";
    text: string;
    modifiedSegments?: string[];
    imageId?: string;
    segmentId?: string;
    createdAt: number;
  }>;
  updatedAt?: number;
};

const STEPS = [
  { n: 1, title: "01 智能影片分隔", sub: "算法 + 手工剪辑轴" },
  { n: 2, title: "02 素材与角色绑定", sub: "卡片墙 · 取舍/补角色" },
  { n: 3, title: "03 提示词与绑定资产", sub: "全单图 Ref2VA ≤9" },
  { n: 4, title: "04 生成视频", sub: "全宽出片 · 逐段重生成" },
  { n: 5, title: "05 精剪与成片", sub: "品牌大字幕 · 四平台文案" },
];

const fmtTime = (s: number) => {
  const m = Math.floor(s / 60);
  const sec = (s % 60).toFixed(2).padStart(5, "0");
  return `${String(m).padStart(2, "0")}:${sec}`;
};

async function apiJson<T>(url: string, init?: RequestInit): Promise<T> {
  const method = (init?.method || "GET").toUpperCase();
  const rel = url.replace(/^\/api\/remake\/?/, "");
  const body = init?.body ? JSON.parse(String(init.body)) : undefined;
  return remakeApi<T>(method, rel, body);
}

export default function RemakeWorkspace({ id }: { id: string }) {
  const [state, setState] = useState<RemakeState | null>(null);
  const access=useExportProject("remake",state?.projectId || "");
  const [activeStep, setActiveStep] = useState<number>(1);
  const [busy, setBusy] = useState<string>("");
  const [analysisProgress, setAnalysisProgress] = useState<AnalysisProgress>();
  const confirming = useRef(false);
  const analysisRead = useRef(0);
  const analysisRunning = analysisProgress?.status === "running";
  const cutsLocked = analysisRunning || confirming.current;
  const [error, setError] = useState<string>("");
  const [selectedSegIdx, setSelectedSegIdx] = useState<number>(0);
  const [selectedIndices, setSelectedIndices] = useState<number[]>([0]);
  const [playTime, setPlayTime] = useState<number>(0);
  const [threshold, setThreshold] = useState<number>(0.12);
  const [timelineZoom, setTimelineZoom] = useState<number>(1);
  const trackRef = useRef<HTMLDivElement | null>(null);
  const dragCutRef = useRef<{ idx: number; startX: number; origTime: number; minT: number; maxT: number; currentSegs: RemakeSegment[] } | null>(null);
  const [assetFilter, setAssetFilter] = useState<string>("all");
  const [showAddRole, setShowAddRole] = useState<boolean>(false);
  const [reconcileReport, setReconcileReport] = useState<{
    overallConcept: string;
    summary: { reuse: number; replaceImage: number; addState: number };
    items: Array<{
      action: "reuse" | "replace_image" | "add_state";
      category: string;
      assetId: string;
      origName: string;
      stateLabel?: string;
      previousTarget?: string;
      plannedTarget?: string;
      segments: string[];
      reason?: string;
    }>;
  } | null>(null);
  const [newRoleName, setNewRoleName] = useState<string>("女主人");
  const [newRoleImageUrl, setNewRoleImageUrl] = useState<string>("");
  const [newRoleSegs, setNewRoleSegs] = useState<string[]>([]);
  const [newRoleAction, setNewRoleAction] = useState<string>("");
  const [projectLibrary, setProjectLibrary] = useState<ProjectLibItem[]>([]);
  const [pickerAssetId, setPickerAssetId] = useState<string | null>(null);
  const [pickerSearch, setPickerSearch] = useState<string>("");
  const [generatingAssets, setGeneratingAssets] = useState<Record<string, boolean>>({});
  const [selectedPromptSeg, setSelectedPromptSeg] = useState<string>("S01");
  const modelCatalog = useQuery<any>("model_catalog", {video_only:true});
  const writingCatalog = useQuery<any>("model_catalog");
  const imageProviders = useQuery<any>("image_providers");
  const [rhAccounts, setRhAccounts] = useState<Array<{ name: string; isDefault?: boolean }>>([]);
  const videoRef = useRef<HTMLVideoElement | null>(null);

  useEffect(() => {
    videoApi<Array<{ name: string; isDefault?: boolean }>>("GET", "accounts").then(rows => setRhAccounts(rows || [])).catch(() => {});
  }, []);
  useEffect(() => {
    remakeApi<{ items?: ProjectLibItem[] }>("GET", `sessions/${id}/project-library`)
      .then(d => setProjectLibrary(d?.items || []))
      .catch(() => {});
  }, [id, activeStep]);

  const load = useCallback(async () => {
    try {
      const data = await apiJson<RemakeState>(`/api/remake/sessions/${id}`);
      setState(data);
      setAnalysisProgress(data.analysisProgress);
      setActiveStep(data.step || 1);
      setThreshold(data.cutAnalysis?.threshold ?? 0.12);
      if (data.segments[0] && !data.prompts[selectedPromptSeg]) {
        setSelectedPromptSeg(data.segments[0].id);
      }
    } catch (e: any) {
      setError(e.message || "加载拉片任务失败");
    }
  }, [id]);

  useEffect(() => { void load(); }, [load]);

  const refreshAnalysis = useCallback(async () => {
    const read = ++analysisRead.current;
    const latest = await apiJson<RemakeState>(`/api/remake/sessions/${id}`);
    if (read !== analysisRead.current) return;
    setAnalysisProgress(latest.analysisProgress);
    // Update the workspace only on handoff. Polling while editing cuts must preserve local edits.
    if (latest.step >= 2 && latest.analysisProgress?.status === "completed") {
      setState(current => current?.step === 1 ? latest : current);
    }
  }, [id]);

  // The background operation can start in another tab or survive this page's original POST.
  usePoll(!!state && (activeStep === 1 || analysisRunning || confirming.current), () => {
    if (!document.hidden) return refreshAnalysis();
  }, 3000);

  const previousStep = useRef<number>();
  useEffect(() => {
    if (previousStep.current === 1 && (state?.step ?? 0) >= 2) {
      setActiveStep(current => current === 1 ? 2 : current);
    }
    previousStep.current = state?.step;
  }, [state?.step]);

  async function runAction(label: string, fn: () => Promise<RemakeState>) {
    setBusy(label);
    setError("");
    try {
      const updated = await fn();
      ++analysisRead.current;
      if (updated.analysisProgress) setAnalysisProgress(updated.analysisProgress);
      setState(updated);
      return updated;
    } catch (e: any) {
      setError(e.message || "操作失败");
      return null;
    } finally {
      setBusy("");
    }
  }

  async function confirmSegments(cancelPending = false) {
    if (confirming.current || analysisRunning) return;
    confirming.current = true;
    try {
      const result = await runAction("后台识别视频并自动绑定素材", () =>
        apiJson<RemakeState>(`/api/remake/sessions/${id}/segments/confirm${cancelPending ? "?cancel_pending=true" : ""}`, { method: "POST" }));
      if (result && result.step >= 2) setActiveStep(current => current === 1 ? 2 : current);
    } finally {
      confirming.current = false;
      void refreshAnalysis().catch(() => {});
    }
  }

  const [nowSec, setNowSec] = useState(() => Math.floor(Date.now() / 1000));
  const [bgmChannel,setBgmChannel]=useState("default");
  const [musicDefault,setMusicDefault]=useState("");
  useEffect(()=>{
    const reload=()=>{void videoApi<{channel:string}>("GET","music-channel").then(r=>setMusicDefault(r.channel)).catch(()=>setMusicDefault(""));};
    reload();window.addEventListener("music-channel-changed",reload);
    return ()=>window.removeEventListener("music-channel-changed",reload);
  },[]);
  const [bgmPromptDraft, setBgmPromptDraft] = useState("");
  const [showAssistant, setShowAssistant] = useState(false);
  const [showModels, setShowModels] = useState(false);
  const [compareModalSeg, setCompareModalSeg] = useState<string | null>(null);
  const [chatInput, setChatInput] = useState("");
  const [chatBusy, setChatBusy] = useState(false);
  const [compareImage,setCompareImage] = useState("");
  const [imageSegment, setImageSegment] = useState<string | null>(null);
  const contextualSegment = compareImage ? imageSegment : activeStep === 3 ? selectedPromptSeg : null;
  const [showSegmentImages,setShowSegmentImages] = useState(false);
  const chatContext = useRef(0);
  function selectAssistantSegment(segment: string, image = "") {
    chatContext.current++;
    setSelectedPromptSeg(segment);
    setCompareImage(image);
    setImageSegment(image ? segment : null);
    setShowSegmentImages(false);
    visualTurn.current = "";
  }
  useEffect(() => {
    selectAssistantSegment("S01");
    setChatInput("");
  }, [id]);
  const visualTurn = useRef("");
  async function attachImage(file:File) {
    const context = chatContext.current;
    const form = new FormData();
    form.append("file",file);
    setChatBusy(true);
    try {
      const result = await remakeApi<{imageId:string}>("POST",`sessions/${id}/assistant/image`,undefined,form);
      if (context === chatContext.current) {
        selectAssistantSegment(selectedPromptSeg, result.imageId);
        setImageSegment(contextualSegment);
      }
    } catch(e:any){ setError(e.message); } finally {setChatBusy(false);}
  }
  async function sendAssistant(message:string) {
    message = message.trim() || (compareImage ? "请比较这张结果图与对应原片的可见差异。" : "");
    if (chatBusy || !message) return;
    const context = chatContext.current;
    setChatBusy(true);
    setError("");
    try {
      if(!visualTurn.current) visualTurn.current=crypto.randomUUID();
      const result = await remakeApi<RemakeState>("POST",`sessions/${id}/assistant/chat`,{
        message, currentSegmentId:contextualSegment,
        turnId:visualTurn.current, imageId:compareImage || null});
      setState(current => current?.id === result.id ? result : current);
      if(context !== chatContext.current) return;
      visualTurn.current="";
      if(compareImage && result.assistantChat?.[result.assistantChat.length-1]?.imageId) setCompareImage(result.assistantChat[result.assistantChat.length-1].imageId!);
      setChatInput("");
    } catch(e:any){setError(e.message);} finally {setChatBusy(false);}
  }
  const chatEndRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    chatEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [state?.assistantChat?.length, showAssistant]);

  useEffect(() => {
    if (state?.bgm?.prompt && !bgmPromptDraft) {
      setBgmPromptDraft(state.bgm.prompt);
    }
  }, [state?.bgm?.prompt, bgmPromptDraft]);

  // Auto-poll + 1-second live elapsed timer while any segment video or optional BGM is actively running on RunningHub
  useEffect(() => {
    if (!state) return;
    const activeStatuses = ["queued", "uploading", "submitting", "generating", "retrying"];
    const anyVideoActive = Object.values(state.videos || {}).some(v => activeStatuses.includes(v.status) || v.versions?.some(h => ["queued","running"].includes(h.comparison?.status ?? "")));
    const bgmActive = !!(state.bgm && activeStatuses.includes(state.bgm.status));
    if (!anyVideoActive && !bgmActive) return;
    const tickTimer = window.setInterval(() => setNowSec(Math.floor(Date.now() / 1000)), 1000);
    const pollTimer = window.setInterval(async () => {
      try {
        const latest = await apiJson<RemakeState>(`/api/remake/sessions/${id}`);
        setState(latest);
      } catch {
        // ignore transient poll error
      }
    }, 4000);
    return () => {
      window.clearInterval(tickTimer);
      window.clearInterval(pollTimer);
    };
  }, [id, state]);

  // Live 3-second auto-refresh while Step 2 is generating single/batch prop images so each card pops in immediately as soon as it finishes
  useEffect(() => {
    const anyCardGen = Object.values(generatingAssets).some(Boolean);
    const isStep2Busy = activeStep === 2 && (anyCardGen || (!!busy && busy.includes("生")));
    if (!isStep2Busy) return;
    const pollTimer = window.setInterval(async () => {
      try {
        const latest = await apiJson<RemakeState>(`/api/remake/sessions/${id}`);
        setState(latest);
      } catch {
        // ignore transient poll error
      }
    }, 3000);
    return () => window.clearInterval(pollTimer);
  }, [id, activeStep, busy, generatingAssets]);

  const fmtElapsed = (sec: number) => {
    const s = Math.max(0, Math.floor(sec));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return m > 0 ? `${m}分${String(r).padStart(2, "0")}秒` : `${r}秒`;
  };

  async function handleExportH3Canvas() {
    if (!state) return;
    const updated = await runAction("打包并校验 H3 画布项目包 (.h3project.zip)", () =>
      apiJson<RemakeState>(`/api/remake/sessions/${state.id}/h3-package`, { method: "POST", body: JSON.stringify({}) })
    );
    if (updated?.h3Package) {
      const a = document.createElement("a");
      a.href = `/api/remake/sessions/${state.id}/h3-package/download?t=${Date.now()}`;
      a.download = updated.h3Package.filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
    }
  }

  if (!state) {
    return <div style={{ padding: 32, color: "#9ea4b2" }}>{error || "正在加载拉片对标改造工作台…"}</div>;
  }

  const totalDur = Math.max(state.video.duration || 1, 0.1);
  const curSeg = state.segments[selectedSegIdx] || state.segments[0];

  // ---------- Step 1 NLE cut operations ----------
  function toggleSelectSegment(idx: number, multi: boolean) {
    setSelectedSegIdx(idx);
    if (state && state.segments[idx] && videoRef.current) {
      videoRef.current.currentTime = state.segments[idx].start;
      setPlayTime(state.segments[idx].start);
    }
    if (!multi) {
      setSelectedIndices([idx]);
    } else {
      setSelectedIndices(prev => prev.includes(idx) ? (prev.length > 1 ? prev.filter(x => x !== idx) : prev) : [...prev, idx].sort((a, b) => a - b));
    }
  }

  function renumberSegments(segs: RemakeSegment[]): RemakeSegment[] {
    return segs.map((s, i) => ({
      ...s,
      id: `S${String(i + 1).padStart(2, "0")}`,
      order: i + 1,
      duration: Number((s.end - s.start).toFixed(2)),
      label: `段 ${String(i + 1).padStart(2, "0")}`,
    }));
  }

  async function splitAtPlayhead() {
    if (!state) return;
    const t = Number((videoRef.current?.currentTime ?? playTime).toFixed(2));
    const idx = state.segments.findIndex(s => t > s.start + 0.6 && t < s.end - 0.6);
    if (idx < 0) {
      setError("请先将播放头移动到某一段内部（距边缘至少 0.6 秒）再点击剪开");
      return;
    }
    const seg = state.segments[idx];
    const nextSegs = renumberSegments([
      ...state.segments.slice(0, idx),
      { ...seg, end: t, cutSource: "manual" },
      { ...seg, start: t, cutSource: "manual" },
      ...state.segments.slice(idx + 1),
    ]);
    const u = await runAction("手动剪开片段", () => apiJson(`/api/remake/sessions/${state.id}/segments`, { method: "PUT", body: JSON.stringify({ segments: nextSegs }) }));
    if (u) { setSelectedSegIdx(idx + 1); setSelectedIndices([]); }
  }

  async function mergeSelected() {
    if (!state) return;
    const sorted = Array.from(new Set(selectedIndices)).filter(i => i >= 0 && i < state.segments.length).sort((a, b) => a - b);
    if (sorted.length < 2) {
      setError("请先勾选或按住 Cmd/Ctrl 选中至少 2 个相邻片段再合并");
      return;
    }
    for (let k = 1; k < sorted.length; k++) {
      if (sorted[k] !== sorted[k - 1] + 1) {
        setError("只能合并相邻的片段（例如段 02 和段 03），请取消不相邻的勾选");
        return;
      }
    }
    const first = sorted[0];
    const last = sorted[sorted.length - 1];
    const merged = { ...state.segments[first], end: state.segments[last].end, cutSource: "manual" };
    const nextSegs = renumberSegments([
      ...state.segments.slice(0, first),
      merged,
      ...state.segments.slice(last + 1),
    ]);
    const u = await runAction(`合并选中的 ${sorted.length} 个片段`, () => apiJson(`/api/remake/sessions/${state.id}/segments`, { method: "PUT", body: JSON.stringify({ segments: nextSegs }) }));
    if (u) { setSelectedSegIdx(first); setSelectedIndices([]); }
  }

  function startDragCut(idx: number, e: React.MouseEvent) {
    if (!state || cutsLocked || idx < 0 || idx >= state.segments.length - 1) return;
    e.preventDefault();
    e.stopPropagation();
    const a = state.segments[idx];
    const b = state.segments[idx + 1];
    const minT = Number((a.start + 0.6).toFixed(2));
    const maxT = Number((b.end - 0.6).toFixed(2));
    dragCutRef.current = { idx, startX: e.clientX, origTime: a.end, minT, maxT, currentSegs: state.segments };

    const onMove = (ev: MouseEvent) => {
      const d = dragCutRef.current;
      const trackW = trackRef.current?.getBoundingClientRect().width || 800;
      if (!d) return;
      const dx = ev.clientX - d.startX;
      const dt = (dx / trackW) * totalDur;
      const nextT = Number(Math.max(d.minT, Math.min(d.maxT, d.origTime + dt)).toFixed(2));
      const nextSegs = d.currentSegs.map((s, i) =>
        i === d.idx
          ? { ...s, end: nextT, duration: Number((nextT - s.start).toFixed(2)), cutSource: "manual" }
          : i === d.idx + 1
          ? { ...s, start: nextT, duration: Number((s.end - nextT).toFixed(2)), cutSource: "manual" }
          : s
      );
      d.currentSegs = nextSegs;
      setState(prev => prev ? { ...prev, segments: nextSegs } : prev);
      setPlayTime(nextT);
      if (videoRef.current) videoRef.current.currentTime = nextT;
    };

    const onUp = () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
      const d = dragCutRef.current;
      dragCutRef.current = null;
      if (d) {
        void runAction("保存拖拽后的切点", () => apiJson(`/api/remake/sessions/${state.id}/segments`, { method: "PUT", body: JSON.stringify({ segments: d.currentSegs }) }));
      }
    };

    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  }

  function seekOnTrack(e: React.MouseEvent) {
    if (!trackRef.current) return;
    const rect = trackRef.current.getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left) / Math.max(rect.width, 1)));
    const t = Number((ratio * totalDur).toFixed(2));
    setPlayTime(t);
    if (videoRef.current) videoRef.current.currentTime = t;
  }

  async function nudgeCut(idx: number, deltaSec: number) {
    if (!state || idx < 0 || idx >= state.segments.length - 1) return;
    const a = state.segments[idx];
    const b = state.segments[idx + 1];
    const nextT = Number(Math.max(a.start + 0.6, Math.min(b.end - 0.6, a.end + deltaSec)).toFixed(2));
    const nextSegs = state.segments.map((s, i) =>
      i === idx ? { ...s, end: nextT, cutSource: "manual" } : i === idx + 1 ? { ...s, start: nextT, cutSource: "manual" } : s
    );
    await runAction("微调切点", () => apiJson(`/api/remake/sessions/${state.id}/segments`, { method: "PUT", body: JSON.stringify({ segments: nextSegs }) }));
  }

  const canMergeSelected = selectedIndices.length >= 2 && selectedIndices.every((v, i, arr) => i === 0 || v === arr[i - 1] + 1);

  async function updateModels(patch: Partial<RemakeState["models"]>) {
    if (!state) return;
    await runAction("保存模型配置", () => apiJson(`/api/remake/sessions/${state.id}/models`, { method: "PUT", body: JSON.stringify({ models: patch }) }));
  }

  const filteredAssets = state.assets.filter(a => assetFilter === "all" || a.category === assetFilter);

  const hasPrompts = Object.keys(state.prompts || {}).length > 0;
  const hasVideos = Object.keys(state.videos || {}).length > 0;
  const maxUnlocked = Math.max(state.step, hasVideos ? 5 : hasPrompts ? 4 : state.step);
  const targetAr = state.models.targetAspect || state.models.imageAspect || state.video.aspect;
  const arConverted = Boolean(targetAr && state.video.aspect && targetAr !== state.video.aspect);

  return (
    <div className="rm-shell">
      {/* Unified Top Studio Header + Horizontal 5-Step Progress Bar */}
      <header className="rm-topbar">
        <div className="rm-topbar-main">
          <div className="rm-topbar-left">
            <button type="button" className="btn ghost rm-back-btn" onClick={() => { location.hash = "#/"; }} title="返回首页创作">
              <ArrowLeft size={15} />
              <span>首页</span>
            </button>
            <div className="rm-title-block">
              <div className="rm-title-row">
                <strong className="rm-title" title={`${state.projectName} / ${state.title}`}>{state.projectName} / {state.title}</strong>
                <span className="rm-pill blue">拉片模式</span>
                <span className={`rm-pill ${arConverted ? "violet" : "neutral"}`}>
                  {arConverted ? `原片 ${state.video.aspect} → 目标 ${targetAr}` : `画幅 ${targetAr}`}
                </span>
                <span className="rm-pill green">无审核</span>
              </div>
              {state.initialInstructions && (
                <div className="rm-subtitle" title={state.initialInstructions}>导演初步指令：{state.initialInstructions}</div>
              )}
            </div>
          </div>

          <div className="rm-topbar-actions">
            {busy && !(confirming.current && analysisRunning) && <span className="rm-busy-pill">⏳ {busy}…</span>}
            <button
              type="button"
              className={`btn rm-icon-btn${showModels ? " is-active" : ""}`}
              aria-expanded={showModels}
              onClick={() => setShowModels(v => !v)}
            >
              <SlidersHorizontal size={14} />
              <span>模型与通道</span>
            </button>
            {(activeStep >= 2 && activeStep <= 4) && (
              <button
                type="button"
                className={`btn rm-icon-btn${showAssistant ? " is-active" : ""}`}
                aria-expanded={showAssistant}
                onClick={() => setShowAssistant(v => !v)}
              >
                <MessageSquare size={14} />
                <span>AI 助手{(state.assistantChat?.length ?? 0) > 0 ? ` (${state.assistantChat?.length})` : ""}</span>
              </button>
            )}
            {activeStep === 1 && (
              <button className="btn primary" disabled={!!busy || cutsLocked} onClick={() => confirmSegments()}>确认分段，进入第 2 步 →</button>
            )}
            {activeStep === 2 && (
              <button className="btn primary" disabled={!!busy} onClick={async () => {
                const u = await runAction("生成全单图 Ref2VA 提示词", () => apiJson(`/api/remake/sessions/${state.id}/prompts/build`, { method: "POST" }));
                if (u) { setSelectedPromptSeg(u.segments[0]?.id || "S01"); setActiveStep(3); }
              }}>确认素材，进入第 3 步 →</button>
            )}
            {activeStep === 3 && (
              <button className="btn primary" disabled={!!busy} onClick={() => setActiveStep(4)}>进入第 4 步：生成视频 →</button>
            )}
            {activeStep === 4 && (
              <button className="btn primary" disabled={!!busy} onClick={async () => {
                const u = await runAction("按剧情自动配字幕、精剪出片并生成四平台文案", () => apiJson(`/api/remake/sessions/${state.id}/finecut/render`, {
                  method: "POST",
                  body: JSON.stringify({
                    captionStyle: state.finecut.captionStyle || "brand",
                    captions: state.finecut.captions.length ? state.finecut.captions : null,
                    autoCaptions: !state.finecut.captions.length,
                    includeBrandOutro: state.finecut.includeBrandOutro,
                  }),
                }));
                if (u) setActiveStep(5);
              }}>进入第 5 步：精剪与成片 →</button>
            )}
          </div>
        </div>

        {/* Horizontal 5-Step Progress Bar */}
        <nav className="rm-stepper" aria-label="拉片 5 步流程">
          {STEPS.map(st => {
            const isCur = activeStep === st.n;
            const isDone = !isCur && (st.n < activeStep || st.n < state.step || (st.n === 3 && hasPrompts && activeStep >= 4));
            const enabled = st.n <= maxUnlocked;
            return (
              <button
                key={st.n}
                type="button"
                disabled={!enabled}
                onClick={() => enabled && setActiveStep(st.n)}
                className={`rm-step${isCur ? " active" : ""}${isDone ? " done" : ""}${!enabled ? " locked" : ""}`}
              >
                <span className="rm-step-num">{isDone ? <Check size={12} /> : st.n}</span>
                <span className="rm-step-text">
                  <span className="rm-step-title">{st.title.replace(/^0\d\s*/, "")}</span>
                  <span className="rm-step-sub">{st.sub}</span>
                </span>
              </button>
            );
          })}
        </nav>

        {/* Collapsible Model & Channel Configuration Drawer */}
        {showModels && (
          <div className="rm-models-drawer">
            <div className="rm-models-head">
              <div>
                <strong>模型与通道配置</strong>
                <span className="muted small" style={{ marginLeft: 10 }}>修改后自动保存并应用于当前拉片任务</span>
              </div>
              <button type="button" className="btn ghost" style={{ padding: "4px 8px" }} onClick={() => setShowModels(false)}>
                <X size={15} />
              </button>
            </div>
            <div className="rm-models-grid">
              <div className="rm-model-cell">
                <RoleModelSelect label="看画面" catalog={modelCatalog.data} slot={remakeSlot(state.models.visionModel,state.models.visionEffort)}
                  onChange={slot=>updateModels({visionModel:JSON.stringify([slot.provider,slot.model]),visionEffort:slot.effort ?? ""})} />
              </div>
              <div className="rm-model-cell">
                <RoleModelSelect label="写文字" catalog={writingCatalog.data} slot={remakeSlot(state.models.promptModel,state.models.writingEffort)}
                  onChange={slot=>updateModels({promptModel:JSON.stringify([slot.provider,slot.model]),writingEffort:slot.effort ?? ""})} />
              </div>
              <label className="set-field">
                <span className="rh-label">生图通道</span>
                <select
                  value={state.models.imageProvider}
                  onChange={e => updateModels({ imageProvider: e.target.value, imageModel: imageProviders.data?.[e.target.value]?.capabilities?.defaultModel ?? "" })}
                >
                  {Object.entries(imageProviders.data ?? {}).map(([key, item]: any) => (
                    <option key={key} value={key}>{item?.capabilities?.label || key}</option>
                  ))}
                  {!Object.keys(imageProviders.data ?? {}).length && <option value={state.models.imageProvider}>读取中…</option>}
                </select>
              </label>
              {Boolean(imageProviders.data?.[state.models.imageProvider]?.capabilities?.models?.length) && (
                <label className="set-field">
                  <span className="rh-label">生图型号</span>
                  <select value={state.models.imageModel??""} onChange={e=>updateModels({imageModel:e.target.value})}>
                    <option value="" disabled>选择生图型号</option>
                    {imageProviders.data[state.models.imageProvider].capabilities.models.map((m:string)=><option key={m}>{m}</option>)}
                  </select>
                </label>
              )}
              <label className="set-field">
                <span className="rh-label">目标成片画幅（可跨比例改拍）</span>
                <select
                  value={state.models.targetAspect || state.models.imageAspect || state.video.aspect || "9:16"}
                  onChange={e => updateModels({ targetAspect: e.target.value, imageAspect: e.target.value })}
                >
                  <option value="9:16">9:16（竖屏）{state.video.aspect === "9:16" ? " · 同原片" : ""}</option>
                  <option value="16:9">16:9（横屏）{state.video.aspect === "16:9" ? " · 同原片" : ""}</option>
                  <option value="3:4">3:4（竖版）{state.video.aspect === "3:4" ? " · 同原片" : ""}</option>
                  <option value="4:3">4:3（横版）{state.video.aspect === "4:3" ? " · 同原片" : ""}</option>
                  <option value="1:1">1:1（方形）{state.video.aspect === "1:1" ? " · 同原片" : ""}</option>
                  <option value="2:3">2:3（竖版照片）</option>
                  <option value="3:2">3:2（横版照片）</option>
                  <option value="21:9">21:9（超宽银幕）</option>
                </select>
              </label>
              <label className="set-field">
                <span className="rh-label">H3 视频 Key</span>
                <select
                  value={state.models.videoChannel}
                  onChange={e => updateModels({ videoChannel: e.target.value })}
                >
                  {rhAccounts.map(acc => (
                    <option key={acc.name} value={acc.name}>
                      {acc.name}{acc.isDefault ? "（默认）" : ""}
                    </option>
                  ))}
                  {!rhAccounts.length && <option value="h3-ref2va">H3 默认账户</option>}
                </select>
              </label>
            </div>
            <div className="rm-models-receipts">
              <ModelReceipts id={id} />
            </div>
          </div>
        )}
      </header>

      <div className="rm-body">
      {/* Main Content Area */}
      <main className="rm-main" style={{ overflow: activeStep === 1 ? "hidden" : "auto" }}>

        {analysisProgress && (activeStep <= 2 || analysisRunning) && <RemakeAnalysisProgress progress={analysisProgress} />}
        {error && error !== analysisProgress?.error && <div style={{ padding: "8px 12px", borderRadius: 8, background: "#321619", border: "1px solid #ef4444", color: "#fca5a5" }}>{error}</div>}
        {/服务端处理中/.test(error || analysisProgress?.error || "") && !cutsLocked && <button className="btn" onClick={() => confirmSegments(true)}>停止原分析并重试</button>}

        {/* ================= STEP 1: NLE Video Cutter (Fixed Single-Screen Viewport!) ================= */}
        {activeStep === 1 && (
          <div style={{ flex: 1, minHeight: 0, display: "flex", flexDirection: "column", gap: 12, overflow: "hidden" }}>
            <div style={{ flex: 1, minHeight: 0, display: "grid", gridTemplateColumns: "230px 1fr 300px", gap: 12, overflow: "hidden" }}>
              {/* Segment List (independently scrollable!) */}
              <div style={{ minHeight: 0, height: "100%", background: "#15171c", border: "1px solid #252830", borderRadius: 10, padding: 12, display: "flex", flexDirection: "column", gap: 6, overflow: "hidden" }}>
                <div style={{ fontWeight: 700, flexShrink: 0, display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                  <span>已切分段（{state.segments.length} 段）</span>
                  <span style={{ fontSize: 11, color: "#2ec785" }}>可滚动</span>
                </div>
                <div style={{ flex: 1, minHeight: 0, overflowY: "auto", display: "flex", flexDirection: "column", gap: 6, paddingRight: 4 }}>
                  {state.segments.map((seg, idx) => {
                    const checked = selectedIndices.includes(idx);
                    return (
                      <div
                        key={seg.id}
                        onClick={e => toggleSelectSegment(idx, e.metaKey || e.ctrlKey || e.shiftKey)}
                        style={{
                          flexShrink: 0, textAlign: "left", padding: "8px 10px", borderRadius: 8, cursor: "pointer",
                          background: checked ? "#19253f" : "#1c1f26",
                          border: checked ? "1px solid #4c7dfc" : "1px solid #252830",
                          color: "#eef0f4",
                        }}
                      >
                        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                          <label style={{ display: "flex", alignItems: "center", gap: 6, cursor: "pointer" }} onClick={e => e.stopPropagation()}>
                            <input type="checkbox" checked={checked} onChange={() => toggleSelectSegment(idx, true)} />
                            <strong>{seg.label}</strong>
                          </label>
                          <span style={{ fontSize: 11, color: seg.duration >= 4 && seg.duration <= 15 ? "#2ec785" : "#f59e0b" }}>{seg.duration.toFixed(1)}s</span>
                        </div>
                        <div style={{ fontSize: 11, color: "#9ea4b2", marginTop: 2 }}>{fmtTime(seg.start)} – {fmtTime(seg.end)}</div>
                        {analysisProgress?.segments[idx]?.id === seg.id && <ObservationState item={analysisProgress.segments[idx]} />}
                      </div>
                    );
                  })}
                </div>
              </div>

              {/* Live Video Monitor */}
              <div style={{ minHeight: 0, height: "100%", background: "#15171c", border: "1px solid #252830", borderRadius: 10, padding: 12, display: "flex", flexDirection: "column", alignItems: "center", gap: 8, overflow: "hidden" }}>
                <div style={{ width: "100%", flexShrink: 0, display: "flex", justifyContent: "space-between", fontSize: 12 }}>
                  <strong>原片监视器</strong>
                  <span style={{ color: "#93c5fd" }}>{fmtTime(playTime)} / {fmtTime(totalDur)} · {state.video.fps}fps</span>
                </div>
                <div style={{ flex: 1, minHeight: 0, width: "100%", display: "flex", alignItems: "center", justifyContent: "center", overflow: "hidden" }}>
                  <video
                    ref={videoRef}
                    src={`/api/remake/sessions/${state.id}/media/source`}
                    controls
                    onTimeUpdate={e => setPlayTime(e.currentTarget.currentTime)}
                    style={{ maxHeight: "100%", maxWidth: "100%", borderRadius: 8, background: "#000" }}
                  />
                </div>
                <div style={{ display: "flex", gap: 8, flexShrink: 0 }}>
                  <button className="btn" onClick={() => { if (videoRef.current) videoRef.current.currentTime = Math.max(0, videoRef.current.currentTime - 1 / state.video.fps); }}>◀ -1帧</button>
                  <button className="btn primary" disabled={cutsLocked} onClick={splitAtPlayhead}>✂ 在播放头切开</button>
                  <button className="btn" onClick={() => { if (videoRef.current) videoRef.current.currentTime = Math.min(totalDur, videoRef.current.currentTime + 1 / state.video.fps); }}>+1帧 ▶</button>
                </div>
              </div>

              {/* Algorithm & Cut Point Inspector (independently scrollable!) */}
              <div style={{ minHeight: 0, height: "100%", overflowY: "auto", background: "#15171c", border: "1px solid #252830", borderRadius: 10, padding: 12, display: "flex", flexDirection: "column", gap: 10 }}>
                <div style={{ fontWeight: 700 }}>切点精调与本机算法参数</div>
                {curSeg && (
                  <div style={{ padding: 10, borderRadius: 8, background: "#1c1f26", border: "1px solid #2e4b7c", display: "flex", flexDirection: "column", gap: 6 }}>
                    <div style={{ fontWeight: 600 }}>当前：{curSeg.label}（{curSeg.duration.toFixed(2)}s）</div>
                    <div style={{ fontSize: 11, color: "#9ea4b2" }}>区间：{fmtTime(curSeg.start)} – {fmtTime(curSeg.end)}</div>
                    <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                      <button className="btn" disabled={cutsLocked || selectedSegIdx >= state.segments.length - 1} onClick={() => nudgeCut(selectedSegIdx, -0.5)}>右切点 -0.5s</button>
                      <button className="btn" disabled={cutsLocked || selectedSegIdx >= state.segments.length - 1} onClick={() => nudgeCut(selectedSegIdx, 0.5)}>右切点 +0.5s</button>
                      <button className={canMergeSelected ? "btn primary" : "btn"} disabled={cutsLocked || !canMergeSelected} onClick={mergeSelected}>
                        🔗 合并选中段 ({selectedIndices.length})
                      </button>
                    </div>
                  </div>
                )}
                <div style={{ padding: 10, borderRadius: 8, background: "#1c1f26", border: "1px solid #252830", display: "flex", flexDirection: "column", gap: 8 }}>
                  <div style={{ fontWeight: 600, fontSize: 12 }}>本机画面硬切算法（非纯大模型）</div>
                  <label style={{ fontSize: 12, color: "#9ea4b2" }}>
                    切点检测灵敏度：{threshold.toFixed(2)}
                    <input type="range" min={0.05} max={0.45} step={0.01} value={threshold} onChange={e => setThreshold(Number(e.target.value))} style={{ width: "100%" }} />
                  </label>
                  <button className="btn" disabled={cutsLocked} onClick={() => runAction("按新灵敏度重算初分切点", () => apiJson(`/api/remake/sessions/${state.id}/segments/redetect`, { method: "POST", body: JSON.stringify({ threshold }) }))}>
                    按新灵敏度重算切点
                  </button>
                </div>
              </div>
            </div>

            {/* NLE Multi-Track Timeline (ALWAYS PINNED AT BOTTOM OF VIEWPORT, REAL DRAGGABLE CUT HANDLES!) */}
            <div style={{ flexShrink: 0, height: 212, background: "#15171c", border: "1px solid #252830", borderRadius: 10, padding: "10px 14px", display: "flex", flexDirection: "column", gap: 8 }}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexShrink: 0, gap: 8 }}>
                <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                  <strong>仿剪映多轨时间轴</strong>
                  <button className="btn primary" style={{ padding: "3px 10px", fontSize: 12 }} onClick={splitAtPlayhead}>✂ 在播放头剪开</button>
                  <button className={canMergeSelected ? "btn primary" : "btn"} style={{ padding: "3px 10px", fontSize: 12 }} disabled={!canMergeSelected} onClick={mergeSelected}>
                    🔗 合并选中段 ({selectedIndices.length})
                  </button>
                  <span style={{ fontSize: 11, color: "#9ea4b2" }}>勾选 2 段合并 · 按住蓝条左右拖动调切点 · 点击标尺移动播放头</span>
                </div>
                <div style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 11 }}>
                  <span style={{ color: "#9ea4b2" }}>缩放</span>
                  <button className="btn" style={{ padding: "2px 8px" }} onClick={() => setTimelineZoom(z => Math.max(1, Number((z - 0.5).toFixed(1))))}>−</button>
                  <span>{Math.round(timelineZoom * 100)}%</span>
                  <button className="btn" style={{ padding: "2px 8px" }} onClick={() => setTimelineZoom(z => Math.min(5, Number((z + 0.5).toFixed(1))))}>+</button>
                </div>
              </div>

              <div style={{ flex: 1, minHeight: 0, overflowX: "auto", overflowY: "hidden", display: "flex", flexDirection: "column" }}>
                <div ref={trackRef} style={{ position: "relative", minWidth: `${Math.max(100, state.segments.length * 10 * timelineZoom)}%`, display: "flex", flexDirection: "column", gap: 6 }}>
                  {/* Clickable Time Ruler */}
                  <div
                    onClick={seekOnTrack}
                    title="点击任意位置移动播放头"
                    style={{ height: 22, borderRadius: 5, background: "#1c1f26", border: "1px solid #252830", display: "flex", justifyContent: "space-between", alignItems: "center", padding: "0 8px", fontSize: 10, color: "#9ea4b2", cursor: "pointer", userSelect: "none" }}
                  >
                    {[0, 0.25, 0.5, 0.75, 1].map(r => <span key={r}>{fmtTime(totalDur * r)}</span>)}
                  </div>

                  {/* Playhead Red Vertical Line */}
                  <div style={{ position: "absolute", top: 0, bottom: 0, left: `${Math.min(100, Math.max(0, (playTime / totalDur) * 100))}%`, width: 2, background: "#ef4444", pointerEvents: "none", zIndex: 10 }} />

                  {/* Filmstrip Segment Track */}
                  <div style={{ display: "flex", alignItems: "stretch", height: 66 }}>
                    {state.segments.map((seg, idx) => {
                      const checked = selectedIndices.includes(idx);
                      return (
                        <div key={seg.id} style={{ display: "flex", flex: Math.max(seg.duration, 0.6), minWidth: Math.round(78 * timelineZoom), alignItems: "stretch" }}>
                          <div
                            onClick={e => toggleSelectSegment(idx, e.metaKey || e.ctrlKey || e.shiftKey)}
                            style={{
                              flex: 1, padding: "5px 7px", borderRadius: 6, cursor: "pointer", overflow: "hidden", userSelect: "none",
                              background: checked ? "#19253f" : "#1d2027",
                              border: checked ? "2px solid #4c7dfc" : "1px solid #2f333d",
                              display: "flex", flexDirection: "column", justifyContent: "space-between",
                            }}
                          >
                            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", fontSize: 11 }}>
                              <label style={{ display: "flex", alignItems: "center", gap: 4, cursor: "pointer" }} onClick={e => e.stopPropagation()}>
                                <input type="checkbox" checked={checked} onChange={() => toggleSelectSegment(idx, true)} />
                                <strong>{seg.label}</strong>
                              </label>
                              <span style={{ color: seg.duration >= 4 && seg.duration <= 15 ? "#2ec785" : "#f59e0b" }}>{seg.duration.toFixed(1)}s</span>
                            </div>
                            <div style={{ fontSize: 10, color: "#9ea4b2", whiteSpace: "nowrap" }}>{fmtTime(seg.start)}–{fmtTime(seg.end)}</div>
                          </div>
                          {idx < state.segments.length - 1 && (
                            <div
                              title="按住鼠标左右拖动调整切点位置"
                              onMouseDown={e => startDragCut(idx, e)}
                              style={{ width: 10, margin: "0 1px", borderRadius: 3, background: "#4c7dfc", cursor: "ew-resize", display: "flex", alignItems: "center", justifyContent: "center", fontSize: 11, color: "#fff", flexShrink: 0, userSelect: "none" }}
                            >⋮</div>
                          )}
                        </div>
                      );
                    })}
                  </div>

                  {/* Clickable Audio Waveform Track */}
                  <div
                    onClick={seekOnTrack}
                    title="点击音频波形定位播放头"
                    style={{ display: "flex", alignItems: "center", gap: 2, height: 40, padding: "4px 6px", borderRadius: 6, background: "rgba(19,48,35,0.45)", border: "1px solid rgba(46,199,133,0.3)", cursor: "pointer" }}
                  >
                    {state.cutAnalysis.waveform.map((v, i) => (
                      <div key={i} style={{ flex: 1, height: `${Math.max(12, v)}%`, borderRadius: 2, background: v < 18 ? "#6e7483" : "#2ec785" }} />
                    ))}
                  </div>
                </div>
              </div>
            </div>
          </div>
        )}

        {/* ================= STEP 2: 4x2 Visual Asset & Character Card Wall (REAL IMAGES!) ================= */}
        {activeStep === 2 && (
          <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: 8 }}>
              <div style={{ display: "flex", gap: 6 }}>
                {[
                  ["all", `全部素材 (${state.assets.length})`],
                  ["character", "角色"],
                  ["scene", "场景"],
                  ["prop", "道具"],
                  ["added_role", "补入角色"],
                ].map(([k, lbl]) => (
                  <button key={k} className={assetFilter === k ? "btn primary" : "btn"} onClick={() => setAssetFilter(k)}>{lbl}</button>
                ))}
              </div>
              <div style={{ display: "flex", gap: 8 }}>
                {state.assets.filter(a => a.actionMode === "generate" && !a.boundImageUrl).length > 0 && (
                  <button
                    className="btn primary"
                    disabled={!!busy}
                    onClick={() => runAction(
                      `并发生成全部 ${state.assets.filter(a => a.actionMode === "generate" && !a.boundImageUrl).length} 张缺图`,
                      () => apiJson(`/api/remake/sessions/${state.id}/assets/generate-batch`, { method: "POST", body: JSON.stringify({}) })
                    )}
                  >
                    ⚡ 一键并发生成全部缺图 ({state.assets.filter(a => a.actionMode === "generate" && !a.boundImageUrl).length})
                  </button>
                )}
                <button
                  className="btn"
                  disabled={!!busy}
                  onClick={async () => {
                    setBusy("正在生成全片统一改编对照");
                    setError("");
                    try {
                      const report: any = await apiJson(`/api/remake/sessions/${state.id}/adaptation/reconcile`, {
                        method: "POST",
                        body: JSON.stringify({ apply: false }),
                      });
                      setReconcileReport(report);
                    } catch (e: any) {
                      setError(e.message || "生成统一改编对照失败");
                    } finally {
                      setBusy("");
                    }
                  }}
                >
                  统一改编对照
                </button>
                <button className="btn" disabled={!!busy} onClick={() => runAction("补齐缺少的分段分析", () => apiJson(`/api/remake/sessions/${state.id}/segments/confirm`, { method: "POST" }))}>
                  补齐分段分析
                </button>
                <button className="btn" onClick={() => { setNewRoleSegs(state.segments.slice(0, 1).map(s => s.id)); setShowAddRole(true); }}>
                  + 补角色（从项目资产库 / 新建）
                </button>
              </div>
            </div>

            {reconcileReport && (
              <div style={{ padding: 14, borderRadius: 10, background: "#162033", border: "1px solid #4c7dfc", display: "flex", flexDirection: "column", gap: 10 }}>
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
                  <div>
                    <strong>全片统一改编对照（只读预览，尚未改动卡片）</strong>
                    <div style={{ fontSize: 12, color: "#9eb3d6", marginTop: 4 }}>
                      可沿用 {reconcileReport.summary.reuse} · 需换图 {reconcileReport.summary.replaceImage} · 需补状态卡 {reconcileReport.summary.addState}
                    </div>
                  </div>
                  <div style={{ display: "flex", gap: 8 }}>
                    <button
                      className="btn primary"
                      disabled={!!busy}
                      onClick={async () => {
                        const updated = await runAction("应用全片统一改编方案", async () => {
                          const res: any = await apiJson(`/api/remake/sessions/${state.id}/adaptation/reconcile`, {
                            method: "POST",
                            body: JSON.stringify({ apply: true }),
                          });
                          return res.state as RemakeState;
                        });
                        if (updated) setReconcileReport(null);
                      }}
                    >
                      应用到卡片墙（保留可沿用成图）
                    </button>
                    <button className="btn" onClick={() => setReconcileReport(null)}>关闭</button>
                  </div>
                </div>
                {reconcileReport.overallConcept && (
                  <div style={{ fontSize: 13, lineHeight: 1.5, padding: "8px 10px", borderRadius: 8, background: "#101725", border: "1px solid #263451" }}>
                    <strong>统一方案：</strong>{reconcileReport.overallConcept}
                  </div>
                )}
                <div style={{ maxHeight: 320, overflowY: "auto", display: "flex", flexDirection: "column", gap: 6 }}>
                  {[...reconcileReport.items]
                    .sort((a, b) => {
                      const rank = (act: string) => act === "replace_image" ? 0 : act === "add_state" ? 1 : 2;
                      return rank(a.action) - rank(b.action);
                    })
                    .map((it, idx) => {
                      const badge = it.action === "replace_image"
                        ? { text: "需换图", bg: "#5a2b2b", color: "#ffb4b4" }
                        : it.action === "add_state"
                          ? { text: "需补状态卡", bg: "#294263", color: "#9fd0ff" }
                          : { text: "可沿用", bg: "#1f3d2c", color: "#93e5b4" };
                      return (
                        <div key={`${it.assetId}-${idx}`} style={{ display: "flex", alignItems: "center", gap: 10, padding: "6px 10px", borderRadius: 6, background: "#10141d", fontSize: 12, flexWrap: "wrap" }}>
                          <span style={{ padding: "2px 6px", borderRadius: 4, background: badge.bg, color: badge.color, fontWeight: 600 }}>{badge.text}</span>
                          <strong>{it.origName}{it.stateLabel ? `（${it.stateLabel}）` : ""}</strong>
                          <span style={{ color: "#9eb3d6" }}>
                            {it.previousTarget && it.previousTarget !== it.plannedTarget
                              ? `${it.previousTarget} → ${it.plannedTarget || "保持原样"}`
                              : `→ ${it.plannedTarget || it.previousTarget || "保持原样"}`}
                          </span>
                          <span style={{ color: "#7f8ba3" }}>分段：{it.segments.join("、")}</span>
                          {it.reason && <span style={{ color: "#7f8ba3", marginLeft: "auto" }}>{it.reason}</span>}
                        </div>
                      );
                    })}
                </div>
              </div>
            )}

            {showAddRole && (
              <div style={{ padding: 14, borderRadius: 10, background: "#19253f", border: "1px solid #4c7dfc", display: "flex", flexDirection: "column", gap: 10 }}>
                <div style={{ fontWeight: 700 }}>新增补入角色（原片没有，指定加入场次与戏份）</div>
                {projectLibrary.filter(it => it.category === "character").length > 0 && (
                  <div style={{ display: "flex", gap: 8, overflowX: "auto", paddingBottom: 4 }}>
                    {projectLibrary.filter(it => it.category === "character").map(it => (
                      <button
                        key={it.id}
                        onClick={() => { setNewRoleName(it.name); setNewRoleImageUrl(it.imageUrl); }}
                        style={{
                          flexShrink: 0, width: 88, padding: 4, borderRadius: 8, cursor: "pointer",
                          background: newRoleImageUrl === it.imageUrl ? "#253b6e" : "#15171c",
                          border: newRoleImageUrl === it.imageUrl ? "2px solid #4c7dfc" : "1px solid #2f333d",
                          color: "#eef0f4", display: "flex", flexDirection: "column", alignItems: "center", gap: 4,
                        }}
                      >
                        <img src={it.imageUrl} alt={it.name} style={{ width: 76, height: 76, objectFit: "cover", borderRadius: 6 }} />
                        <span style={{ fontSize: 11, maxWidth: 76, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{it.name}</span>
                      </button>
                    ))}
                  </div>
                )}
                <div style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "center" }}>
                  <input value={newRoleName} onChange={e => setNewRoleName(e.target.value)} placeholder="角色名（如 女主人）" style={{ background: "#15171c", color: "#fff", border: "1px solid #2f333d", borderRadius: 6, padding: "6px 10px" }} />
                  <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                    {state.segments.map(seg => {
                      const on = newRoleSegs.includes(seg.id);
                      return (
                        <button key={seg.id} className={on ? "btn primary" : "btn"} onClick={() => setNewRoleSegs(prev => on ? prev.filter(x => x !== seg.id) : [...prev, seg.id])}>
                          {on ? "✓ " : ""}{seg.label}
                        </button>
                      );
                    })}
                  </div>
                </div>
                <input value={newRoleAction} onChange={e => setNewRoleAction(e.target.value)} placeholder="用大白话写清该角色在这些片段里做什么（如：坐在沙发上笑着看两只猫）" style={{ background: "#15171c", color: "#fff", border: "1px solid #2f333d", borderRadius: 6, padding: "8px 10px", width: "100%" }} />
                <div style={{ display: "flex", gap: 8 }}>
                  <button className="btn primary" onClick={async () => {
                    const u = await runAction("添加补入角色", () => apiJson(`/api/remake/sessions/${state.id}/assets/add-role`, {
                      method: "POST",
                      body: JSON.stringify({ name: newRoleName, segments: newRoleSegs, actionNote: newRoleAction, imagePath: newRoleImageUrl }),
                    }));
                    if (u) { setShowAddRole(false); setNewRoleAction(""); setNewRoleImageUrl(""); }
                  }}>确认补入</button>
                  <button className="btn" onClick={() => setShowAddRole(false)}>取消</button>
                </div>
              </div>
            )}

            {/* Project Library Visual Picker Modal */}
            {pickerAssetId && (
              <div style={{ padding: 14, borderRadius: 10, background: "#15171c", border: "1px solid #4c7dfc", display: "flex", flexDirection: "column", gap: 10 }}>
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                  <strong>从 {state.projectName} 资产库选图（共 {projectLibrary.length} 张现成素材）</strong>
                  <div style={{ display: "flex", gap: 8 }}>
                    <input value={pickerSearch} onChange={e => setPickerSearch(e.target.value)} placeholder="搜索名称（如 MILO / LEO / 客厅）" style={{ background: "#0e1014", color: "#fff", border: "1px solid #2f333d", borderRadius: 6, padding: "4px 10px", fontSize: 12 }} />
                    <button className="btn" onClick={() => setPickerAssetId(null)}>关闭</button>
                  </div>
                </div>
                {projectLibrary.length === 0 ? (
                  <div style={{ color: "#9ea4b2", fontSize: 12 }}>当前项目资产库暂无已核准图片，可直接点击卡片上的「生成单图」。</div>
                ) : (
                  <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(120px, 1fr))", gap: 10, maxHeight: 300, overflowY: "auto" }}>
                    {projectLibrary
                      .filter(it => !pickerSearch.trim() || `${it.name} ${it.usage} ${it.category}`.toLowerCase().includes(pickerSearch.trim().toLowerCase()))
                      .map(it => (
                        <button
                          key={it.id}
                          onClick={async () => {
                            const target = state.assets.find(a => a.id === pickerAssetId);
                            await runAction(`绑定 ${it.name}`, () => apiJson(`/api/remake/sessions/${state.id}/assets/${pickerAssetId}`, {
                              method: "PATCH",
                              body: JSON.stringify({
                                patch: {
                                  actionMode: "replace",
                                  title: target ? `${target.origName} → ${it.name}` : it.name,
                                  boundAssetName: it.name,
                                  boundAssetNote: it.usage || "项目资产库绑定",
                                  boundImageUrl: it.imageUrl,
                                  boundLibraryId: it.id,
                                  promptDesc: it.usage ? `${it.name} — ${it.usage}` : it.name,
                                },
                              }),
                            }));
                            setPickerAssetId(null);
                          }}
                          style={{
                            padding: 6, borderRadius: 8, background: "#1d2027", border: "1px solid #2f333d",
                            color: "#eef0f4", cursor: "pointer", display: "flex", flexDirection: "column", gap: 4, textAlign: "left",
                          }}
                        >
                          <img src={it.imageUrl} alt={it.name} style={{ width: "100%", height: 110, objectFit: "cover", borderRadius: 6, background: "#000" }} />
                          <div style={{ fontSize: 11, fontWeight: 600, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{it.name}</div>
                          <div style={{ fontSize: 10, color: "#9ea4b2" }}>{it.category}</div>
                        </button>
                      ))}
                  </div>
                )}
              </div>
            )}

            {/* 4-Column Asset Card Grid */}
            <div style={{ display: "grid", gridTemplateColumns: "repeat(4, minmax(0, 1fr))", gap: 14 }}>
              {filteredAssets.map(asset => {
                const isEmpty = asset.actionMode === "keep" || asset.actionMode === "remove" || (!asset.boundAssetName && !asset.boundImageUrl);
                return (
                  <div key={asset.id} style={{
                    background: asset.isAddedRole ? "#162038" : "#15171c",
                    border: asset.isAddedRole ? "1px solid #4c7dfc" : "1px solid #252830",
                    borderRadius: 12, padding: 12, display: "flex", flexDirection: "column", gap: 10,
                  }}>
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", fontSize: 11 }}>
                      <span style={{ padding: "2px 6px", borderRadius: 5, background: "#222630", color: "#93c5fd" }}>
                        {asset.category === "character" ? "角色" : asset.category === "scene" ? "场景" : asset.category === "prop" ? "道具" : "补入角色"}
                      </span>
                      <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                        <span style={{ color: isEmpty ? "#9ea4b2" : "#2ec785" }}>
                          {asset.actionMode === "keep" ? "未绑定（不替换）" : asset.actionMode === "remove" ? "已移除" : asset.actionMode === "generate" ? "差异化单图" : "✓ 已绑定"}
                        </span>
                        <button
                          title="从本集移除此素材"
                          onClick={() => runAction(`移除「${asset.origName}」`, () => apiJson(`/api/remake/sessions/${state.id}/assets/${asset.id}`, { method: "PATCH", body: JSON.stringify({ patch: { actionMode: "remove" } }) }))}
                          style={{ background: "transparent", border: 0, color: "#9ea4b2", cursor: "pointer", padding: "0 4px", fontSize: 13 }}
                        >×</button>
                      </div>
                    </div>

                    {/* Dual Visual Comparison Slots: REAL Original Frame -> REAL Bound Image (or Empty Dashed) */}
                    <div style={{ display: "flex", alignItems: "center", gap: 6, height: 158 }}>
                      <div style={{ position: "relative", flex: 1, height: "100%", borderRadius: 8, overflow: "hidden", background: "#1d2027", border: "1px solid #2f333d", display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center" }}>
                        {(asset.origClipUrl || (!asset.isAddedRole && asset.segments.length > 0)) ? (
                          <>
                            <video controls preload="metadata" src={asset.origClipUrl || `/api/remake/sessions/${state.id}/media/source-clip?segmentId=${asset.segments[0]}`} aria-label={asset.origName} style={{ width: "100%", height: "100%", objectFit: "cover" }} />
                            <div style={{ position: "absolute", left: 0, right: 0, top: 0, pointerEvents:"none", padding: "4px 6px", fontSize: 11, color: "#fff" }}>
                              原片：{asset.origName}
                            </div>
                          </>
                        ) : (
                          <div style={{ textAlign: "center", padding: 6 }}>
                            <div style={{ fontSize: 10, color: "#6e7483" }}>原片素材</div>
                            <strong style={{ fontSize: 12 }}>{asset.origName}</strong>
                          </div>
                        )}
                      </div>
                      <span style={{ color: isEmpty ? "#6e7483" : "#4c7dfc", fontWeight: 700 }}>→</span>
                      <div
                        onClick={() => setPickerAssetId(asset.id)}
                        title="点击从项目资产库换图"
                        style={{
                          position: "relative", flex: 1, height: "100%", borderRadius: 8, overflow: "hidden", cursor: "pointer",
                          background: isEmpty ? "#0e1014" : "#133023",
                          border: isEmpty ? "1px dashed #3f4554" : "1px solid rgba(46,199,133,0.5)",
                          display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center",
                        }}
                      >
                        {!isEmpty && asset.boundImageUrl ? (
                          <>
                            <img src={asset.boundImageUrl} alt={asset.boundAssetName} style={{ width: "100%", height: "100%", objectFit: "cover" }} />
                            <div style={{ position: "absolute", left: 0, right: 0, bottom: 0, padding: "4px 6px", background: "linear-gradient(transparent, rgba(0,0,0,0.85))", fontSize: 11, color: "#fff" }}>
                              {asset.boundAssetName}
                            </div>
                          </>
                        ) : (
                          <div style={{ textAlign: "center", padding: 6 }}>
                            <div style={{ fontSize: 10, color: isEmpty ? "#6e7483" : "#f59e0b" }}>{isEmpty ? "默认留空" : "待出图/选图"}</div>
                            <strong style={{ fontSize: 12, marginTop: 4, display: "block" }}>{isEmpty ? "+ 点此选图" : asset.boundAssetName}</strong>
                          </div>
                        )}
                      </div>
                    </div>

                    <div style={{ fontWeight: 700, fontSize: 13 }}>{asset.title}</div>
                    {asset.boundImageUrl && <button className="btn" onClick={()=>{selectAssistantSegment(asset.segments.includes(selectedPromptSeg) ? selectedPromptSeg : asset.segments[0] || selectedPromptSeg,asset.id);setShowAssistant(true);}}>与原片对照</button>}
                    {asset.captionPending && asset.captionError && <small>{asset.captionError}</small>}
                    {asset.captionPending && <button onClick={()=>runAction("补图片描述",()=>apiJson(`/api/remake/sessions/${state.id}/assets/${asset.id}/caption`,{method:"POST"}))}>补图片描述</button>}
                    <div style={{ display: "flex", flexWrap: "wrap", gap: 4, fontSize: 10 }}>
                      <span style={{ color: "#6e7483" }}>分段（点切换原片）：</span>
                      {asset.segments.slice(0, 8).map(sid => (
                        <button
                          key={sid}
                          title={`切换左侧原片为 ${sid}`}
                          onClick={() => setState(prev => prev ? {
                            ...prev,
                            assets: prev.assets.map(a => a.id === asset.id ? { ...a, origClipUrl: `/api/remake/sessions/${state.id}/media/source-clip?segmentId=${sid}` } : a),
                          } : prev)}
                          style={{ padding: "1px 5px", borderRadius: 4, background: "#1d2027", border: "1px solid #2f333d", color: "#eef0f4", cursor: "pointer", fontSize: 10 }}
                        >{sid}</button>
                      ))}
                      {asset.segments.length > 8 && <span style={{ color: "#9ea4b2" }}>+{asset.segments.length - 8}段</span>}
                    </div>
                    <div style={{ fontSize: 11, color: "#9ea4b2" }}>{asset.boundAssetNote || "保留原样描述，不占单图名额"}</div>

                    <div style={{ display: "flex", gap: 6, marginTop: "auto" }}>
                      <button className="btn" style={{ flex: 1, fontSize: 11 }} onClick={() => setPickerAssetId(asset.id)}>从资产库选</button>
                      <button
                        className="btn"
                        style={{ flex: 1, fontSize: 11 }}
                        disabled={!!generatingAssets[asset.id]}
                        onClick={async () => {
                          setGeneratingAssets(prev => ({ ...prev, [asset.id]: true }));
                          setError("");
                          try {
                            const updated = await apiJson<RemakeState>(`/api/remake/sessions/${state.id}/assets/${asset.id}/generate`, { method: "POST", body: JSON.stringify({}) });
                            setState(updated);
                          } catch (e: any) {
                            setError(e.message || "生图失败");
                          } finally {
                            setGeneratingAssets(prev => ({ ...prev, [asset.id]: false }));
                          }
                        }}
                      >
                        {generatingAssets[asset.id] ? "⏳ 生成中…" : "生成单图"}
                      </button>
                      <button className="btn" style={{ fontSize: 11 }} onClick={() => runAction("切换不替换", () => apiJson(`/api/remake/sessions/${state.id}/assets/${asset.id}`, { method: "PATCH", body: JSON.stringify({ patch: { actionMode: "keep" } }) }))}>不替换</button>
                    </div>
                  </div>
                );
              })}

              {/* Dashed Add Card */}
              <button
                onClick={() => { setNewRoleSegs(state.segments.slice(0, 1).map(s => s.id)); setShowAddRole(true); }}
                style={{
                  borderRadius: 12, border: "1px dashed #4c7dfc", background: "rgba(25,37,63,0.3)",
                  color: "#eef0f4", padding: 20, cursor: "pointer", display: "flex", flexDirection: "column",
                  alignItems: "center", justifyContent: "center", gap: 8, minHeight: 280,
                }}
              >
                <span style={{ fontSize: 28, color: "#4c7dfc" }}>＋</span>
                <strong>补角色 / 从资产库加素材</strong>
                <span style={{ fontSize: 11, color: "#9ea4b2" }}>指定出场场次与加戏动作</span>
              </button>
            </div>
          </div>
        )}

        {/* ================= STEP 3: All-Image Ref2VA Prompts (<=9 single images, no 9-grid) ================= */}
        {activeStep === 3 && (
          <div className="rm-step3">
            <div className="rm-seg-toolbar">
              <div className="rm-seg-strip" role="tablist" aria-label="按段查看提示词">
                {state.segments.map(seg => {
                  const p = state.prompts[seg.id];
                  const cnt = p?.bindings.length ?? 0;
                  const ok = (p?.validation.ok ?? true) && cnt > 0;
                  const isSel = selectedPromptSeg === seg.id;
                  return (
                    <button
                      key={seg.id}
                      type="button"
                      role="tab"
                      aria-selected={isSel}
                      onClick={() => selectAssistantSegment(seg.id)}
                      className={`rm-seg-pill${isSel ? " active" : ""}`}
                    >
                      <span className="rm-seg-pill-title">{seg.label}</span>
                      <span className="rm-seg-pill-dur">{seg.duration.toFixed(1)}s</span>
                      <span className={`rm-seg-pill-status ${ok ? "ok" : "warn"}`}>
                        {cnt}/9 {ok ? "✓" : "⚠"}
                      </span>
                    </button>
                  );
                })}
              </div>
              <div className="rm-seg-actions">
                <button
                  type="button"
                  className="btn rm-icon-btn"
                  disabled={!!busy}
                  onClick={() => runAction("并发重写全部纯英文 H3 提示词（自动补齐漏绑段）", () => apiJson(`/api/remake/sessions/${state.id}/prompts/build`, { method: "POST" }))}
                >
                  <RefreshCw size={13} />
                  <span>重写全部提示词</span>
                </button>
                <button
                  type="button"
                  className="btn rm-icon-btn rm-export-btn"
                  disabled={!!busy}
                  onClick={handleExportH3Canvas}
                >
                  <Package size={13} />
                  <span>导出 H3 画布包</span>
                </button>
              </div>
            </div>

            {state.prompts[selectedPromptSeg] && (
              <div className="rm-step3-content">
                <div className="rm-card">
                  <div className="rm-card-head">
                    <div className="row">
                      <strong>{selectedPromptSeg} · 绑定单图对照表</strong>
                      <span className="muted small">全单图 Ref2VA · 无九宫格</span>
                    </div>
                    <div className="row">
                      <span className={`rm-pill ${state.prompts[selectedPromptSeg].validation.ok ? "green" : "amber"}`}>
                        {state.prompts[selectedPromptSeg].bindings.length} / 9 张单图 · {state.prompts[selectedPromptSeg].validation.ok ? "校验通过" : state.prompts[selectedPromptSeg].validation.errors.join("；")}
                      </span>
                      <button
                        type="button"
                        className="btn rm-icon-btn"
                        disabled={!!busy}
                        onClick={() => runAction(`看原片重写 ${selectedPromptSeg} 纯英文提示词`, () => apiJson(`/api/remake/sessions/${state.id}/prompts/${selectedPromptSeg}/regenerate`, { method: "POST" }))}
                      >
                        <RefreshCw size={13} />
                        <span>重写本段</span>
                      </button>
                    </div>
                  </div>
                  {state.prompts[selectedPromptSeg].bindings.length === 0 ? (
                    <div className="set-notice-warn">
                      本段目前未绑定任何参考单图。点击上方「重写全部提示词」或「重写本段」会自动补齐漏绑素材并重写纯英文提示词。
                    </div>
                  ) : (
                    <div className="rm-bind-grid">
                      {state.prompts[selectedPromptSeg].bindings.map(b => {
                        const imgUrl = b.imageUrl || state.assets.find(a => a.id === b.assetId)?.boundImageUrl || "";
                        return (
                          <div key={b.pictureLabel} className="rm-bind-card">
                            <div className="rm-bind-tag" title={`${b.pictureLabel} → ${b.subjectLabel}`}>{b.pictureLabel} → {b.subjectLabel}</div>
                            {imgUrl ? (
                              <img src={imgUrl} alt={b.name} className="rm-bind-img" />
                            ) : (
                              <div className="rm-bind-img rm-bind-empty">无缩略图</div>
                            )}
                            <div className="rm-bind-name" title={b.name}>{b.name}</div>
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>

                <div className="rm-card">
                  <div className="rm-card-head">
                    <strong>H3 全单图 6 段式纯英文提示词</strong>
                    <span className="muted small">可直接手改，失焦自动保存</span>
                  </div>
                  {state.prompts[selectedPromptSeg].lockedHeader && <details open><summary>固定角色与引用 · 只读</summary>
                    <pre style={{whiteSpace:"pre-wrap"}}>{state.prompts[selectedPromptSeg].lockedHeader}</pre>
                    <button onClick={()=>navigator.clipboard.writeText(state.prompts[selectedPromptSeg].promptText)}>复制完整稿</button></details>}
                  <textarea
                    value={state.prompts[selectedPromptSeg].promptText.slice(state.prompts[selectedPromptSeg].lockedHeader?.length??0)}
                    onChange={e => {
                      const val = (state.prompts[selectedPromptSeg].lockedHeader??"")+e.target.value;
                      setState(prev => prev ? { ...prev, prompts: { ...prev.prompts, [selectedPromptSeg]: { ...prev.prompts[selectedPromptSeg], promptText: val } } } : prev);
                    }}
                    onBlur={e => runAction("保存提示词", () => apiJson(`/api/remake/sessions/${state.id}/prompts/${selectedPromptSeg}`, { method: "PUT", body: JSON.stringify({ promptText: (state.prompts[selectedPromptSeg].lockedHeader??"")+e.target.value }) }))}
                    rows={18}
                    className="rm-prompt-editor"
                  />
                </div>
              </div>
            )}
          </div>
        )}

        {/* ================= STEP 4: Full-Width Video Grid (Real RunningHub H3 + H3 Canvas Project Package) ================= */}
        {activeStep === 4 && (
          <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
              <div>
                <strong>04 生成视频 · 全宽出片总览（默认使用 RunningHub H3 通道，支持逐段重生成）</strong>
                {state.h3Package && (
                  <div style={{ fontSize: 11, color: "#86efac", marginTop: 3 }}>
                    已就绪 H3 画布项目包：{state.h3Package.filename}（{state.h3Package.segmentCount} 段 · {state.h3Package.assetCount} 张参考图）
                  </div>
                )}
              </div>
              <div style={{ display: "flex", gap: 8 }}>
                <button
                  className="btn"
                  disabled={!!busy}
                  style={{ borderColor: "#2ec785", color: "#86efac" }}
                  onClick={handleExportH3Canvas}
                >
                  📦 导出 H3 画布项目包 (.h3project.zip)
                </button>
                <button
                  className="btn primary"
                  disabled={!!busy}
                  onClick={() => runAction("批量提交全部未完成分段至 RunningHub H3", () => apiJson(`/api/remake/sessions/${state.id}/videos/generate-all`, { method: "POST" }))}
                >
                  ▶ 全部提交 H3 生成 / 续跑未完成
                </button>
              </div>
            </div>

            <div className="rm-video-grid">
              {state.segments.map(seg => {
                const v = state.videos[seg.id];
                const isRunning = v && ["queued", "uploading", "submitting", "generating", "retrying"].includes(v.status);
                const isDone = v && v.status === "done";
                const isError = v && v.status === "error";
                const histVersions = v?.versions || [];
                const activeVer = v?.selectedVersion || (histVersions.length ? histVersions[histVersions.length - 1].version : v?.version);
                const activeVerObj = histVersions.find(h => h.version === activeVer);
                const comp = activeVerObj?.comparison;
                const liveElapsed = v
                  ? (isRunning && v.startedAt ? Math.max(0, nowSec - Math.floor(v.startedAt)) : (v.elapsedSec ?? 0))
                  : 0;
                const badgeColor = isDone ? "#2ec785" : v?.status === "retrying" ? "#f59e0b" : isRunning ? "#60a5fa" : isError ? "#ef4444" : "#9ea4b2";
                const genVerLabel = v?.versionLabel || (v?.version ? `R${String(v.version).padStart(2, "0")}` : "");
                const adoptedLabel = activeVerObj ? `R${String(activeVer).padStart(2, "0")}` : "";
                const badgeText = isDone
                  ? `✓ 采用 R${String(activeVer || v.version).padStart(2, "0")}${liveElapsed > 0 ? ` · ${fmtElapsed(liveElapsed)}` : ""}`
                  : isRunning
                    ? (adoptedLabel && genVerLabel && adoptedLabel !== genVerLabel
                        ? `采用 ${adoptedLabel} · 正在生成 ${genVerLabel} · ${fmtElapsed(liveElapsed)}`
                        : `正在生成 ${genVerLabel || ""} · ${fmtElapsed(liveElapsed)}`)
                    : isError
                      ? `✗ 失败${liveElapsed > 0 ? ` · ${fmtElapsed(liveElapsed)}` : ""}`
                      : "待生成";
                return (
                  <div key={seg.id} className={`rm-video-card${isRunning ? " is-running" : ""}`}>
                    <div className="rm-video-card-head">
                      <strong>{seg.label} · {seg.duration.toFixed(1)}s</strong>
                      <span style={{ fontSize: 11, color: badgeColor, textAlign: "right", fontVariantNumeric: "tabular-nums" }}>{badgeText}</span>
                    </div>
                    <div className="rm-video-versions">
                      {histVersions.length > 0 ? (
                        <>
                          <span style={{ fontSize: 11, color: "var(--muted)" }}>版本：</span>
                          {histVersions.map(hv => {
                            const isSel = activeVer === hv.version;
                            return (
                              <button
                                key={hv.version}
                                disabled={!!busy}
                                title={isSel ? `当前采用 ${hv.versionLabel} 进精剪` : `点击切换预览并采用 ${hv.versionLabel} 进精剪`}
                                onClick={() => runAction(`切换 ${seg.label} 采用 ${hv.versionLabel}`, () => apiJson(`/api/remake/sessions/${state.id}/videos/${seg.id}/select`, { method: "PUT", body: JSON.stringify({ version: hv.version }) }))}
                                className={`rm-ver-pill${isSel ? " active" : ""}`}
                              >
                                {isSel ? `✓ ${hv.versionLabel}` : hv.versionLabel}
                              </button>
                            );
                          })}
                        </>
                      ) : (
                        <span style={{ fontSize: 11, color: "var(--muted)" }}>尚未出片</span>
                      )}
                    </div>

                    {isDone ? (
                      <video key={`${seg.id}_v${activeVer}`} src={`/api/remake/sessions/${state.id}/media/segment?segmentId=${seg.id}&version=${activeVer}`} controls className="rm-video-player" />
                    ) : isRunning ? (
                      <div className="rm-video-placeholder is-running">
                        <div style={{ fontSize: 13, fontWeight: 600 }}>{v.statusText || "RunningHub H3 生成中…"}</div>
                        <div style={{ fontSize: 12, color: "#e2e8f0", fontVariantNumeric: "tabular-nums" }}>已耗时 {fmtElapsed(liveElapsed)}</div>
                        {v.account && <div style={{ fontSize: 11, color: "#9ea4b2" }}>通道：{v.account}{(v.retryCount ?? 0) > 0 ? ` · 已重试 ${v.retryCount} 次` : ""}</div>}
                        {v.taskId && <div style={{ fontSize: 10, color: "#6e7483" }}>任务号：{v.taskId}</div>}
                      </div>
                    ) : isError ? (
                      <div className="rm-video-placeholder is-error">
                        <strong>生成失败{(v.retryCount ?? 0) > 0 ? `（已重试 ${v.retryCount} 次）` : ""}</strong>
                        <div style={{ wordBreak: "break-word" }}>{v.error || "请检查 RunningHub Key 与余额后重试"}</div>
                        {v.taskId && <div style={{ fontSize: 10, color: "#9ea4b2" }}>原任务号：{v.taskId}{v.canResubmitVideo?"（已失败或取消，重新生成将提交新任务）":"（点恢复不会重复提交）"}</div>}
                      </div>
                    ) : (
                      <div className="rm-video-placeholder">点击下方提交 H3 生成</div>
                    )}

                    {isDone && activeVerObj && <VersionPrompt key={activeVer} session={id} segment={seg.id} version={activeVerObj.version} />}

                    {comp && activeVerObj && (
                      <div className={`rm-comp-bar${comparisonActive(comp) ? " is-comparing" : ""}`}>
                        <div className="rm-comp-status"><span className="muted small">原片对比</span>
                          <ComparisonStatus comparison={comp} now={nowSec}/>
                        </div>
                        {comp.status === "idle" ?
                          <button type="button" className="btn primary rm-comp-btn" disabled={!!busy}
                            onClick={() => runAction("启动本段对比", () => remakeApi("POST", `sessions/${id}/videos/${seg.id}/comparison`, {action:"start",version:activeVerObj.version}))}>开始对比</button>
                          : <button type="button" className="btn ghost rm-comp-btn" onClick={() => setCompareModalSeg(seg.id)}>
                            {comp.status === "error" ? "查看 / 重试 ›" : comp.suggestion ? "查看建议 ›" : "查看详情 ›"}
                          </button>}
                      </div>
                    )}

                    <div className="rm-video-card-actions">
                      {isError ? (
                        <button
                          className="btn primary"
                          style={{ flex: 1 }}
                          disabled={!!busy}
                          onClick={() => runAction(`恢复/重试 ${seg.label}`, () => apiJson(`/api/remake/sessions/${state.id}/videos/${seg.id}/retry${v.retryToken ? "?expected=" + encodeURIComponent(v.retryToken) : ""}`, { method: "POST" }))}
                        >
                          {v?.canResubmitVideo ? "↻ 重新生成本段" : v?.taskId ? "↻ 恢复取片（不重提）" : "↻ 原版重试"}
                        </button>
                      ) : isRunning ? (
                        <button
                          className="btn"
                          style={{ flex: 1 }}
                          disabled={!!busy}
                          title="若服务重启导致进度停滞，可点此恢复查询原任务（不会重复提交）"
                          onClick={() => runAction(`恢复查询 ${seg.label}`, () => apiJson(`/api/remake/sessions/${state.id}/videos/${seg.id}/retry?expected=running`, { method: "POST" }))}
                        >
                          ⏳ 生成中 · 点此续查
                        </button>
                      ) : (
                        <button
                          className="btn primary"
                          style={{ flex: 1 }}
                          disabled={!!busy}
                          onClick={() => runAction(`提交 ${seg.label} 至 RunningHub H3`, () => apiJson(`/api/remake/sessions/${state.id}/videos/${seg.id}/generate`, { method: "POST" }))}
                        >
                          {isDone ? "↻ 重新生成本段" : "▶ 生成本段"}
                        </button>
                      )}
                      <button className="btn" onClick={() => { selectAssistantSegment(seg.id); setActiveStep(3); }}>改词</button>
                    </div>
                  </div>
                );
              })}
            </div>

            {/* Optional Standalone BGM Panel (Director Decides — NEVER auto-generated) */}
            {(() => {
              const bgm = state.bgm;
              const bgmRunning = !!(bgm && ["queued", "submitting", "generating", "retrying"].includes(bgm.status));
              const bgmDone = !!(bgm && bgm.status === "done" && bgm.audioPath);
              const bgmError = !!(bgm && bgm.status === "error");
              const bgmElapsed = bgm
                ? (bgmRunning && bgm.startedAt ? Math.max(0, nowSec - Math.floor(bgm.startedAt)) : (bgm.elapsedSec ?? 0))
                : 0;
              return (
                <div style={{ background: "#15171c", border: "1px solid #252830", borderRadius: 12, padding: 14, display: "flex", flexDirection: "column", gap: 10 }}>
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
                    <div>
                      <strong>🎵 独立 BGM 生成（可选 · 所有分段视频统一无 BGM，是否单独出配乐完全由您决定）</strong>
                      <div style={{ fontSize: 11, color: "#9ea4b2", marginTop: 2 }}>
                        默认不自动生成、不自动混入。{bgm?.channel && `本次配乐来自 ${bgm.channel==="sound"?"Codex · GPT Sound":"RunningHub · Suno"}。`}
                      </div>
                    </div>
                    <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                      {bgmRunning && <span style={{ fontSize: 12, color: "#60a5fa", fontVariantNumeric: "tabular-nums" }}>⏱ {fmtElapsed(bgmElapsed)} · {bgm?.statusText}</span>}
                      {bgmDone && <span style={{ fontSize: 12, color: "#2ec785" }}>✓ 已生成（耗时 {fmtElapsed(bgmElapsed)}）</span>}
                      {bgmError && <span style={{ fontSize: 12, color: "#ef4444" }}>✗ {bgm?.error || "生成失败"}</span>}
                    </div>
                  </div>
                  <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                    <select className="btn" aria-label="拉片独立配乐通道" disabled={bgmRunning||bgmError}
                      value={(bgmRunning||bgmError)?bgm?.channel||"suno":bgmChannel} onChange={e=>setBgmChannel(e.target.value)}>
                      <option value="default">随默认{musicDefault?(musicDefault==="sound"?"（GPT Sound）":"（Suno）"):""}</option>
                      <option value="suno">RunningHub · Suno</option>
                      <option value="sound">Codex · GPT Sound</option>
                    </select>
                    <input
                      disabled={bgmRunning||bgmError}
                      value={bgmPromptDraft}
                      onChange={e => setBgmPromptDraft(e.target.value)}
                      placeholder="选填英文 BGM 风格描述（留空则用轻快搞笑宠物纯音乐默认风格）"
                      style={{ flex: 1, minWidth: 260, background: "#0e1014", color: "#eef0f4", border: "1px solid #2f333d", borderRadius: 8, padding: "8px 10px", fontSize: 12 }}
                    />
                    {bgmError && bgm?.terminal ? null : bgmError ? (
                      <button
                        className="btn primary"
                        disabled={!!busy}
                        onClick={() => runAction("恢复/重试独立 BGM", () => apiJson(`/api/remake/sessions/${state.id}/bgm/generate`, { method: "POST", body: JSON.stringify({ prompt: bgmPromptDraft, resume: true }) }))}
                      >
                        {bgm?.taskId || bgm?.canRecover ? "↻ 恢复取回 BGM（不重提）" : "↻ 重试生成 BGM"}
                      </button>
                    ) : (
                      <button
                        className="btn primary"
                        disabled={!!busy || bgmRunning}
                        onClick={() => runAction("提交独立 BGM 生成", () => apiJson(`/api/remake/sessions/${state.id}/bgm/generate`, { method: "POST", body: JSON.stringify({ prompt: bgmPromptDraft, channel:bgmChannel, resume: false }) }))}
                      >
                        {bgmRunning ? "⏳ 生成中…" : bgmDone ? "↻ 重新生成独立 BGM" : "🎵 生成独立 BGM（可选）"}
                      </button>
                    )}
                  </div>
                  {bgmDone && (
                    <div style={{ display: "flex", alignItems: "center", gap: 14, flexWrap: "wrap", paddingTop: 4 }}>
                      <audio key={String(bgm?.finishedAt || "")} src={`/api/remake/sessions/${state.id}/media/bgm?t=${bgm?.finishedAt || 1}`} controls style={{ height: 34 }} />
                      <label style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 12, cursor: "pointer", color: bgm?.useInFinecut ? "#86efac" : "#cbd5e1" }}>
                        <input
                          type="checkbox"
                          checked={!!bgm?.useInFinecut}
                          onChange={e => runAction("切换精剪混入 BGM", () => apiJson(`/api/remake/sessions/${state.id}/bgm`, { method: "PATCH", body: JSON.stringify({ patch: { useInFinecut: e.target.checked } }) }))}
                        />
                        精剪成片时混入此独立 BGM（当前：{bgm?.useInFinecut ? "已开启混入" : "关闭 · 保持无 BGM 纯现场声"}）
                      </label>
                    </div>
                  )}
                </div>
              );
            })()}
          </div>
        )}

        {/* ================= STEP 5: Fine Cut + Brand Large-Font Captions + Unified 4-Platform Publishing Copy ================= */}
        {activeStep === 5 && (
          <div style={{ display: "grid", gridTemplateColumns: "340px minmax(0, 1fr)", gap: 18, alignItems: "start" }}>
            <div style={{ background: "#15171c", border: "1px solid #252830", borderRadius: 12, padding: 16, display: "flex", flexDirection: "column", gap: 12, position: "sticky", top: 0 }}>
              <strong style={{ fontSize: 14 }}>成片预览</strong>
              {state.finecut.outputVideo ? (
                <video
                  key={String(state.finecut.renderedAt || state.finecut.outputVideo)}
                  src={`/api/remake/sessions/${state.id}/media/final?v=${encodeURIComponent(String(state.finecut.renderedAt || state.finecut.outputVideo))}`}
                  controls
                  style={{ width: "100%", maxHeight: 500, borderRadius: 10, background: "#000" }}
                />
              ) : (
                <div style={{ height: 380, borderRadius: 10, background: "#1d2027", display: "flex", alignItems: "center", justifyContent: "center", color: "#9ea4b2" }}>尚未渲染成片</div>
              )}
              <a className="btn primary" title="需要自动关联运营反馈，请使用发布包" href={`/api/remake/sessions/${state.id}/media/final`} download={`${state.title}_成片.mp4`} style={{ textAlign: "center", padding: "10px 12px" }}>⬇ 下载导出成片 MP4</a>
              {access?.failed&&state.finecut.outputVideo&&<p role="alert">暂时无法读取导出设置，请刷新后重试。</p>}
              {access?.project&&state.finecut.outputVideo&&<ExportPackage key={state.id+state.finecut.renderedAt} project={access.project} mode="remake" source={state.id} selected={String(state.finecut.renderedAt||"")} at={Number(state.finecut.renderedAt)}/>}
            </div>

            <div style={{ display: "flex", flexDirection: "column", gap: 18, minWidth: 0 }}>
              {/* Story-Driven Brand Large-Font Captions Control */}
              <div style={{ background: "#15171c", border: "1px solid #252830", borderRadius: 12, padding: 16, display: "flex", flexDirection: "column", gap: 12 }}>
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
                  <div>
                    <strong style={{ fontSize: 14 }}>剧情自动字幕与品牌大字体设置（已自适应画面宽度）</strong>
                    <div style={{ fontSize: 11, color: "#9ea4b2", marginTop: 2 }}>
                      按 13 段实际剧情笑点与转折自动规划出场时间与台词（用 *词* 标出 MILO 黄胶囊重点词），也可随时删改。
                    </div>
                  </div>
                  <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                    <button
                      className="btn"
                      disabled={!!busy}
                      onClick={() => runAction("按全片剧情自动规划字幕时间轴", () => apiJson(`/api/remake/sessions/${state.id}/finecut/auto-captions`, { method: "POST" }))}
                    >
                      ✨ 按剧情自动配字幕
                    </button>
                    <button className="btn primary" disabled={!!busy} onClick={() => runAction("按当前字幕重新渲染成片", () => apiJson(`/api/remake/sessions/${state.id}/finecut/render`, {
                      method: "POST",
                      body: JSON.stringify({
                        captionStyle: state.finecut.captionStyle,
                        captions: state.finecut.captionStyle === "off" ? [] : state.finecut.captions,
                        autoCaptions: state.finecut.captionStyle !== "off" && state.finecut.captions.length === 0,
                        includeBrandOutro: state.finecut.includeBrandOutro,
                      }),
                    }))}>应用字幕并重新出片</button>
                  </div>
                </div>
                <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
                  {[
                    ["brand", "★ 品牌动效巨字（默认）"],
                    ["ticket", "品牌小票卡字幕"],
                    ["classic", "经典黄字黑描边"],
                    ["off", "关闭字幕"],
                  ].map(([k, lbl]) => (
                    <button type="button" key={k} className={state.finecut.captionStyle === k ? "btn primary" : "btn"} onClick={() => setState(prev => prev ? { ...prev, finecut: { ...prev.finecut, captionStyle: k as any } } : prev)}>
                      {lbl}
                    </button>
                  ))}
                  {!state.projectName.includes("营销") && (
                    <label style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 12, marginLeft: 6, color: state.finecut.includeBrandOutro ? "#86efac" : "#9ea4b2", cursor: "pointer" }}>
                      <input
                        type="checkbox"
                        checked={!!state.finecut.includeBrandOutro}
                        onChange={e => setState(prev => prev ? { ...prev, finecut: { ...prev.finecut, includeBrandOutro: e.target.checked } } : prev)}
                      />
                      追加 PUGGY ROOM 品牌片尾（竖屏 2 秒 / 16:9 横屏 10 秒）
                    </label>
                  )}
                </div>
                {state.finecut.captionStyle !== "off" && (
                  <div style={{ display: "flex", flexDirection: "column", gap: 8, maxHeight: 240, overflowY: "auto", paddingRight: 4 }}>
                    {state.finecut.captions.length === 0 ? (
                      <div style={{ fontSize: 12, color: "#9ea4b2", padding: "8px 10px", background: "#0e1014", borderRadius: 8 }}>
                        暂无字幕条目。点击上方「✨ 按剧情自动配字幕」会自动按本片笑点生成全片字幕时间轴，或点击下方手动添加。
                      </div>
                    ) : (
                      state.finecut.captions.map((cap, idx) => (
                        <div key={idx} style={{ display: "flex", gap: 8, alignItems: "center", background: "#0e1014", border: "1px solid #252830", borderRadius: 8, padding: "6px 8px" }}>
                          <span style={{ fontSize: 11, color: "#93c5fd", width: 22, textAlign: "center", flexShrink: 0 }}>#{idx + 1}</span>
                          <input
                            type="number"
                            step="0.1"
                            value={cap.t0}
                            onChange={e => {
                              const v = Number(e.target.value);
                              setState(prev => prev ? { ...prev, finecut: { ...prev.finecut, captions: prev.finecut.captions.map((c, i) => i === idx ? { ...c, t0: v } : c) } } : prev);
                            }}
                            style={{ width: 64, background: "#15171c", color: "#fff", border: "1px solid #2f333d", borderRadius: 6, padding: "4px 6px", fontSize: 12 }}
                            title="开始秒数"
                          />
                          <span style={{ color: "#6e7483", fontSize: 11 }}>–</span>
                          <input
                            type="number"
                            step="0.1"
                            value={cap.t1}
                            onChange={e => {
                              const v = Number(e.target.value);
                              setState(prev => prev ? { ...prev, finecut: { ...prev.finecut, captions: prev.finecut.captions.map((c, i) => i === idx ? { ...c, t1: v } : c) } } : prev);
                            }}
                            style={{ width: 64, background: "#15171c", color: "#fff", border: "1px solid #2f333d", borderRadius: 6, padding: "4px 6px", fontSize: 12 }}
                            title="结束秒数"
                          />
                          <input
                            value={cap.text}
                            onChange={e => {
                              const v = e.target.value;
                              setState(prev => prev ? { ...prev, finecut: { ...prev.finecut, captions: prev.finecut.captions.map((c, i) => i === idx ? { ...c, text: v } : c) } } : prev);
                            }}
                            placeholder="英文短句（用 *词* 标重点）"
                            style={{ flex: 1, minWidth: 160, background: "#15171c", color: "#fff", border: "1px solid #2f333d", borderRadius: 6, padding: "5px 8px", fontSize: 12 }}
                          />
                          <button
                            className="btn"
                            style={{ padding: "3px 8px", fontSize: 11, color: "#fca5a5" }}
                            title="删除此条字幕"
                            onClick={() => setState(prev => prev ? { ...prev, finecut: { ...prev.finecut, captions: prev.finecut.captions.filter((_, i) => i !== idx) } } : prev)}
                          >×</button>
                        </div>
                      ))
                    )}
                    <button
                      className="btn"
                      style={{ alignSelf: "flex-start", fontSize: 11, padding: "4px 10px" }}
                      onClick={() => setState(prev => {
                        if (!prev) return prev;
                        const lastEnd = prev.finecut.captions.length ? prev.finecut.captions[prev.finecut.captions.length - 1].t1 : 0.4;
                        const t0 = Number(Math.min(totalDur - 2, lastEnd + 1.0).toFixed(1));
                        const t1 = Number(Math.min(totalDur - 0.2, t0 + 2.2).toFixed(1));
                        return { ...prev, finecut: { ...prev.finecut, captions: [...prev.finecut.captions, { t0, t1, text: "Watch *this*." }] } };
                      })}
                    >+ 手动加一条字幕</button>
                  </div>
                )}
              </div>

              {/* Unified 4-Platform Publishing Copy (All-4 Grid + Instant Tab Switch, Zero Video Reload!) */}
              {state.publishCopyError && <div role="status">成片已保存。四平台文案未更新 · {state.publishCopyError}
                <button className="btn" disabled={!!busy} onClick={()=>runAction("补写发布文案",()=>remakeApi("POST",`sessions/${id}/publish-copy/regenerate`))}>只补写文案</button>
              </div>}
              {state.publishCopy && (
                <FourPlatformCopyPanel
                  platforms={state.publishCopy.platforms}
                  markdown={state.publishCopy.markdown}
                  aspectRatio={state.models.targetAspect || state.models.imageAspect || state.video.aspect}
                  busy={!!busy}
                  onRegenerate={() => runAction("按实际剧情重写四平台发布文案", () => apiJson(`/api/remake/sessions/${state.id}/publish-copy/regenerate`, { method: "POST" }))}
                />
              )}
            </div>
          </div>
        )}
      </main>

      {/* Right Collapsible AI Director Assistant Panel (Step 2-4) */}
      {(activeStep >= 2 && activeStep <= 4) && showAssistant && (
        <aside className="rm-assistant">
          <div className="rm-assistant-head">
            <div>
              <strong style={{ fontSize: 13 }}>AI 导演助手</strong>
              <div style={{ fontSize: 11, color: "var(--muted)", marginTop: 2 }}>可查看原片、讨论全片或一次改多段提示词</div>
            </div>
            <button type="button" className="btn ghost" style={{ padding: "4px 8px" }} onClick={() => setShowAssistant(false)} aria-label="收起 AI 助手">
              <X size={15} />
            </button>
          </div>

          <div className="rm-assistant-messages">
            {(state.assistantChat || []).length === 0 && !chatBusy && (
              <div className="rm-assistant-empty">
                例如：“第 1 段开头加上人群的惊叫，第 3 段让女主人喊 MILO。” 也可以粘贴结果图与原片对照。
              </div>
            )}
            {(state.assistantChat || []).map(msg => (
              <div key={msg.id} style={{
                alignSelf: msg.role === "user" ? "flex-end" : "flex-start",
                maxWidth: "92%",
                background: msg.role === "user" ? "#1e3a6e" : "#15171c",
                border: msg.role === "user" ? "1px solid #3b6fd4" : "1px solid #252830",
                borderRadius: 10, padding: "9px 11px", fontSize: 12, lineHeight: 1.6,
                display: "flex", flexDirection: "column", gap: 8,
              }}>
                {msg.role==="user" && msg.segmentId && !msg.imageId && <small>{state.segments.find(s => s.id === msg.segmentId)?.label}</small>}
                {msg.role==="user" && msg.imageId && <button className="btn" onClick={()=>{selectAssistantSegment(msg.segmentId || selectedPromptSeg,msg.imageId!);setImageSegment(msg.segmentId || null);}}>再次对照这张图</button>}
                <div style={{ whiteSpace: "pre-wrap", wordBreak: "break-word", color: "#eef0f4" }}>{msg.text}</div>
                {msg.role === "assistant" && msg.modifiedSegments && msg.modifiedSegments.length > 0 && (
                  <div style={{ display: "flex", flexDirection: "column", gap: 6, borderTop: "1px solid #252830", paddingTop: 6 }}>
                    <div style={{ display: "flex", flexWrap: "wrap", gap: 4, alignItems: "center" }}>
                      <span style={{ fontSize: 11, color: "#2ec785", fontWeight: 600 }}>✓ 已修改提示词：</span>
                      {msg.modifiedSegments.map(sid => {
                        const segLbl = state.segments.find(s => s.id === sid)?.label || sid;
                        return (
                          <button
                            key={sid}
                            className="btn"
                            style={{ fontSize: 10, padding: "2px 6px", borderColor: "#2ec785", color: "#86efac" }}
                            onClick={() => { selectAssistantSegment(sid); setActiveStep(3); }}
                          >
                            {segLbl}
                          </button>
                        );
                      })}
                    </div>
                    <button
                      className="btn primary"
                      style={{ fontSize: 11, padding: "5px 8px" }}
                      disabled={!!busy || chatBusy}
                      onClick={async () => {
                        setActiveStep(4);
                        for (const sid of msg.modifiedSegments || []) {
                          const segLbl = state.segments.find(s => s.id === sid)?.label || sid;
                          await runAction(`重新生成 ${segLbl}`, () => apiJson(`/api/remake/sessions/${state.id}/videos/${sid}/generate`, { method: "POST" }));
                        }
                      }}
                    >
                      ▶ 立即重新生成已改的 {msg.modifiedSegments.length} 段视频
                    </button>
                  </div>
                )}
              </div>
            ))}
            {chatBusy && (
              <div style={{ alignSelf: "flex-start", background: "#15171c", border: "1px solid #252830", borderRadius: 10, padding: "8px 12px", fontSize: 12, color: "#93c5fd" }}>
                ⏳ 正在处理你的要求…
              </div>
            )}
            <div ref={chatEndRef} />
          </div>

          <div style={{ padding: "8px 12px", borderTop: "1px solid #252830", display: "flex", flexDirection: "column", gap: 8 }}>
            <div className="remake-chat-tools">
              {state.assets.some(a => a.boundImageUrl && (!contextualSegment || a.segments.includes(contextualSegment))) &&
                <button type="button" className="btn" aria-expanded={showSegmentImages} disabled={chatBusy} onClick={() => setShowSegmentImages(v => !v)}>{contextualSegment ? "本段素材" : "项目素材"}</button>}
            </div>
            {showSegmentImages && <div className="remake-chat-images">
              {state.assets.filter(a => a.boundImageUrl && (!contextualSegment || a.segments.includes(contextualSegment))).flatMap(a => [
                {key:a.id, label:a.boundAssetName || a.title, url:a.boundImageUrl, segments:a.segments},
                ...(a.imageVersions || []).map((key,i) => ({key,segments:a.segments,label:a.title + " · 出图 " + (i+1),url:`/api/remake/sessions/${id}/assistant/image/${key}`}))
              ]).map(image => <button type="button" className="btn" key={image.key} title={image.label} onClick={() => {
                const segment = contextualSegment || (image.segments.length === 1 ? image.segments[0] : null);
                selectAssistantSegment(segment || selectedPromptSeg, image.key);
                setImageSegment(segment);
              }}>
                <img src={image.url} alt="" />{image.label}
              </button>)}
            </div>}
            {compareImage && <div className="remake-chat-attachment">
              <img alt="待对照的结果图" src={compareImage.startsWith("upload-") ? `/api/remake/sessions/${id}/assistant/image/${compareImage}` : state.assets.find(a=>a.id===compareImage)?.boundImageUrl}/>
              <span>待对照的结果图</span>
              <button type="button" className="btn" aria-label="移除对照图" disabled={chatBusy} onClick={() => selectAssistantSegment(selectedPromptSeg)}>×</button>
            </div>}
            <div style={{ display: "flex", gap: 6, alignItems: "flex-end" }}>
              <textarea
                rows={2}
                value={chatInput}
                disabled={chatBusy}
                onChange={e => setChatInput(e.target.value)}
                onPaste={e => {
                  const data = e.clipboardData;
                  const image = Array.from(data.files).find(f => f.type.startsWith("image/"))
                    || Array.from(data.items).find(item => item.type.startsWith("image/"))?.getAsFile();
                  if (image) { e.preventDefault(); void attachImage(image); }
                }}
                onKeyDown={e=>{if(e.key==="Enter" && !e.shiftKey && !e.nativeEvent.isComposing){e.preventDefault();void sendAssistant(chatInput);}}}
                placeholder="说说想看什么、改哪里，也可粘贴结果图…"
                style={{ flex: 1, background: "#15171c", color: "#eef0f4", border: "1px solid #2f333d", borderRadius: 8, padding: "7px 9px", fontSize: 12, resize: "none" }}
              />
              <button
                className="btn primary"
                disabled={chatBusy || (!chatInput.trim() && !compareImage)}
                style={{ padding: "8px 12px", fontSize: 12 }}
                onClick={()=>sendAssistant(chatInput)}
              >
                发送
              </button>
            </div>
          </div>
        </aside>
      )}
      </div>

      {/* Video Comparison Detail Modal */}
      {compareModalSeg && (() => {
        const seg = state.segments.find(s => s.id === compareModalSeg);
        const v = state.videos[compareModalSeg];
        const histVersions = v?.versions || [];
        const activeVer = v?.selectedVersion || (histVersions.length ? histVersions[histVersions.length - 1].version : v?.version);
        const activeVerObj = histVersions.find(h => h.version === activeVer);
        const comp = activeVerObj?.comparison;
        const isRunning = Boolean(v && ["queued", "uploading", "submitting", "generating", "retrying"].includes(v.status));
        if (!seg || !comp) return null;
        return (
          <Modal width={900} onClose={() => setCompareModalSeg(null)}>
            <VideoComparison
              key={seg.id + (activeVerObj?.versionLabel || "")}
              title={`${seg.label} · ${activeVerObj?.versionLabel || ""}`}
              comparison={comp} now={nowSec}
              sourceUrl={`/api/remake/sessions/${id}/media/source-clip?segmentId=${seg.id}`}
              generatedUrl={v?.status === "done" ? `/api/remake/sessions/${state.id}/media/segment?segmentId=${seg.id}&version=${activeVer}` : undefined}
              busy={!!busy || isRunning}
              onClose={() => setCompareModalSeg(null)}
              onAction={async (action, promptText) => {
                await runAction("更新本段对比", () => remakeApi("POST", `sessions/${id}/videos/${seg.id}/comparison`, { action, promptText, version: activeVerObj?.version }));
                if (action === "apply" || action === "keep") setCompareModalSeg(null);
              }}
            />
          </Modal>
        );
      })()}
    </div>
  );
}


function comparisonActive(c:Comparison) {
  return c.status === "queued" || c.status === "running";
}

function ComparisonStatus({comparison:c,now}:{comparison:Comparison;now:number}) {
  const active=comparisonActive(c);
  const label=({idle:"未开始",queued:"已启动",running:"正在对比",ready:"已完成",kept:"已保留",error:"未完成"} as Record<string,string>)[c.status] || c.status;
  const tone=active ? "blue" : c.status === "error" ? "amber" : c.status === "idle" ? "neutral" : "green";
  const end=active ? now : c.finishedAt;
  const seconds=c.startedAt && end ? Math.max(0, Math.floor(end-c.startedAt)) : null;
  return <span className={`rm-pill rm-comp-indicator ${tone}`}>{active && <span className="rm-comp-spinner" aria-hidden="true"/>}{label}
    {seconds !== null && <span role="timer" aria-label="对比用时">{Math.floor(seconds/60)}:{String(seconds%60).padStart(2,"0")}</span>}
  </span>;
}

function VersionPrompt({session,segment,version}:{session:string;segment:string;version:number}) {
  const [prompt,setPrompt] = useState("");
  const [error,setError] = useState("");
  const [loading,setLoading] = useState(false);
  return <details className="set-details" onToggle={async e => {
    if (!e.currentTarget.open || prompt || loading) return;
    setLoading(true);
    setError("");
    try {
      const data = await remakeApi<{promptText:string}>("GET", `sessions/${session}/videos/${segment}/versions/${version}/prompt`);
      setPrompt(data.promptText);
    } catch (e) {
      setError(e instanceof Error ? e.message : "读取生成用词失败");
    } finally { setLoading(false); }
  }}>
    <summary>查看 R{String(version).padStart(2,"0")} 生成用词</summary>
    {prompt ? <pre className="rm-comp-pre">{prompt}</pre> : <span role="status">{error || "读取中…"}</span>}
  </details>;
}

function VideoComparison({title,comparison:c,now,sourceUrl,generatedUrl,busy,onAction,onClose}:{title:string;comparison:Comparison;now:number;sourceUrl:string;generatedUrl?:string;busy:boolean;onAction:(action:string,prompt?:string)=>unknown;onClose:()=>void}) {
  const [draft,setDraft]=useState<string|null>(null);
  return <div className="rm-comp-modal">
    <div className="rm-comp-modal-head">
      <div className="row">
        <h2 style={{margin:0}}>{title} · 原片对比</h2>
        <ComparisonStatus comparison={c} now={now}/>
      </div>
      <button type="button" className="btn ghost" style={{padding:"4px 8px"}} onClick={onClose} aria-label="关闭"><X size={16}/></button>
    </div>

    <div className="rm-comp-videos">
      <div className="rm-comp-video-box">
        <div className="rm-comp-video-label">原片段</div>
        <video controls preload="metadata" src={sourceUrl} className="rm-video-player"/>
      </div>
      {generatedUrl && <div className="rm-comp-video-box">
        <div className="rm-comp-video-label">当前生成结果</div>
        <video controls preload="metadata" src={generatedUrl} className="rm-video-player"/>
      </div>}
    </div>

    {c.error && <div className="set-notice-warn" role="status">{c.error}</div>}
    {c.evidence && <div className="rm-comp-section">
      <div className="rh-label">逐段对比分析</div>
      <div className="rm-comp-evidence">{c.evidence}</div>
    </div>}
    {c.status==="ready" && !c.suggestion && <div className="rh-notice">对比通过，建议保留当前版本。</div>}
    {c.originalPrompt && <details className="set-details">
      <summary><span>本版实投提示词</span></summary>
      <div className="set-details-body"><pre className="rm-comp-pre">{c.originalPrompt}</pre></div>
    </details>}
    {["ready","kept"].includes(c.status) && <>
      {c.changeNote && <div className="rm-comp-section">
        <div className="rh-label">修改要点</div>
        <p style={{margin:0,lineHeight:1.6,color:"var(--ink)"}}>{c.changeNote}</p>
      </div>}
      {c.suggestion && <label className="set-field">
        <span className="rh-label">建议提示词（可微调后采用）</span>
        <textarea className="rm-prompt-editor" rows={7} value={draft ?? c.suggestion} onChange={e=>setDraft(e.target.value)}/>
      </label>}
    </>}

    <div className="set-card-footer" style={{justifyContent:"flex-end"}}>
      {c.status==="error" && <button className="btn primary" disabled={busy} onClick={()=>onAction("retry")}>继续对比或补写建议</button>}
      {["ready","kept"].includes(c.status) && c.status!=="kept" && <button className="btn" disabled={busy} onClick={()=>onAction("keep")}>保留当前版本</button>}
      {["ready","kept"].includes(c.status) && c.suggestion && <button className="btn primary" disabled={busy || !(draft ?? c.suggestion).trim()} onClick={()=>onAction("apply",draft ?? c.suggestion)}>采用建议并重新生成本段</button>}
      <button type="button" className="btn ghost" onClick={onClose}>关闭</button>
    </div>
  </div>;
}


type ModelReceipt = {role:string;model:string;provider:string;reportedModel?:string;effort?:string;stage:string;run?:string;usage?:Record<string,any>;images:number;queries:number;status:string;error?:string};
function ModelReceipts({id}:{id:string}) {
  const [rows,setRows]=useState<ModelReceipt[]>([]);
  const [error,setError]=useState("");
  async function refresh(){
    try {setRows(await remakeApi<ModelReceipt[]>("GET",`sessions/${id}/model-receipts`));setError("");}
    catch(e:any){setError(e.message);}
  }
  return <details onToggle={e=>{if(e.currentTarget.open) void refresh();}}><summary>模型调用记录</summary>
    <button className="btn" onClick={refresh}>刷新记录</button>
    {error || (!rows.length && "暂无调用")}
    <div style={{maxHeight:240,overflow:"auto"}}>
      {rows.map((r,i)=>{
        const u=r.usage;
        const stage=({vision_run:"原片分析",asset_descriptions:"素材描述",language_runs:"文字翻译",assistant_runs:"助手",generated_videos:"视频对比",prompt_runs:"分段写词",prompt_edits:"修改提示词",caption_run:"精剪字幕",publish_run:"发布文案"} as Record<string,string>)[r.stage.split("/")[0]];
        const segment=r.stage.match(/(?:^|[/_])(S\d+)(?=[_/-]|$)/)?.[1] || "";
        return <details key={i}><summary>{stage} {segment} · {r.reportedModel || r.model}</summary>
          <div>{r.role==="vision"?"看画面":"写文字"} · {r.effort || "默认强度"} · {r.status}</div>
          <div>附件 {r.images} 张 · 查询 {r.queries} 次</div>
          <div>输入 {u?.prompt_tokens ?? u?.input_tokens ?? u?.inputTokens ?? "未返回"} · 输出 {u?.completion_tokens ?? u?.output_tokens ?? u?.outputTokens ?? "未返回"}</div>
          {(u?.prompt_tokens_details?.cached_tokens ?? u?.cached_input_tokens ?? u?.cachedReadTokens)!=null && <div>缓存 {u?.prompt_tokens_details?.cached_tokens ?? u?.cached_input_tokens ?? u?.cachedReadTokens}</div>}
          {(u?.completion_tokens_details?.reasoning_tokens ?? u?.thoughtTokens)!=null && <div>推理 {u?.completion_tokens_details?.reasoning_tokens ?? u?.thoughtTokens}</div>}
          {r.error && <div>{r.error}</div>}
        </details>;
      })}
    </div>
  </details>;
}
