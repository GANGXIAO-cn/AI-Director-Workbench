import { createContext, useContext, useEffect, useLayoutEffect, useState, type ReactNode } from "react";

const sizes = [12, 13, 15, 17] as const;
type Preferences = { size: number; focusChat: boolean };
const defaults: Preferences = { size: 13, focusChat: false };
const storageKey = "director.display.v1";

function read(): Preferences {
  try {
    const saved = JSON.parse(localStorage.getItem(storageKey) || "null");
    return { size: sizes.includes(saved?.size) ? saved.size : defaults.size, focusChat: saved?.focusChat === true };
  } catch { return defaults; }
}

const Display = createContext({ ...defaults, setSize: (_size:number) => {}, setFocusChat: (_enabled:boolean) => {} });
export const useDisplay = () => useContext(Display);

export function DisplayProvider({children}:{children:ReactNode}) {
  const [prefs, setPrefs] = useState(read);
  function update(changes: Partial<Preferences>) {
    const next = {...prefs, ...changes};
    try { localStorage.setItem(storageKey, JSON.stringify(next)); } catch { /* still apply in this window */ }
    setPrefs(next);
  }
  useEffect(() => {
    const sync = (event:StorageEvent) => { if (event.key === storageKey || event.key === null) setPrefs(read()); };
    window.addEventListener("storage", sync);
    return () => window.removeEventListener("storage", sync);
  }, []);
  useLayoutEffect(() => { document.documentElement.style.fontSize = prefs.size+"px"; }, [prefs.size]);
  return <Display.Provider value={{...prefs, setFocusChat: focusChat => update({focusChat}),
    setSize: size => { if (sizes.some(s=>s===size)) update({size}); }}}>{children}</Display.Provider>;
}

export function DisplaySettings() {
  const {size, focusChat, setSize, setFocusChat} = useDisplay();
  const index = sizes.findIndex(value=>value===size);
  return <section className="set-page display-settings">
    <header className="set-header">
      <div>
        <h1>界面与快捷键</h1>
        <p className="set-subtitle">调整工作台阅读字号、默认对话布局，以及查看常用键盘快捷键。</p>
      </div>
    </header>

    <div className="set-card">
      <div className="set-card-head">
        <div>
          <h2>界面显示</h2>
          <p className="set-card-desc">偏好设置仅保存在当前浏览器，即时生效。</p>
        </div>
      </div>
      <div className="set-toggle-list">
        <div className="set-toggle-row">
          <div>
            <div className="set-toggle-title" id="font-label">界面字号</div>
            <div className="set-toggle-desc">按屏幕分辨率调整全局文字大小（默认 13 px）。</div>
          </div>
          <div className="row" role="group" aria-labelledby="font-label">
            <button className="btn" aria-label="缩小字号" disabled={index===0} onClick={()=>setSize(sizes[index-1])}>A−</button>
            <output className="set-size-out" aria-live="polite">{size} px</output>
            <button className="btn" aria-label="放大字号" disabled={index===sizes.length-1} onClick={()=>setSize(sizes[index+1])}>A+</button>
            <button className="btn ghost" disabled={size===defaults.size} onClick={()=>setSize(defaults.size)}>恢复默认</button>
          </div>
        </div>
        <label className="set-toggle-row set-toggle-check">
          <div>
            <div className="set-toggle-title">专注对话</div>
            <div className="set-toggle-desc">打开单集时默认展开导演助手，可在助手顶部随时返回成果文档。</div>
          </div>
          <input type="checkbox" checked={focusChat} onChange={e=>setFocusChat(e.target.checked)}/>
        </label>
      </div>
    </div>

    <div className="set-card">
      <div className="set-card-head">
        <div>
          <h2>快捷键</h2>
          <p className="set-card-desc">在制作工作区中常用的键盘操作。</p>
        </div>
      </div>
      <dl className="set-kv">
        <div className="set-kv-row"><dt>发送导演助手消息</dt><dd><kbd>⌘</kbd> / <kbd>Ctrl</kbd> + <kbd>Enter</kbd></dd></div>
        <div className="set-kv-row"><dt>退出专注对话</dt><dd><kbd>Esc</kbd></dd></div>
        <div className="set-kv-row"><dt>调整分栏宽度</dt><dd>聚焦分隔线后按 <kbd>←</kbd> 或 <kbd>→</kbd></dd></div>
        <div className="set-kv-row"><dt>恢复分栏宽度</dt><dd>聚焦分隔线后按 <kbd>Home</kbd>，或双击分隔线</dd></div>
      </dl>
    </div>
  </section>;
}
