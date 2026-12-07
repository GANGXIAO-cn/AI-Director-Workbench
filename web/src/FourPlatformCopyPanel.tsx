import React, { useState } from "react";

export type PlatformKey = "youtube" | "facebook" | "instagram" | "tiktok";

export interface PlatformCopyItem {
  platform: string;
  title: string;
  description: string;
  hashtags: string;
  tags: string;
}

export type FourPlatformCopyMap = Record<PlatformKey, PlatformCopyItem>;

interface FourPlatformCopyPanelProps {
  platforms: FourPlatformCopyMap;
  markdown?: string;
  aspectRatio?: string;
  busy?: boolean;
  editable?: boolean;
  editing?: boolean;
  onToggleEdit?: () => void;
  onChangePlatform?: (pk: PlatformKey, field: keyof PlatformCopyItem, value: string) => void;
  onRegenerate?: () => void;
  regenerateLabel?: string;
  extraActions?: React.ReactNode;
  titleText?: string;
}

const PLATFORM_ORDER: PlatformKey[] = ["youtube", "facebook", "instagram", "tiktok"];

export function buildFourPlatformMarkdown(platforms: FourPlatformCopyMap): string {
  const blocks: string[] = [];
  for (const key of PLATFORM_ORDER) {
    const item = platforms[key];
    if (!item) continue;
    const parts = [`### ${item.platform || key}`];
    if (item.title) {
      const tLbl = key === "facebook" ? "标题（仅普通视频用，Reels 不填）" : "标题";
      parts.push(`**${tLbl}**\n\`\`\`text\n${item.title}\n\`\`\``);
    }
    if (item.description) {
      const dLbl = key === "instagram" ? "文案（Caption）" : "描述";
      parts.push(`**${dLbl}**\n\`\`\`text\n${item.description}\n\`\`\``);
    }
    if (item.hashtags) {
      const hLbl = key === "facebook" || key === "instagram" ? "话题标签（不带 #，空格分隔）" : "话题（Hashtags）";
      parts.push(`**${hLbl}**\n\`\`\`text\n${item.hashtags}\n\`\`\``);
    }
    if (item.tags) {
      const tgLbl = key === "youtube" ? "后台标签（Tags · ≤500字符）" : "关键词（Tags）";
      parts.push(`**${tgLbl}**\n\`\`\`text\n${item.tags}\n\`\`\``);
    }
    blocks.push(parts.join("\n\n"));
  }
  return blocks.join("\n\n---\n\n");
}

