import { useCallback, useEffect, useRef, useState } from "react";
import { ChevronDown, Download, RefreshCw, PackageOpen } from "lucide-react";
import { socialApi } from "./api";
import { ErrorLine, Modal, useAction, usePoll } from "./ui";
import "./socialPublisher.css";

const site = "https://socpub.puggyroom.com";
const sites = { project: "整个项目", all: "多平台综合", facebook: "Facebook", instagram: "Instagram", youtube: "YouTube" };
const title = (key: string) => sites[key as keyof typeof sites] || key;
const date = (v: string | null) =>
  v
    ? new Date(v).toLocaleString("zh-CN", {
        timeZone: "Asia/Shanghai",
        month: "numeric",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      })
    : "暂无数据";
type Freshness = {
  scope: string;
  available_through: string | null;
  delayed: boolean;
  reason?: string | null;
};
type Work = {
  work_uid: string;
  code?: string;
  title?: string;
  summary?: string;
  outcomes: { scope: string; window: string; weight:number|null; state:"scored"|"uncompared"|"unavailable" }[];
};
type Direction = {
  scope: string;
  series: string;
  purpose: string;
  form: string;
  band_start_sec: number;
  window: string;
  labels: string[];
  state: "insufficient" | "neutral" | "signal";
  weight: number | null;
};
export type Evidence = {
  schema_version?: string;
  version: number | null;
  platform: string;
  syncedAt?: string;
  rule_version?: string;
  freshness?: Freshness[];
  works?: Work[];
  directions?: Direction[];
};
const windowLabels: Record<string, string> = { D1: "首日", D7: "第七日", latest: "累计" };
const windowName = (name: string) => windowLabels[name] ?? name;
function Dates({ items }: { items: Freshness[] }) {
  const reasons: Record<string, string> = {
    rate_limited: "平台限流",
    quota_exhausted: "额度已用完",
    authorization: "授权异常",
    failed: "采集失败",
  };
  return (
    <div className="small muted">
      {items.map((p) => (
        <div key={p.scope}>
          {title(p.scope)} · {p.available_through ? "数据截至 " + date(p.available_through) : "暂无数据日期"}
          {p.delayed && " · 延迟" + (p.reason ? " · " + (reasons[p.reason] || p.reason) : "")}
        </div>
      ))}
    </div>
  );
}
export type FeedbackUse = {
  reason: string;
  sources: ({group:"works"; version:number; work_uid:string} & Work["outcomes"][number]
      | {group:"directions"; version:number} & Direction)[];
};

function directionLabel(g: Direction) {
  if (g.state === "insufficient" || g.weight == null) return "资料不足";
  if (g.state === "neutral") return "中性（0）";
  return `倾向${g.labels[g.weight > 0 ? 0 : 1]}（${g.weight}）`;
}

function Score({ result }: { result: Work["outcomes"][number] }) {
  return <p>{title(result.scope)} · {windowName(result.window)} · {result.weight == null ? "暂无权重" :
    `权重 ${result.weight}/100${result.state === "uncompared" ? "（无同组对照）" : ""}`}</p>;
}

