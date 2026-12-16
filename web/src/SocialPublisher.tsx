import { useCallback, useEffect, useRef, useState } from "react";
import { Download, RefreshCw, PackageOpen } from "lucide-react";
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
  outcomes: { scope: string; window: string; summary: string }[];
};
type Direction = {
  scope: string;
  series: string;
  purpose: string;
  form: string;
  band_start_sec: number;
  window: string;
  labels: string[];
  counts: number[];
  state: "insufficient" | "neutral" | "signal";
  weight: number | null;
  example_work_uids: string[];
  counter_work_uid: string | null;
};
type Reference = {
  ref_uid: string;
  scope?: string;
  platform?: string;
  url?: string;
  reason: string;
  avoid: string;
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
  references?: Reference[];
  groups?: {
    platform: string;
    status: string;
    examples: string[][];
    counter?: string;
    weight?: number | null;
    samples: number[];
  }[];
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
  sources: {group: "works" | "directions" | "references"; index: number}[];
};

function hasWorkScores(value: Evidence) {
  return value.rule_version?.split("+").includes("work-percentiles-v1");
}

function directionLabel(g: Direction) {
  if (g.state === "insufficient" || g.weight == null) return "资料不足";
  if (g.state === "neutral") return "中性（0）";
  return `倾向${g.labels[g.weight > 0 ? 0 : 1]}（${g.weight}）`;
}

function WorkOutcomes({ work, value }: { work: Work; value: Evidence }) {
  return <>
    {work.summary && <p>{work.summary}</p>}
    {!work.outcomes.length && <p>本轮仅列为示例或反例，暂无单片结论。</p>}
    {!!work.outcomes.length && hasWorkScores(value) && <strong>单片表现 · 百分制</strong>}
    {work.outcomes.map((o, i) => (
      <p key={i}>{title(o.scope)} · {windowName(o.window)} · {o.summary}</p>
    ))}
  </>;
}

export function CreativeFeedback({ value, use }: { value?: Evidence; use?: FeedbackUse }) {
  if (value?.schema_version !== "2.0" || value.version == null ||
      !(value.works?.length || value.directions?.length || value.references?.length)) return null;
  if (!use) return <><h4>运营反馈</h4><p>本轮有反馈，未记录这条创意是否借鉴。</p></>;
  return <>
    <h4>运营反馈 · {use.sources.length ? "本题借鉴了什么" : "本题未采用"}</h4>
    <p>{use.reason}</p>
    {use.sources.map(({group, index}) => {
      const key = group + index;
      if (group === "works") {
        const work = value.works?.[index];
        return work && <details key={key}>
          <summary>{work.code || work.title || `作品 ${index + 1}（未关联故事）`} · 查看原始依据</summary>
          <WorkOutcomes work={work} value={value}/>
        </details>;
      }
      if (group === "directions") {
        const direction = value.directions?.[index];
        return direction && <p key={key}>方向权重 · {title(direction.scope)} · {windowName(direction.window)} · {direction.labels.join(" / ")} · {directionLabel(direction)}</p>;
      }
      const ref = value.references?.[index];
      return ref && <p key={key}>外部参考 · {title(ref.scope || ref.platform || "")} · {ref.reason}</p>;
    })}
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
      {hasWorkScores(value) && value.works?.some(w => w.outcomes.length > 0) && (
        <div className="small muted">
          <strong>单片表现（0–100 分）</strong>　平台分反映同账号、同一观察期内的相对表现。首日、第七日和累计分开看，只有播放数据时无法判断观看深度。
          综合分只覆盖有数据的平台。缺少同组对照时，50 分也不能说明优劣。
        </div>
      )}
      {value.schema_version !== "2.0" && <div className="muted">历史研究依据，保留当时的创意参考。</div>}
      {value.groups?.map((g, i) => (
        <div className="sp-group" key={i}>
          {title(g.platform)} · {g.status} · {g.samples.join(" / ")} 部 · {g.examples.flat().join("、")}
          {g.weight != null && " · 当时权重 " + g.weight}
          {g.counter && " · 反例 " + g.counter}
        </div>
      ))}
      {!value.groups?.length && !value.directions?.length && (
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
          <p>{g.labels.map((label, j) => label + " " + g.counts[j] + " 部").join(" · ")}</p>
          {directionLabel(g)}
          {g.example_work_uids.length > 0 && <p>示例 · {g.example_work_uids.map(name).join("、")}</p>}
          {g.counter_work_uid && <p>反例 · {name(g.counter_work_uid)}</p>}
        </div>
      ))}
      {!!value.works?.length && (
        <details>
          <summary>作品结论（{value.works.length} 部）</summary>
          {value.works.map((w) => (
            <details key={w.work_uid}>
              <summary>{name(w.work_uid)}</summary>
              <WorkOutcomes work={w} value={value}/>
            </details>
          ))}
        </details>
      )}
      {value.references?.map((r) => (
        <p key={r.ref_uid}>
          {r.url && /^https?:\/\//.test(r.url) ? (
            <a href={r.url} target="_blank" rel="noreferrer">
              外部参考
            </a>
          ) : (
            "外部参考"
          )}{" "}
          · {(r.scope || r.platform) && title(r.scope || r.platform || "") + " · "}{r.reason}
          {r.avoid && " · 避免" + r.avoid}
        </p>
      ))}
    </details>
  );
}