export function FourPlatformCopyPanel({
  platforms,
  markdown,
  aspectRatio = "9:16",
  busy = false,
  editable = false,
  editing = false,
  onToggleEdit,
  onChangePlatform,
  onRegenerate,
  regenerateLabel = "↻ 按本片剧情重写文案",
  extraActions,
  titleText = "四平台发布文案（标题 / 简介 / 话题 / Tag 分列）",
}: FourPlatformCopyPanelProps) {
  const [activePlatform, setActivePlatform] = useState<"all" | PlatformKey>("all");
  const [copiedMsg, setCopiedMsg] = useState("");

  const keys: PlatformKey[] = activePlatform === "all" ? PLATFORM_ORDER : [activePlatform];
  const allMarkdown = markdown || buildFourPlatformMarkdown(platforms);

  const copyText = (label: string, val: string) => {
    navigator.clipboard?.writeText(val).catch(() => alert("复制失败，请手动选取原文"));
    setCopiedMsg(label);
    setTimeout(() => setCopiedMsg(""), 2000);
  };

  const fieldBoxStyle: React.CSSProperties = {
    background: "#15171c",
    border: "1px solid #252830",
    borderRadius: 8,
    padding: "10px 12px",
    display: "flex",
    flexDirection: "column",
    gap: 6,
    minWidth: 0,
  };

  const textareaStyle: React.CSSProperties = {
    width: "100%",
    background: "#0b0d11",
    color: "#f8fafc",
    border: "1px solid #2f3545",
    borderRadius: 6,
    padding: "8px 10px",
    fontSize: 12.5,
    lineHeight: 1.55,
    fontFamily: "inherit",
    resize: "vertical",
  };

  return (
    <div style={{ background: "#15171c", border: "1px solid #252830", borderRadius: 12, padding: 16, display: "flex", flexDirection: "column", gap: 14, minWidth: 0, overflow: "hidden" }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
        <strong style={{ fontSize: 14 }}>{titleText}</strong>
        <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
          {copiedMsg && <span style={{ fontSize: 12, color: "#2ec785" }}>{copiedMsg}</span>}
          {editable && onToggleEdit && (
            <button type="button" className="btn" disabled={busy} onClick={onToggleEdit}>
              {editing ? "完成编辑（返回预览）" : "编辑各平台文案"}
            </button>
          )}
          {onRegenerate && (
            <button type="button" className="btn" disabled={busy} onClick={onRegenerate}>
              {regenerateLabel}
            </button>
          )}
          {extraActions}
          <button
            type="button"
            className="btn primary"
            onClick={() => copyText("已复制全部 4 平台 ✓", allMarkdown)}
          >
            复制全部 4 平台
          </button>
        </div>
      </div>

      <div style={{ display: "flex", gap: 8, flexWrap: "wrap", borderBottom: "1px solid #252830", paddingBottom: 10 }}>
        {([
          ["all", "全部 4 平台同屏"],
          ["youtube", "YouTube"],
          ["facebook", "Facebook"],
          ["instagram", "Instagram"],
          ["tiktok", "TikTok"],
        ] as const).map(([pk, lbl]) => (
          <button
            type="button"
            key={pk}
            className={activePlatform === pk ? "btn primary" : "btn"}
            style={{ padding: "6px 12px" }}
            onClick={() => setActivePlatform(pk)}
          >
            {lbl}
          </button>
        ))}
      </div>

      <div style={{
        display: "grid",
        gridTemplateColumns: activePlatform === "all" ? "repeat(2, minmax(0, 1fr))" : "minmax(0, 1fr)",
        gap: 14,
        minWidth: 0,
      }}>
        {keys.map(pk => {
          const p = platforms[pk];
          if (!p) return null;
          const fullParts = [p.title, p.description, p.hashtags, p.tags ? `Tags: ${p.tags}` : ""].filter(Boolean);
          const fullOne = fullParts.join("\n\n");
          const topicCount = p.hashtags ? p.hashtags.trim().split(/\s+/).filter(Boolean).length : 0;
          const showTitle = pk !== "instagram" && (editing || Boolean(p.title));
          const showDesc = editing || Boolean(p.description);
          const showHashtags = pk !== "youtube" && (editing || Boolean(p.hashtags));
          const showTags = (pk === "youtube" || pk === "tiktok") && (editing || Boolean(p.tags));

          return (
            <div key={pk} style={{ background: "#0e1014", border: "1px solid #2a2f3b", borderRadius: 10, padding: 12, display: "flex", flexDirection: "column", gap: 10, minWidth: 0 }}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                  <strong style={{ fontSize: 13, color: "#93c5fd" }}>{p.platform || pk}</strong>
                  {pk === "youtube" && aspectRatio === "16:9" && (
                    <span style={{ fontSize: 10, padding: "1px 6px", borderRadius: 4, background: "#2e1f4d", color: "#c4b5fd" }}>16:9 长视频 · 含时间戳</span>
                  )}
                  {pk === "instagram" && (
                    <span style={{ fontSize: 10, color: "#9ea4b2" }}>无独立标题 · 话题 ≤5</span>
                  )}
                  {pk === "facebook" && (
                    <span style={{ fontSize: 10, color: "#9ea4b2" }}>Reels 无标题 · 话题 3–5</span>
                  )}
                </div>
                <button
                  type="button"
                  className="btn"
                  style={{ fontSize: 11, padding: "3px 8px", flexShrink: 0 }}
                  onClick={() => copyText(`已复制 ${p.platform} 完整文案 ✓`, fullOne)}
                >
                  复制本平台
                </button>
              </div>

              {showTitle && (
                <div style={fieldBoxStyle}>
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                    <span style={{ fontSize: 11, color: "#93c5fd", fontWeight: 700 }}>
                      {pk === "facebook"
                        ? `标题（仅普通视频用，Reels 忽略 · ${p.title.length}/255）`
                        : pk === "youtube"
                          ? `标题（${p.title.length}/100）`
                          : `视频标题（Title · ${p.title.length}/100）`}
                    </span>
                    <button type="button" className="btn" style={{ fontSize: 11, padding: "2px 8px", flexShrink: 0 }} onClick={() => copyText(`已复制 ${p.platform} 标题 ✓`, p.title)}>复制</button>
                  </div>
                  {editing && onChangePlatform ? (
                    <input
                      style={{ ...textareaStyle, resize: "none" }}
                      value={p.title}
                      onChange={e => onChangePlatform(pk, "title", e.target.value)}
                    />
                  ) : (
                    <div style={{ fontSize: 13, fontWeight: 600, lineHeight: 1.5, color: "#f8fafc", overflowWrap: "anywhere" }}>{p.title}</div>
                  )}
                </div>
              )}

              {showDesc && (
                <div style={fieldBoxStyle}>
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                    <span style={{ fontSize: 11, color: "#93c5fd", fontWeight: 700 }}>
                      {pk === "instagram"
                        ? `文案 Caption（${p.description.length}/2200）`
                        : pk === "youtube"
                          ? `描述（已含文末 # 话题${aspectRatio === "16:9" ? "与章节时间戳" : ""}）`
                          : "描述（纯文案，不含 #）"}
                    </span>
                    <button type="button" className="btn" style={{ fontSize: 11, padding: "2px 8px", flexShrink: 0 }} onClick={() => copyText(`已复制 ${p.platform} 描述 ✓`, p.description)}>复制</button>
                  </div>
                  {editing && onChangePlatform ? (
                    <textarea
                      rows={5}
                      style={textareaStyle}
                      value={p.description}
                      onChange={e => onChangePlatform(pk, "description", e.target.value)}
                    />
                  ) : (
                    <div style={{ fontSize: 12.5, lineHeight: 1.65, color: "#e2e8f0", whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{p.description}</div>
                  )}
                </div>
              )}

              {showHashtags && (
                <div style={fieldBoxStyle}>
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                    <span style={{ fontSize: 11, color: "#93c5fd", fontWeight: 700 }}>
                      {pk === "facebook" || pk === "instagram"
                        ? `话题标签（不带 #，直接粘进 SocialPublisher · ${topicCount} 个）`
                        : `话题 Hashtags（${topicCount} 个）`}
                    </span>
                    <button type="button" className="btn" style={{ fontSize: 11, padding: "2px 8px", flexShrink: 0 }} onClick={() => copyText(`已复制 ${p.platform} 话题标签 ✓`, p.hashtags)}>复制</button>
                  </div>
                  {editing && onChangePlatform ? (
                    <input
                      style={{ ...textareaStyle, resize: "none" }}
                      value={p.hashtags}
                      onChange={e => onChangePlatform(pk, "hashtags", e.target.value)}
                    />
                  ) : (
                    <div style={{ fontSize: 12, lineHeight: 1.6, color: "#bfdbfe", overflowWrap: "anywhere" }}>{p.hashtags}</div>
                  )}
                </div>
              )}

              {showTags && (
                <div style={fieldBoxStyle}>
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                    <span style={{ fontSize: 11, color: "#2ec785", fontWeight: 700 }}>
                      {pk === "youtube" ? `后台标签 Tags（≤500 字符 · 逗号分隔）` : "关键词 Tags（逗号分隔）"}
                    </span>
                    <button type="button" className="btn" style={{ fontSize: 11, padding: "2px 8px", flexShrink: 0 }} onClick={() => copyText(`已复制 ${p.platform} Tags ✓`, p.tags)}>复制</button>
                  </div>
                  {editing && onChangePlatform ? (
                    <textarea
                      rows={2}
                      style={textareaStyle}
                      value={p.tags}
                      onChange={e => onChangePlatform(pk, "tags", e.target.value)}
                    />
                  ) : (
                    <div style={{ fontSize: 12, lineHeight: 1.65, color: "#86efac", overflowWrap: "anywhere" }}>{p.tags}</div>
                  )}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