export function CreativeFeedback({ value, use, state }: { value?: Evidence; use?: FeedbackUse; state?:string }) {
  if (state==="unavailable") return <p className="muted small">本轮无可用权重</p>;
  if (state==="missing") return <p className="research-note">权重说明缺失</p>;
  if (value?.schema_version !== "weights-1" || value.version == null ||
      !(value.works?.length || value.directions?.length)) return null;
  if (!use) return <><h4>运营反馈</h4><p>本轮有反馈，未记录这条创意是否借鉴。</p></>;
  if (state && !use.sources.length) return use.reason
    ? <details className="research-reason"><summary><span>运营反馈 · 本题未采用</span> · {use.reason}</summary></details>
    : <p className="research-note">权重未采用 · 理由缺失</p>;
  const grouped = new Map<string, Work["outcomes"]>();
  const directions: Direction[] = [];
  for (const ref of use.sources) {
    if (ref.version !== value.version) continue;
    if (ref.group === "directions") {
      directions.push(ref);
    } else {
      const scores = grouped.get(ref.work_uid) ?? [];
      scores.push(ref);
      grouped.set(ref.work_uid, scores);
    }
  }
  const total = directions.length + [...grouped.values()].reduce((n, rows) => n + rows.length, 0);
  return <>
    <h4>运营反馈 · {use.sources.length ? "本题借鉴了什么" : "本题未采用"}</h4>
    {!use.reason ? <p className="research-note">权重借鉴说明缺失</p> :
      use.reason.length > 100 ? <details className="research-long">
        <summary><span>{Array.from(use.reason).slice(0, 88).join("")}… <b>展开全文</b></span><b>收起全文</b></summary>
        <p>{use.reason}</p>
      </details> : <p>{use.reason}</p>}
    {total>0 && <details className="research-evidence">
      <summary>查看原始依据{grouped.size>0 && ` · ${grouped.size} 部作品`}{directions.length>0 && ` · ${directions.length} 条方向`} · {total} 条记录 · 第 {value.version} 版</summary>
      {[...grouped].map(([uid, scores]) => {
        const work = value.works?.find(w => w.work_uid === uid);
        return <div className="sp-group" key={uid}>
          <strong>{work?.code || work?.title || `作品 ${uid}`} · {scores.length} 条</strong>
          {scores.map((score,i) => <Score key={i} result={score}/>)}
        </div>;
      })}
      {directions.map((ref,i) => <div className="sp-group" key={i}>
        <p>方向权重 · {title(ref.scope)} · {windowName(ref.window)} · {ref.labels.join(" / ")} · {directionLabel(ref)}</p>
        <small>{ref.series} · {ref.purpose} · {ref.form} · {ref.band_start_sec} 秒档 · 第 {value.version} 版</small>
      </div>)}
    </details>}
  </>;
}

export function ResearchEvidence({ value }: { value: Evidence }) {
  if (value.version == null)
    return <div className="muted small">{title(value.platform)} · 本轮开题时没有运营反馈</div>;
  const works = new Map((value.works || []).map((w) => [w.work_uid, w]));
  const name = (uid: string) =>
    works.get(uid)?.code || works.get(uid)?.title || "作品 " + uid;
  return (
    <details className="sp-panel">
      <summary>
        本轮参考依据 · {title(value.platform)} · 反馈第 {value.version} 版
      </summary>
      <div className="small muted">
        仅供构思参考，不能预测新作品表现。
        {value.syncedAt && " 同步于 " + date(value.syncedAt) + "（北京时间）"}
      </div>
      <Dates items={value.freshness || []} />
      {!!value.works?.length && <p>本轮收到 {value.works.length} 部作品资料，其中 {value.works.filter(w => w.summary).length} 部有故事摘要。每条创意的借鉴情况见下方选题卡。</p>}
      {value.works?.some(w => w.outcomes.length > 0) && (
        <div className="small muted">
          <strong>单片表现（0–100 分）</strong>　平台分反映同账号、同一观察期内的相对表现。首日、第七日和累计分开看，不从权重推断受众地域或观看深度。
          综合分只覆盖有数据的平台。缺少同组对照时，50 分也不能说明优劣。
        </div>
      )}
      {value.schema_version !== "weights-1" && <div className="muted">历史研究未记录准确的单片权重，原借鉴依据未知。</div>}
      {!value.directions?.length && (
        <p>{value.works?.length ? "本轮可参考各平台的作品结论，暂无方向权重。" : "本轮暂无方向建议，可自由探索。"}</p>
      )}
      {!!value.directions?.length && <div className="small muted">
        <strong>创意方向权重（−1 到 +1）</strong>　正值偏向第一类，负值偏向第二类，0 表示中性。单片高分不能证明某种故事更受欢迎。
      </div>}
      {value.directions?.map((g, i) => (
        <div className="sp-group" key={i}>
          <strong>
            {title(g.scope)} · {g.series} · {g.purpose === "regular" ? "日常作品" : g.purpose} · {g.form} · {g.band_start_sec} 秒档 ·{" "}
            {windowName(g.window)}
          </strong>
          <p>{g.labels.join(" / ")}</p>
          {directionLabel(g)}
        </div>
      ))}
      {!!value.works?.length && (
        <details>
          <summary>作品结论（{value.works.length} 部）</summary>
          {value.works.map((w) => (
            <details key={w.work_uid}>
              <summary>{name(w.work_uid)}</summary>
              {w.title && !w.summary && <p className="small muted">仅有标题，无法据此判断情节。</p>}
              {w.summary && <p>{w.summary}</p>}{w.outcomes.map((o,i)=><Score key={i} result={o}/>)}
            </details>
          ))}
        </details>
      )}
    </details>
  );
}

