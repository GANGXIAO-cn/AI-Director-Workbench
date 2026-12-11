import { ChatTime } from "./ui";

export type SegmentObservation = {
  id: string;
  status: "pending" | "running" | "done" | "failed" | "interrupted";
  startedAt?: number;
  finishedAt?: number;
  retries: number;
  error?: string;
  reused?: boolean;
};

export type AnalysisProgress = {
  status: "running" | "completed" | "failed" | "interrupted";
  phase: "preparing" | "recognizing" | "planning" | "binding" | "ready";
  label: string;
  completed: number;
  total: number;
  startedAt?: number;
  updatedAt: number;
  error?: string;
  segments: SegmentObservation[];
  history: { at: number; label: string }[];
};

const observationLabels = {
  pending: "等待识别", running: "正在识别", done: "已保存", failed: "识别失败", interrupted: "已中断",
};

export function ObservationState({ item }: { item: SegmentObservation }) {
  return <span className={"rm-observation " + item.status}>
    {item.reused && item.status === "done" ? "已沿用识别结果" : observationLabels[item.status]}
    {item.retries > 0 && ` · 重试 ${item.retries} 次`}
  </span>;
}

export function RemakeAnalysisProgress({ progress }: { progress: AnalysisProgress }) {
  return <section className={"rm-analysis " + progress.status} aria-label="拉片过程跟踪">
    <details>
      <summary>
        <strong>拉片进度</strong>
        <span role="status">{progress.label}</span>
        <small>最近进展 <ChatTime at={progress.updatedAt} /></small>
      </summary>
      <div className="rm-analysis-records">
        <div>
          <h3>分段识别 · 已完成 {progress.completed}/{progress.total}</h3>
          <ul>{progress.segments.map(segment => <li key={segment.id}>
            <b>{segment.id}</b><ObservationState item={segment} />
            <ChatTime at={segment.finishedAt ?? segment.startedAt} />
            {segment.error && <span className="rm-analysis-error">{segment.error}</span>}
          </li>)}</ul>
        </div>
        <div>
          <h3>过程记录</h3>
          <ol>{progress.history.map((entry, i) => <li key={i}><ChatTime at={entry.at} />{entry.label}</li>)}</ol>
        </div>
      </div>
    </details>
    {progress.error && <div className="rm-analysis-error" role="status">{progress.error}</div>}
  </section>;
}
