import { useEffect, useState } from "react";
import { KeyRound, Workflow } from "lucide-react";
import { RunningHubKeys } from "./RunningHubKeys";
import { RunningHubWorkflows } from "./RunningHubWorkflows";

type Section = "keys" | "workflows";

export function ThirdPartyPlatforms({ initialSection = "keys" }: { initialSection?: Section }) {
  const [section, setSection] = useState<Section>(initialSection);
  useEffect(() => { setSection(initialSection); }, [initialSection]);

  return (
    <section className="set-page">
      <header className="set-header">
        <div>
          <h1>第三方AI平台管理</h1>
          <p className="set-subtitle">统一管理视频、配乐等第三方 AI 算力平台的账户密钥、并发配额与在线工作流，便于后续扩展多平台调度与控制成本。</p>
        </div>
      </header>

      <div className="project-mode-tabs" style={{ marginTop: 0 }} role="tablist" aria-label="第三方 AI 平台">
        <div className="project-mode-tablist">
          <button type="button" role="tab" aria-selected={true} className="project-mode-tab active">
            <span>RunningHub</span>
            <span className="rh-status connected"><i className="rh-dot" />已接入</span>
          </button>
        </div>
        <div className="muted small project-mode-hint">支持按需扩展更多算力平台</div>
      </div>

      <div className="set-subtabs" role="tablist" aria-label="RunningHub 配置项">
        <button
          type="button"
          role="tab"
          aria-selected={section === "keys"}
          className={`set-subtab${section === "keys" ? " active" : ""}`}
          onClick={() => setSection("keys")}
        >
          <KeyRound size={14} />
          <span>API Key 与配额</span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={section === "workflows"}
          className={`set-subtab${section === "workflows" ? " active" : ""}`}
          onClick={() => setSection("workflows")}
        >
          <Workflow size={14} />
          <span>在线工作流</span>
        </button>
      </div>

      {section === "keys" ? <RunningHubKeys embedded /> : <RunningHubWorkflows editable embedded />}
    </section>
  );
}