export function PublishedReminder() {
  const hint = "本作品曾收到运营反馈，重复发布前请留意";
  return <span tabIndex={0} className="tag blue sp-reminder" aria-label={`已发布。${hint}`} data-hint={hint}>已发布</span>;
}

function History({ path }: { path: string }) {
  const [mapping, setMapping] = useState<Record<string,unknown>>({});
  const [preview, setPreview] = useState<any>();
  const action = useAction();
  return (
    <details>
      <summary>一次性核对历史作品</summary>
      <p>普通作品选择精简 JSON，拉片选择导演端专用 CSV。预览不写入，确认后才追加。</p>
      <input
        type="file"
        accept=".json,.csv"
        disabled={action.busy}
        onChange={(e) => {
          const file = e.target.files?.[0];
          setPreview(null);
          if (file)
            void action.run(async () => {
              const mapping = /\.csv$/i.test(file.name) ? {remakeCsv:await file.text()} : {mapping:JSON.parse(await file.text())};
              setMapping(mapping);
              setPreview(await socialApi("POST", path + "/history", mapping));
            });
        }}
      />
      {preview && (
        <div>
          {Object.entries({ sp_work: "作品", sp_edition: "版本" }).map(([key, label]) => {
            const count = preview.counts[key];
            return (
              count && (
                <p key={key}>
                  {label} {count.total} · 已有 {count.existing} · 待新增 {count.new}
                </p>
              )
            );
          })}
          {preview.details?.map((d:any)=><p key={d.code}>{d.code} · {d.relation} · {d.existing?"已关联":"新增关联"} · 新增版本 {d.added}</p>)}
          {preview.conflicts.map((s: string, i: number) => (
            <p key={i} className="error">
              {s}
            </p>
          ))}
          {preview.inserted > 0 ? (
            <p>已追加 {preview.inserted} 条记录</p>
          ) : (
            !preview.conflicts.length &&
            Object.values(preview.counts).some((c: any) => c.new > 0) && (
              <button
                className="btn"
                disabled={action.busy}
                onClick={() =>
                  action.run(async () => {
                    setPreview(await socialApi("POST",path+"/history",{...mapping,applyFingerprint:preview.fingerprint}));
                    window.dispatchEvent(new CustomEvent("sp-received",{detail:path.slice("projects/".length)}));
                    window.dispatchEvent(new Event("sp-binding"));
                  })
                }
              >
                确认追加本机历史关联
              </button>
            )
          )}
        </div>
      )}
      <ErrorLine error={action.error} />
    </details>
  );
}

