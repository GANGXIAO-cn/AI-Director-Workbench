import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useAttention, useAttentionTitle } from "./Attention";
import { remakeApi } from "./api";
import { ChatTime, usePoll } from "./ui";
import {
  BookOpen, ChevronUp, Clapperboard, FileText, Film, FolderOpen, GripHorizontal, Images, ListChecks, Menu,
  MessagesSquare, Minus, NotebookPen, Palette, PanelLeftClose, PencilLine, Settings,
  type LucideIcon,
} from "lucide-react";

type EpisodeLink = {
  id: string;
  display_code: string;
  title: string;
  created_at: number;
  currentStage?: string;
  currentStageLabel?: string;
  label?: string;
  tone?: string;
  running?: boolean;
  runningLabel?: string;
};

type ProjectLink = {
  id: string;
  name: string;
  recentVisible: boolean;
  recent: EpisodeLink[];
  runningEpisodes?: EpisodeLink[];
};

type RemakeSessionLink = {
  id: string;
  title: string;
  projectId?: string;
  projectName?: string;
  step?: number;
  stepLabel?: string;
  updatedAt?: number;
  running?: boolean;
  runningLabel?: string;
  runningUpdatedAt?: number;
};

type NavItem = [id: string, label: string, href: string, icon: LucideIcon];
type RecentFilter = "all" | "episode" | "remake";

type RunningEntry = {
  key: string;
  kind: "episode" | "remake";
  id: string;
  label: string;
  href: string;
  statusText: string;
  progressAt?: number;
  tooltip: string;
  isCurrent: boolean;
};