function History({ path }: { path: string }) {
  const [mapping, setMapping] = useState<unknown>();
  const [preview, setPreview] = useState<any>();
  const action = useAction();
  return (
    <details>
      <summary>一次性核对历史作品</summary>
      <p>选择只含作品和成片版本的精简映射。预览不写入，确认后才追加。</p>
      <input
        type="file"
        accept=".json"
        disabled={action.busy}
        onChange={(e) => {
          const file = e.target.files?.[0];
          setPreview(null);
          if (file)
            void action.run(async () => {
              const mapping = JSON.parse(await file.text());
              setMapping(mapping);
              setPreview(await socialApi("POST", path + "/history", { mapping }));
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
                  action.run(async () =>
                    setPreview(
                      await socialApi("POST", path + "/history", {
                        mapping,
                        applyFingerprint: preview.fingerprint,
                      }),
                    ),
                  )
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
  if (!data?.enabled) return null;
  const post = (name: string, body?: unknown) =>
    action.run(async () => {
      await socialApi("POST", path + "/" + name, body);
      if (name === "bind") window.dispatchEvent(new Event("sp-binding"));
      setToken("");
      await reload();
    });
  const job = data.job || {};
  return (
    <section className="sp-panel" aria-label="运营反馈">
      <div className="spread">
        <div className="row">
          <strong>运营反馈</strong>
          <span className="small muted">
            {!data.bound
              ? "可在交片时直接绑定并导出"
              : !data.authorized
                ? "尚未配置读取授权"
                : data.remind
                  ? "今天尚未完成检查"
                  : data.version
                    ? "可在选题研究中查看"
                    : "尚无反馈"}
          </span>
        </div>
        <div className="row">
          {!data.bound ? (
            <button className="btn" disabled={action.busy} onClick={() => post("bind")}>
              绑定 PUGGY ROOM
            </button>
          ) : (
            <>
              {data.remind && data.authorized && !job.busy && (
                <button className="btn ghost" onClick={() => post("later")}>
                  稍后
                </button>
              )}
              {data.authorized && (
                <button className="btn" disabled={action.busy || job.busy} onClick={() => post("sync")}>
                  <RefreshCw size={14} />
                  {job.busy ? "同步中" : job.failed ? "重试" : "同步运营反馈"}
                </button>
              )}
            </>
          )}
        </div>
      </div>
      {data.bound && (
        <>
          <div className="small muted">
            {data.checkedAt ? "最近检查 " + date(data.checkedAt) + "（北京时间）" : "尚未检查"}
            {data.version && " · 可用建议第 " + data.version + " 版"}
          </div>
          <div className="small muted">一次同步整个项目，选题研究直接使用本地结果。</div>
          {data.withdrawn && <div role="status">旧建议已失效，新研究暂不使用。</div>}
          {data.latest?.status === "not_ready" && <div role="status">发布端尚未准备好新版。</div>}
          {data.latest?.version != null && data.latest.version !== data.version && !data.withdrawn && (
            <div role="status">
              第 {data.latest.version} 版尚未同步完成，
              {data.version ? "本机仍使用第 " + data.version + " 版" : "暂无可用建议"}。
            </div>
          )}
          <Dates items={data.freshness || []} />
          {job.message && (
            <div role="status" className={job.failed ? "error" : "small"}>
              {job.message}
            </div>
          )}
          <details>
            <summary>读取授权与历史关联</summary>
            <p>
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
            <History path={path} />
          </details>
        </>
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