export function FeedbackPanel({ pid }: { pid: string }) {
  const path = "projects/" + pid;
  const [data, setData] = useState<any>();
  const [token, setToken] = useState("");
  const [open, setOpen] = useState(false);
  const action = useAction();
  const reload = useCallback(async () => {
    const v = await socialApi("GET", path);
    setData(v);
  }, [path]);
  useEffect(() => {
    const refresh = () => {
      if (!document.hidden) void reload().catch(() => {});
    };
    refresh();
    document.addEventListener("visibilitychange", refresh);
    window.addEventListener("focus", refresh);
    window.addEventListener("sp-binding", refresh);
    return () => {
      document.removeEventListener("visibilitychange", refresh);
      window.removeEventListener("focus", refresh);
      window.removeEventListener("sp-binding", refresh);
    };
  }, [reload]);
  usePoll(!!data?.job?.busy, reload, 1000);
  useEffect(()=>{
    if(data?.syncedAt) window.dispatchEvent(new CustomEvent("sp-received",{detail:pid}));
  },[pid,data?.syncedAt]);
  if (!data?.enabled) return null;
  const post = (name: string, body?: unknown) =>
    action.run(async () => {
      await socialApi("POST", path + "/" + name, body);
      if (name === "bind") window.dispatchEvent(new Event("sp-binding"));
      setToken("");
      await reload();
    });
  const job = data.job || {};
  const freshness: Freshness[] = data.freshness || [];
  const delayedItems = freshness.filter((item) => item.delayed);
  const statusText = !data.bound
    ? "可在交片时直接绑定并导出"
    : !data.authorized
      ? "尚未配置读取授权"
      : data.remind
        ? "今天尚未完成检查"
        : data.version
          ? "可在选题研究中查看"
          : "尚无反馈";
  const statusTone = !data.bound
    ? ""
    : !data.authorized || data.remind
      ? "amber"
      : data.version
        ? "green"
        : "";
  const hasNotice =
    data.bound &&
    (data.withdrawn ||
      data.latest?.status === "not_ready" ||
      (data.latest?.version != null && data.latest.version !== data.version && !data.withdrawn) ||
      delayedItems.length > 0);
  return (
    <section className="sp-bar" aria-label="运营反馈">
      <div className="sp-bar-main">
        <div className="sp-bar-info">
          <strong className="sp-bar-title">运营反馈</strong>
          <span className={`tag ${statusTone}`.trim()}>{statusText}</span>
          {data.bound && data.version != null && (
            <span className="sp-bar-meta">可用建议第 {data.version} 版</span>
          )}
          {data.bound && data.checkedAt && (
            <span className="sp-bar-meta muted">最近检查 {date(data.checkedAt)}</span>
          )}
          {job.message && (
            <span role="status" className={job.failed ? "error" : "tag blue"}>
              {job.message}
            </span>
          )}
        </div>
        <div className="sp-bar-actions">
          {!data.bound ? (
            <button className="btn" disabled={action.busy} onClick={() => post("bind")}>
              绑定 PUGGY ROOM
            </button>
          ) : (
            <>
              <button
                type="button"
                className={`btn ghost sp-bar-toggle${open ? " is-open" : ""}`}
                aria-expanded={open}
                onClick={() => setOpen((v) => !v)}
              >
                <span>读取授权与历史关联</span>
                <ChevronDown size={14} aria-hidden="true" />
              </button>
              {data.remind && data.authorized && !job.busy && (
                <button className="btn ghost" onClick={() => post("later")}>
                  稍后
                </button>
              )}
              {data.authorized && (
                <button
                  className={`btn sp-sync-btn${data.remind && !job.busy ? " is-remind" : ""}`}
                  disabled={action.busy || job.busy}
                  onClick={() => post("sync")}
                >
                  <RefreshCw size={14} className={job.busy ? "sp-spin" : undefined} aria-hidden="true" />
                  <span>{job.busy ? "同步中" : job.failed ? "重试" : "同步运营反馈"}</span>
                </button>
              )}
            </>
          )}
        </div>
      </div>
      {hasNotice && (
        <div className="sp-bar-notices">
          {data.withdrawn && <div role="status" className="sp-notice">旧建议已失效，新研究暂不使用。</div>}
          {data.latest?.status === "not_ready" && (
            <div role="status" className="sp-notice">发布端尚未准备好新版。</div>
          )}
          {data.latest?.version != null && data.latest.version !== data.version && !data.withdrawn && (
            <div role="status" className="sp-notice">
              第 {data.latest.version} 版尚未同步完成，
              {data.version ? "本机仍使用第 " + data.version + " 版" : "暂无可用建议"}。
            </div>
          )}
          {delayedItems.length > 0 && <Dates items={delayedItems} />}
        </div>
      )}
      {data.bound && open && (
        <div className="sp-bar-drawer">
          <div className="sp-drawer-meta">
            <span className="small muted">
              {data.checkedAt ? "最近检查 " + date(data.checkedAt) + "（北京时间）" : "尚未检查"}
              {data.version && ` · ${data.workCount} 部作品 · ${data.pendingCount} 部待关联 · 规则 ${data.ruleVersion}`}
              {" · 一次同步整个项目，选题研究直接使用本地结果。"}
            </span>
            {freshness.length > 0 && (
              <div className="sp-freshness-list">
                <Dates items={freshness} />
              </div>
            )}
          </div>
          <div className="sp-drawer-section">
            <p className="small muted">
              从{" "}
              <a href={site} target="_blank" rel="noreferrer">
                SocialPublisher 运营反馈
              </a>{" "}
              复制本项目的 V2 只读授权。同步只下载已生成的选题建议。
            </p>
            <div className="row">
              <input
                type="password"
                autoComplete="off"
                aria-label="项目只读授权"
                placeholder="粘贴 V2 只读授权"
                value={token}
                onChange={(e) => setToken(e.target.value)}
              />
              <button
                className="btn"
                disabled={!token.trim() || action.busy || job.busy}
                onClick={() => post("authorize", { token })}
              >
                {data.authorized ? "更新授权" : "保存授权"}
              </button>
            </div>
          </div>
          <div className="sp-drawer-history">
            <History path={path} />
          </div>
        </div>
      )}
      <ErrorLine error={action.error} />
    </section>
  );
}