function currentRouteIds(hash: string) {
  const [path] = hash.replace(/^#/, "").split("?");
  const parts = path.split("/").filter(Boolean);
  return {
    episodeId: parts[0] === "e" ? parts[1] : undefined,
    remakeId: parts[0] === "remake" ? parts[1] : undefined,
  };
}

export function SideNav({ active, projects, projectId, owner, episode, hash }: {
  active: string;
  projects: ProjectLink[];
  projectId?: string;
  owner?: string;
  episode: boolean;
  hash: string;
}) {
  const [opened, setOpened] = useState(false);
  const [floatMinimized, setFloatMinimized] = useState(false);
  const [floatPos, setFloatPos] = useState<{ x: number; y: number } | null>(() => {
    try {
      const saved = JSON.parse(localStorage.getItem("director.running-float.pos.v1") || "null");
      if (saved && typeof saved.x === "number" && typeof saved.y === "number") return saved;
    } catch { /* ignore */ }
    return null;
  });
  const [recentFilter, setRecentFilter] = useState<RecentFilter>("all");
  const nav = useRef<HTMLElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  const floatDock = useRef<HTMLDivElement>(null);
  const dragRef = useRef<{ startX: number; startY: number; origX: number; origY: number; moved: boolean } | null>(null);

  useEffect(() => { setOpened(false); }, [hash]);

  const startFloatDrag = useCallback((e: React.PointerEvent<HTMLElement>) => {
    if ((e.target as HTMLElement).closest("button, a")) return;
    const el = floatDock.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    dragRef.current = { startX: e.clientX, startY: e.clientY, origX: rect.left, origY: rect.top, moved: false };
    const onMove = (ev: PointerEvent) => {
      const d = dragRef.current;
      if (!d) return;
      const dx = ev.clientX - d.startX;
      const dy = ev.clientY - d.startY;
      if (Math.abs(dx) > 3 || Math.abs(dy) > 3) d.moved = true;
      const curRect = floatDock.current?.getBoundingClientRect();
      const w = curRect?.width ?? 280;
      const h = curRect?.height ?? 44;
      const x = Math.max(8, Math.min(window.innerWidth - w - 8, d.origX + dx));
      const y = Math.max(8, Math.min(window.innerHeight - h - 8, d.origY + dy));
      setFloatPos({ x, y });
    };
    const onUp = () => {
      document.removeEventListener("pointermove", onMove);
      document.removeEventListener("pointerup", onUp);
      const elNow = floatDock.current;
      if (dragRef.current?.moved && elNow) {
        const r = elNow.getBoundingClientRect();
        try { localStorage.setItem("director.running-float.pos.v1", JSON.stringify({ x: Math.round(r.left), y: Math.round(r.top) })); } catch { /* ignore */ }
      }
      dragRef.current = null;
    };
    document.addEventListener("pointermove", onMove);
    document.addEventListener("pointerup", onUp);
  }, []);

  useEffect(() => {
    if (!opened) return;
    const close = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        setOpened(false);
        toggle.current?.focus();
      }
    };
    const outside = (e: PointerEvent) => {
      if (!nav.current?.contains(e.target as Node)) setOpened(false);
    };
    document.addEventListener("keydown", close, true);
    document.addEventListener("pointerdown", outside);
    return () => {
      document.removeEventListener("keydown", close, true);
      document.removeEventListener("pointerdown", outside);
    };
  }, [opened]);

  const { episodeId: curEpisodeId, remakeId: curRemakeId } = useMemo(() => currentRouteIds(hash), [hash]);

  const recent = useMemo(
    () => projects
      .filter(p => p.recentVisible)
      .flatMap(p => p.recent || [])
      .sort((a, b) => b.created_at - a.created_at)
      .slice(0, 6),
    [projects],
  );

  useEffect(() => {
    if (episode && projectId) {
      try { sessionStorage.setItem("director.workspace." + projectId, hash); } catch { /* optional */ }
    }
  }, [episode, projectId, hash]);

  const attention = useAttention();
  useAttentionTitle(attention);
  const attentionMap = useMemo(() => new Map(attention.map(a => [a.episodeId, a])), [attention]);

  let workspace = recent.length ? "#/e/" + recent[0].id + "/" + (recent[0].currentStage || "story") : "";
  try {
    const saved = owner && sessionStorage.getItem("director.workspace." + owner);
    if (saved?.startsWith("#/e/")) workspace = saved;
  } catch { /* use recent episodes */ }

  const [remakeSessions, setRemakeSessions] = useState<RemakeSessionLink[]>([]);
  const remakeListRead = useRef(0);
  const loadRemakes = useCallback(async () => {
    const read = ++remakeListRead.current;
    try {
      const data = await remakeApi<{ sessions?: RemakeSessionLink[] }>("GET", "sessions");
      if (read === remakeListRead.current) setRemakeSessions(data.sessions || []);
    } catch { /* Keep the last observed tasks during a connection interruption. */ }
  }, []);

  useEffect(() => { void loadRemakes(); }, [hash, loadRemakes]);
  useEffect(() => {
    addEventListener("remake-archive-changed", loadRemakes);
    return () => removeEventListener("remake-archive-changed", loadRemakes);
  }, [loadRemakes]);
  usePoll(true, () => {
    dispatchEvent(new Event("projects-changed"));
    return loadRemakes();
  }, 5000);

  const remakeRecent = useMemo(() => remakeSessions.slice(0, 6), [remakeSessions]);

  const runningEntries = useMemo<RunningEntry[]>(() => {
    const seen = new Set<string>();
    const list: RunningEntry[] = [];
    for (const p of projects) {
      const candidates = [...(p.runningEpisodes || []), ...(p.recent || []).filter(e => e.running)];
      for (const e of candidates) {
        if (!e.running || seen.has("ep:" + e.id)) continue;
        seen.add("ep:" + e.id);
        const title = `${e.display_code} ${e.title || "未命名"}`;
        const statusText = e.runningLabel || "运行中";
        list.push({
          key: "ep:" + e.id,
          kind: "episode",
          id: e.id,
          label: title,
          href: `#/e/${e.id}/${e.currentStage || "story"}`,
          statusText,
          tooltip: `${title} · ${e.currentStageLabel || "制作中"} · ${statusText}`,
          isCurrent: curEpisodeId === e.id,
        });
      }
    }
    for (const rm of remakeSessions) {
      if (!rm.running || seen.has("rm:" + rm.id)) continue;
      seen.add("rm:" + rm.id);
      const statusText = rm.runningLabel || "生成中";
      list.push({
        key: "rm:" + rm.id,
        kind: "remake",
        id: rm.id,
        label: rm.title || "未命名拉片",
        href: `#/remake/${rm.id}`,
        statusText,
        progressAt: rm.runningUpdatedAt,
        tooltip: `[拉片] ${rm.title || "未命名拉片"} · ${rm.stepLabel || "制作中"} · ${statusText}`,
        isCurrent: curRemakeId === rm.id,
      });
    }
    return list;
  }, [projects, remakeSessions, curEpisodeId, curRemakeId]);

  const hasRunning = runningEntries.length > 0;
  useEffect(() => {
    const dock = floatDock.current;
    if (!dock || !floatPos || !hasRunning) return;
    const clamp = () => {
      const r = dock.getBoundingClientRect();
      const x = Math.max(8, Math.min(window.innerWidth - r.width - 8, floatPos.x));
      const y = Math.max(8, Math.min(window.innerHeight - r.height - 8, floatPos.y));
      if (x !== floatPos.x || y !== floatPos.y) setFloatPos({ x, y });
    };
    const size = new ResizeObserver(clamp);
    size.observe(dock);
    window.addEventListener("resize", clamp);
    return () => {
      size.disconnect();
      window.removeEventListener("resize", clamp);
    };
  }, [floatPos, hasRunning]);

  const hasBothKinds = recent.length > 0 && remakeRecent.length > 0;
  const effectiveFilter: RecentFilter = hasBothKinds ? recentFilter : "all";
  const showRemakeRecent = effectiveFilter === "all" || effectiveFilter === "remake";
  const showEpisodeRecent = effectiveFilter === "all" || effectiveFilter === "episode";

  const items: NavItem[] = [["idea", "创作", "#/", PencilLine], ["projects", "项目", "#/projects", FolderOpen]];
  items.push(["library", "资产库", owner ? "#/p/" + owner + "/library" : "#/library", Images]);
  items.push(["knowledge", "剧本知识库", "#/knowledge", BookOpen], ["palette", "导演风格与色卡", "#/palette", Palette]);
  if (episode || workspace) items.push(["episode", "导演工作区", episode ? hash : workspace, MessagesSquare]);
  const system: NavItem[] = [["tasks", "任务记录", "#/sys/tasks", ListChecks], ["settings", "设置", "#/sys/settings", Settings]];

  const link = ([key, label, href, Icon]: NavItem) => (
    <a
      key={key}
      className={"nav" + (active === key ? " on" : "")}
      href={href}
      aria-label={label}
      aria-current={active === key ? "page" : undefined}
      title={label}
      onClick={() => setOpened(false)}
    >
      <Icon size={17} aria-hidden="true" />
      <span>{label}</span>
      {key === "episode" && runningEntries.length > 0 && (
        <span className="nav-run-badge" title={`${runningEntries.length} 个任务正在运行中`}>
          <i className="nav-pulse-dot" aria-hidden="true" />
          {runningEntries.length}
        </span>
      )}
    </a>
  );

  return (
    <div className={"nav-dock" + (episode ? " compact" : "")}>
      <nav
        className={"sidenav global-nav" + (opened ? " expanded" : "")}
        aria-label="主导航"
        ref={nav}
        onBlur={e => {
          if (opened && e.relatedTarget && !e.currentTarget.contains(e.relatedTarget as Node)) setOpened(false);
        }}
      >
        <div className="nav-brand">
          <a href="#/" title="导演工作台首页"><Clapperboard size={19} /><span>导演工作台</span></a>
          <button
            type="button"
            ref={toggle}
            className={runningEntries.length > 0 ? "has-running" : undefined}
            aria-label={opened ? "收起主导航" : "展开主导航"}
            aria-expanded={opened}
            onClick={() => setOpened(!opened)}
          >
            {opened ? <PanelLeftClose size={19} /> : <Menu size={19} />}
            {!opened && runningEntries.length > 0 && <i className="nav-brand-dot" aria-hidden="true" />}
          </button>
        </div>

        {items.map(link)}

        <div className="nav-history">

          {attention.length > 0 && (
            <section className="nav-group nav-group-attention" aria-label="正在等候外部服务">
              <div className="nav-group-head">
                <h2><i className="nav-attn-dot" aria-hidden="true" />待关注</h2>
                <span className="nav-count attention">{attention.length}</span>
              </div>
              {attention.map(a => {
                const title = `${a.displayCode} ${a.title || "未命名"}`;
                const isCur = curEpisodeId === a.episodeId;
                return (
                  <a
                    key={"attn-" + a.episodeId}
                    className={"nav nav-run-item attention" + (isCur ? " on" : "")}
                    href={`#/e/${a.episodeId}/${a.stage || "story"}`}
                    aria-current={isCur ? "page" : undefined}
                    title={`${title} · ${a.reason || "等候外部服务"}`}
                    onClick={() => setOpened(false)}
                  >
                    <div className="nav-run-top">
                      <FileText size={14} className="nav-kind-icon episode" aria-hidden="true" />
                      <span className="nav-run-title">{title}</span>
                    </div>
                    <div className="nav-run-meta">
                      <span className="nav-status-pill attention">等候外部服务</span>
                    </div>
                  </a>
                );
              })}
            </section>
          )}

          {(recent.length > 0 || remakeRecent.length > 0) && (
            <section className="nav-group" aria-label="最近剧集">
              <div className="nav-group-head">
                <h2>最近剧集</h2>
                {hasBothKinds && (
                  <div className="nav-filter" role="tablist" aria-label="筛选剧集类型">
                    {([["all", "全部"], ["episode", "剧集"], ["remake", "拉片"]] as [RecentFilter, string][]).map(([val, text]) => (
                      <button
                        key={val}
                        type="button"
                        role="tab"
                        aria-selected={effectiveFilter === val}
                        className={effectiveFilter === val ? "on" : undefined}
                        onClick={() => setRecentFilter(val)}
                      >
                        {text}
                      </button>
                    ))}
                  </div>
                )}
              </div>

              {showEpisodeRecent && recent.map(e => {
                const title = `${e.display_code} ${e.title || "未命名"}`;
                const isCur = curEpisodeId === e.id;
                const attn = attentionMap.get(e.id);
                const tip = [title, e.currentStageLabel, e.running ? e.runningLabel : (attn ? "等候外部服务" : e.label)].filter(Boolean).join(" · ");
                return (
                  <a
                    key={e.id}
                    className={"nav nav-recent-item" + (isCur ? " on" : "") + (e.running ? " is-running" : "")}
                    href={`#/e/${e.id}/${e.currentStage || "story"}`}
                    aria-label={title}
                    aria-current={isCur ? "page" : undefined}
                    title={tip}
                    onClick={() => setOpened(false)}
                  >
                    <FileText size={15} className="nav-kind-icon episode" aria-hidden="true" />
                    <span className="nav-recent-title">{title}</span>
                    {e.running
                      ? <i className="nav-pulse-dot" title={e.runningLabel || "运行中"} aria-label={e.runningLabel || "运行中"} />
                      : attn
                        ? <i className="nav-attn-dot" title="等候外部服务" aria-label="等候外部服务" />
                        : null}
                  </a>
                );
              })}

              {showRemakeRecent && remakeRecent.map(rm => {
                const title = rm.title || "未命名拉片";
                const isCur = curRemakeId === rm.id;
                const tip = [`[拉片] ${title}`, rm.stepLabel, rm.running ? rm.runningLabel : ""].filter(Boolean).join(" · ");
                return (
                  <a
                    key={rm.id}
                    className={"nav nav-recent-item" + (isCur ? " on" : "") + (rm.running ? " is-running" : "")}
                    href={`#/remake/${rm.id}`}
                    aria-label={`拉片 ${title}`}
                    aria-current={isCur ? "page" : undefined}
                    title={tip}
                    onClick={() => setOpened(false)}
                  >
                    <Film size={15} className="nav-kind-icon remake" aria-hidden="true" />
                    <span className="nav-recent-title">{title}</span>
                    {rm.running
                      ? <i className="nav-pulse-dot" title={rm.runningLabel || "运行中"} aria-label={rm.runningLabel || "运行中"} />
                      : effectiveFilter === "all" && <span className="nav-mode-chip remake">拉片</span>}
                  </a>
                );
              })}
            </section>
          )}

          {projects.length > 0 && (
            <section className="nav-group nav-group-projects" aria-label="项目列表">
              <div className="nav-group-head">
                <h2>项目列表</h2>
                <span className="nav-count">{projects.length}</span>
              </div>
              {projects.map(p => (
                <div key={p.id}>
                  {link([p.id, p.name, "#/p/" + p.id, FolderOpen])}
                  {p.id === projectId && (
                    <div className="project-subnav">
                      {link(["topics", "选题池", "#/p/" + p.id + "/topics", NotebookPen])}
                    </div>
                  )}
                </div>
              ))}
            </section>
          )}
        </div>

        <div className="nav-system">{system.map(link)}</div>
      </nav>

      {runningEntries.length > 0 && (
        <div
          ref={floatDock}
          className={"floating-running-dock" + (floatMinimized ? " minimized" : "")}
          role="region"
          aria-label="运行中的任务"
          style={floatPos ? { left: floatPos.x, top: floatPos.y, right: "auto", bottom: "auto" } : undefined}
        >
          <div className="floating-running-head" onPointerDown={startFloatDrag} title="按住拖动浮窗位置">
            <div className="floating-running-title">
              <GripHorizontal size={13} className="floating-running-grip" aria-hidden="true" />
              <i className="nav-pulse-dot" aria-hidden="true" />
              <span>运行中</span>
              <span className="nav-count running">{runningEntries.length}</span>
            </div>
            <button
              type="button"
              className="floating-running-toggle"
              aria-label={floatMinimized ? "展开运行中任务" : "收起为胶囊"}
              title={floatMinimized ? "展开任务列表" : "收起为胶囊"}
              onClick={() => setFloatMinimized(v => !v)}
            >
              {floatMinimized ? <ChevronUp size={14} /> : <Minus size={14} />}
            </button>
          </div>
          {!floatMinimized && (
            <div className="floating-running-list">
              {runningEntries.map(item => (
                <a
                  key={item.key}
                  className={"floating-running-item " + item.kind + (item.isCurrent ? " on" : "")}
                  href={item.href}
                  aria-current={item.isCurrent ? "page" : undefined}
                  title={item.tooltip}
                  onClick={() => setOpened(false)}
                >
                  {item.kind === "remake"
                    ? <Film size={13} className="nav-kind-icon remake" aria-hidden="true" />
                    : <FileText size={13} className="nav-kind-icon episode" aria-hidden="true" />}
                  <span className="floating-running-name">{item.label}</span>
                  {item.progressAt && <small className="floating-running-time">最近进展 <ChatTime at={item.progressAt} /></small>}
                  <span className="nav-status-pill running">{item.statusText}</span>
                </a>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
