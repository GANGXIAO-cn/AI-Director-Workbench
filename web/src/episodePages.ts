import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { q, remakeApi } from "./api";

export type EpisodeMode = "normal" | "remake";
type Filter = "all" | "producing" | "finished" | "archived";
type Sort = "newest" | "oldest" | "code_asc" | "code_desc";
export type PageQuery = {page: number; pageSize: number; status: Filter; sort: Sort; search: string};
type Page = {
  page: number; total: number; counts: Record<Filter, number>;
  episodes?: any[]; sessions?: any[];
};
type NormalPage = Page & {
  project: {id: string; name: string; reservedEpisodeCodes: string[]};
  settings: {total: number; required: number; variable: number};
  todos: any[];
  activeEpisode: {id:string; display_code:string; currentStage:string} | null;
};
const firstPage: PageQuery = {page:1, pageSize:20, status:"all", sort:"newest", search:""};
type View = {mode: EpisodeMode; normal: PageQuery; remake: PageQuery};
const initial: View = {mode:"normal", normal:firstPage, remake:firstPage};
// Only remember navigation for this tab's lifetime. Never cache cards or selection.
const positions = new Map<string, {view:View; top:number}>();
export function showNewEpisode(id: string, mode: EpisodeMode = "normal") {
  const view = positions.get(id)?.view ?? initial;
  positions.set(id, {view:{...view, mode, [mode]:{...firstPage, pageSize:view[mode].pageSize}}, top:0});
  dispatchEvent(new CustomEvent("episode-created", {detail:id}));
}

function usePage<T extends Page>(id:string, mode:EpisodeMode, query:PageQuery, active:boolean) {
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    function refresh(e:Event) {
      if ((e as CustomEvent).detail === id) setRevision(n=>n+1);
    }
    window.addEventListener("sp-received",refresh);
    return () => window.removeEventListener("sp-received",refresh);
  },[id]);
  const [result, setResult] = useState<{query?:PageQuery; data?:T; error?:string}>({});
  useEffect(() => {
    if (!active) return;
    let current = true;
    const {page, pageSize, status, sort, search} = query;
    const read = mode === "normal"
      ? q<T>("project_episode_page", {project_id:id, page, page_size:pageSize, status, sort, search})
      : remakeApi<T>("GET", "sessions?" + new URLSearchParams({
          projectId:id, page:String(page), pageSize:String(pageSize), status, sort, search
        }));
    read.then(data => { if (current) setResult({query, data}); })
      .catch(error => { if (current) setResult(last => ({query, data:last.data, error:error.message})); });
    return () => { current = false; };
  }, [active, id, mode, query, revision]);
  return {data:result.data, pending:result.query !== query, error:result.query === query ? result.error : undefined,
    reload:() => setRevision(n => n + 1)};
}

export function useEpisodePages(id:string, active:boolean) {
  const [view,setView] = useState(() => positions.get(id)?.view ?? initial);
  const [createdCount,setCreatedCount] = useState(0);
  const root = useRef<HTMLDivElement>(null);
  const top = useRef(positions.get(id)?.top ?? 0);
  const auto = useRef(!positions.has(id));
  const normal = usePage<NormalPage>(id, "normal", view.normal, active);
  const remake = usePage<Page>(id, "remake", view.remake, active);
  const mode = view.mode;
  const result = mode === "normal" ? normal : remake;
  const query = view[mode];
  function switchMode(next:EpisodeMode) {
    auto.current = false;
    top.current = 0;
    setView(prev => ({...prev,mode:next}));
  }
  function change(patch:Partial<PageQuery>) {
    auto.current = false;
    top.current = 0;
    setView(prev => ({...prev,[mode]:{...prev[mode],page:1,...patch}}));
  }
  useEffect(() => {
    if (!auto.current || !normal.data || !remake.data) return;
    auto.current = false;
    if (!normal.data.counts.all && remake.data.counts.all) switchMode("remake");
  }, [normal.data,remake.data]);
  useEffect(() => {
    function created(e:Event) {
      if ((e as CustomEvent).detail !== id) return;
      auto.current = false;
      top.current = 0;
      setView(positions.get(id)!.view);
      setCreatedCount(value => value + 1);
    }
    addEventListener("episode-created",created);
    return () => removeEventListener("episode-created",created);
  }, [id]);
  useLayoutEffect(() => {
    if (!active || !normal.data || !result.data || result.pending || result.error) return;
    const main = root.current?.closest("main");
    if (!main) return;
    const remember = () => {
      top.current = main.scrollTop;
      positions.set(id, {view,top:top.current});
    };
    main.scrollTop = top.current;
    remember();
    main.addEventListener("scroll", remember);
    return () => main.removeEventListener("scroll", remember);
  }, [id, active, view, normal.data, result.data, result.pending, result.error]);
  return {id, root, query, mode, browserKey:mode+createdCount, switchMode, change, normal, remake, result};
}