function downloadUrl(pkg: { manifest: { delivery_uid: string }; name: string }) {
  return "/api/social/download/" + pkg.manifest.delivery_uid + "?name=" + encodeURIComponent(pkg.name || "");
}

type ExportProject = { projectId: string; name: string; bound: boolean };
export function useExportProject(mode: string, key: string) {
  const path = key ? "enabled/" + mode + "/" + key : "";
  const [info, setInfo] = useState<{ path: string; project?: ExportProject; failed?: boolean }>();
  useEffect(() => {
    if (!path) return;
    let active = true;
    function refresh() {
      void socialApi("GET", path)
        .then((x) => {
          if (active)
            setInfo({
              path,
              project: x.enabled ? x : undefined,
              failed: !("bound" in x) && x.enabled !== false,
            });
        })
        .catch(() => {
          if (active) setInfo({ path, failed: true });
        });
    }
    refresh();
    window.addEventListener("sp-binding", refresh);
    return () => {
      active = false;
      window.removeEventListener("sp-binding", refresh);
    };
  }, [path]);
  return info?.path === path ? info : undefined;
}

export function ExportPackage({
  mode,
  source,
  selected,
  project,
  at,
  label,
}: {
  mode: string;
  source: string;
  selected: string;
  project: ExportProject;
  at?: number;
  label?: string;
}) {
  const [open, setOpen] = useState(false);
  const [result, setResult] = useState<any>();
  const [cover, setCover] = useState<File>();
  const coverInput = useRef<HTMLInputElement>(null);
  const [kind, setKind] = useState("reel");
  const action = useAction();
  return (
    <>
      <button
        className="btn primary sp-export-button"
        onClick={() => {
          setOpen(true);
          setCover(undefined);
          setResult(null);
          action.clear();
        }}
      >
        <PackageOpen size={16} aria-hidden="true" />
        {label || "导出发布包"}
      </button>
      {open && (
        <Modal
          width={570}
          onClose={() => {
            if (!action.busy) setOpen(false);
          }}
        >
          <div className="sp-export">
            <h2>{result ? "ZIP 发布包已生成" : "导出发布包"}</h2>
            {!result ? (
              <>
                <p>
                  {mode === "remake" ? "上次渲染成片" : mode === "director" ? "导演手动上传的整片及上传时绑定的文案" : "已选中的正式交片"}
                  {at ? " · " + date(new Date(at * 1000).toISOString()) : ""}。确认后将下载 ZIP 文件，不会发帖。
                </p>
                {!project.bound && (
                  <div className="sp-group">
                    <strong>首次导出 · 绑定发布项目</strong>
                    <p>
                      将本机「{project.name}」绑定到 SocialPublisher 的 PUGGY
                      ROOM。仅需绑定一次，无需配置运营反馈授权。
                    </p>
                  </div>
                )}
                <label>
                  Facebook 视频类型　
                  <select disabled={action.busy} value={kind} onChange={(e) => setKind(e.target.value)}>
                    <option value="reel">Reel</option>
                    <option value="video">普通视频</option>
                  </select>
                </label>
                <label>
                  通用封面（可选）　
                  <input
                    type="file"
                    ref={coverInput}
                    disabled={action.busy}
                    accept="image/png,image/webp,image/jpeg"
                    onChange={(e) => {
                      action.clear();
                      setCover(e.target.files?.[0]);
                    }}
                  />
                </label>
                <div className="row">
                  <small className="muted">静态 JPG、PNG、WebP，最大 20 MiB、4000 万像素</small>
                  {cover && (
                    <button
                      className="btn ghost"
                      disabled={action.busy}
                      onClick={() => {
                        if (coverInput.current) coverInput.current.value = "";
                        setCover(undefined);
                        action.clear();
                      }}
                    >
                      移除封面
                    </button>
                  )}
                </div>
                <button
                  className="btn primary"
                  disabled={action.busy}
                  onClick={() =>
                    action.run(async () => {
                      const form = new FormData();
                      for (const [k, v] of Object.entries({ mode, key: source, selected, kind }))
                        form.append(k, v);
                      if (!project.bound) form.append("bindProject", project.projectId);
                      if (cover) form.append("cover", cover);
                      const pkg = await socialApi("POST", "export", undefined, form);
                      setResult(pkg);
                      const link = document.createElement("a");
                      link.href = downloadUrl(pkg);
                      link.download = pkg.filename;
                      link.click();
                      if (!project.bound) window.dispatchEvent(new Event("sp-binding"));
                    })
                  }
                >
                  {action.busy ? "正在打包…" : project.bound ? "下载 ZIP 发布包" : "绑定并下载 ZIP"}
                </button>
              </>
            ) : (
              <>
                <strong>
                  {result.name} · {date(new Date(result.at * 1000).toISOString())} · {result.seconds} 秒
                </strong>
                <p>
                  {result.label} · {result.manifest.covers.common ? "已附封面" : "未附封面"} · AI 披露开启
                </p>
                {result.warnings.map((s: string) => (
                  <p key={s}>{s}</p>
                ))}
                <code>{result.filename}</code>
                <p>已请求浏览器下载。如果没有自动开始，请点击「重新下载」。</p>
                <p>先解压 ZIP，再在发布页选择「导入发布包」，选中解压后的文件夹。</p>
                <div className="row">
                  <a className="btn" href={downloadUrl(result)} download={result.filename}>
                    <Download size={15} />
                    重新下载
                  </a>
                  <a className="btn primary" href={site} target="_blank" rel="noreferrer">
                    打开发布页
                  </a>
                </div>
              </>
            )}
            <ErrorLine error={action.error} />
            <button className="btn ghost" disabled={action.busy} onClick={() => setOpen(false)}>
              {result ? "关闭" : "取消"}
            </button>
          </div>
        </Modal>
      )}
    </>
  );
}
