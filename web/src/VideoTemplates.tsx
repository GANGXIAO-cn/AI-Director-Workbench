import {useRef, useState} from "react";
import {Copy, Plus} from "lucide-react";
import {cmd} from "./api";
import {ErrorLine, Tag, useAction, useQuery} from "./ui";
import {numbers, type Profile, type Templates} from "./VideoProfiles";
import type {KickoffPreset} from "./Project";
import "./videoTemplates.css";

const modes=[["soundMode","输出音轨"],["ambience","环境声"],["effects","动作音效"],["voices","角色声音"],["nativeMusic","原生配乐"]];
const sections=[
  {id:"references",name:"参考素材",hint:"说明每份素材用在哪里、保留哪些特征。",suggestions:[
    ["素材用途","Describe each reference in upload order. Identify its subject, visible state and the shots where it applies."],
    ["保留与排除","Specify which details to retain and which background, movement or audio to exclude."],
  ]},
  {id:"scene",name:"本段画面",hint:"交代场景、人物位置、动作目标和结尾状态。",suggestions:[
    ["开场与收尾","Establish the opening pose and location, the visible goal and the final state."],
    ["空间与道具","Keep screen direction, spatial relationships and prop ownership clear across cuts."],
  ]},
  {id:"shots",name:"逐镜画面与声音",hint:"逐镜写明动作、运镜、切点、对白和同步音效。",suggestions:[
    ["镜头与时间","Use each approved time window, starting at zero. Describe framing, camera position and movement."],
    ["动作衔接","Show the action, its visible result and the reaction. Carry the movement or eyeline into the next shot."],
    ["对白与画面文字","Preserve the speaker, exact original line, timing, accent and visible lettering from the approved shot."],
    ["同步音效","Place each permitted effect at its visible trigger and describe its source, intensity and decay."],
  ]},
  {id:"sound",name:"全段声音",hint:"说明贯穿整段的环境声、音效和背景音乐。",suggestions:[
    ["环境与远近","When ambience is enabled, describe depth and distance. Keep the sound continuous across cuts."],
    ["对白优先","Keep approved dialogue intelligible above effects and music. Do not add unapproved voices."],
    ["原生配乐","If native music is enabled, describe its style, entry and ending against the approved action."],
  ]},
];
const builtin=(p:Profile)=>p.id==="h3"||p.id==="happywan";
const formatName=(p:Profile)=>p.format==="happywan"?"HappyWan":"H3";

function WritingSection({section,value,change,locked}:{section:typeof sections[number];value:string;change:(v:string)=>void;locked:boolean}) {
  const ref=useRef<HTMLTextAreaElement>(null);
  const insert=(line:string)=>{
    const el=ref.current!;
    const left=value.slice(0,el.selectionStart),right=value.slice(el.selectionEnd);
    const updated=left+(left&&!left.endsWith("\n")?"\n":"")+line;
    change(updated+(right&&!right.startsWith("\n")?"\n":"")+right);
    requestAnimationFrame(()=>{el.focus();el.setSelectionRange(updated.length,updated.length);});
  };
  return <div className="vt-section">
    <div className="row"><label htmlFor={"vt-"+section.id}>{section.name}</label>
      {!locked&&section.suggestions.map(([label,line])=><button key={label} type="button" className="pill" title={line}
        onClick={()=>insert(line)}><Plus size={12} aria-hidden="true"/>{label}</button>)}</div>
    <small className="vt-hint">{section.hint}</small>
    <textarea ref={ref} readOnly={locked} id={"vt-"+section.id} value={value} rows={section.id==="shots"?5:3}
      placeholder="未单独设置，按总写作要求执行" onChange={e=>change(e.target.value)}/>
  </div>;
}

export function VideoTemplates() {
  const projects=useQuery<{id:string;name:string;episodes:number}[]>("list_projects");
  const [chosen,setChosen]=useState(()=>new URLSearchParams(location.hash.split("?")[1]).get("project")||localStorage.getItem("lastProject"));
  const list=projects.data||[];
  const pid=list.find(p=>p.id===chosen)?.id??list[0]?.id??"";
  const [busy,setBusy]=useState(false);
  const [dirty,setDirty]=useState(false);
  return <section className="set-page vt-page">
    <header className="set-header"><div><h1>视频提示词模板</h1>
      <p className="set-subtitle">选中模板后可设为项目默认。新集开工时可以另选，视频通道和已开工剧集保持不变。</p>
    </div>
    {!!pid&&<label className="vt-field">项目<select aria-label="模板所属项目" disabled={busy} value={pid} onChange={e=>{
      if(dirty&&!window.confirm("当前模板尚未保存，放弃更改并切换项目？"))return;
      setDirty(false);setChosen(e.target.value);
    }}>{list.map(p=><option value={p.id} key={p.id}>{p.name}{list.some(other=>other.id!==p.id&&p.name===other.name)?" · "+p.episodes+" 集 · "+p.id.slice(0,4):""}</option>)}</select></label>}
    </header>
    {projects.error?<p className="error">{projects.error}</p>:!projects.data?<p>正在读取项目…</p>:
      <TemplateEditor key={pid} pid={pid} setBusy={setBusy} dirty={dirty} setDirty={setDirty}/>}
  </section>;
}

function TemplateEditor({pid,setBusy,dirty,setDirty}:{pid:string;setBusy:(v:boolean)=>void;dirty:boolean;setDirty:(v:boolean)=>void}) {
  const catalog=useQuery<Templates>("video_profiles",{project_id:pid,templates_only:true});
  // The kickoff preview includes preset revisions without loading every episode's frozen spec.
  const preview=useQuery<{presets:KickoffPreset[]}>(pid?"kickoff_preview":null,{project_id:pid});
  const [selected,setSelected]=useState<string|null>(null);
  const [draft,setDraft]=useState<Profile|null>(null);
  const layouts=useRef<Record<string,Profile>>({});
  const [notice,setNotice]=useState("");
  const action=useAction();
  if(!catalog.data)return <div className={catalog.error?"error":"muted"}>{catalog.error||"正在读取模板…"}</div>;
  const {profiles,formatLimits}=catalog.data;
  if(pid&&!preview.data&&!preview.error)return <p className="muted">正在读取项目默认模板…</p>;
  const preset=preview.data?.presets.find(p=>p.name==="default");
  const defaultId=preset?(preset.values.videoProfileId||"h3"):null;
  const current=profiles.find(p=>p.id===(selected??defaultId))??profiles[0];
  const edit=draft??current;
  const locked=builtin(edit)||!pid;
  const limits=formatLimits[edit.format];
  const update=(patch:Profile)=>{
    setNotice("");setDirty(true);setDraft({...edit,...patch});
  };
  const start=(p:Profile|null)=>{
    if(dirty&&!window.confirm("当前模板尚未保存，放弃更改？"))return;
    action.clear();setNotice("");setDirty(false);setDraft(null);layouts.current={};
    if(p) setSelected(p.id);
    else {
      const base=profiles.find(item=>item.id==="h3")!;
      update({...base,id:"",name:"",description:"",supplement:"",sections:{...base.sections},
        ...Object.fromEntries(numbers.map(([k])=>[k,k==="maxSeconds"?base.maxSeconds:null]))});
    }
  };
  const changeFormat=(format:string)=>{
    layouts.current[edit.format]=edit.outputTemplate;
    const original=profiles.find(p=>p.id===edit.format)!;
    const next=profiles.find(p=>p.id===format)!;
    const fields={...edit.sections};
    for(const {id} of sections){
      if(fields[id]===original.sections[id])fields[id]=next.sections[id];
    }
    update({format,outputTemplate:layouts.current[format]??next.outputTemplate,sections:fields,instructions:edit.instructions===original.instructions?next.instructions:edit.instructions,
      h3Example:edit.h3Example??next.h3Example});
  };
  const save=()=>action.run(async()=>{
    setBusy(true);
    try{
      const saved=await cmd<Profile>("save_video_profile",{project_id:pid,profile:edit});
      await catalog.reload();
      layouts.current={};setSelected(saved.id);setDraft(null);setDirty(false);setNotice("已保存「"+saved.name+"」");
      window.dispatchEvent(new CustomEvent("video-templates-changed",{detail:pid}));
    }finally{setBusy(false);}
  });
  const makeDefault=()=>action.run(async()=>{
    if(!preset||dirty||current.id===defaultId)return;
    setBusy(true);setNotice("");
    try{
      const saved=await cmd<{preset:KickoffPreset["values"];rev:number}>("update_preset",{
        project_id:pid,name:"default",expected_revision:preset.rev,values:{videoProfileId:current.id}
      });
      preview.setData(data=>data&&({...data,presets:data.presets.map(p=>p.name==="default"?
        {...p,rev:saved.rev,values:saved.preset}:p)}));
      setNotice("已将「"+current.name+"」设为项目默认");
      window.dispatchEvent(new CustomEvent("project-default-template-changed",{detail:pid}));
    }finally{setBusy(false);}
  });
  return <>
    <div className="spread vt-library"><h2>全部模板 · {profiles.length}</h2>
      <button type="button" className="btn primary" disabled={!pid||action.busy} onClick={()=>start(null)}><Plus size={15}/>新建模板</button></div>
    {!pid&&<p className="muted">当前可查看内置模板。创建项目后即可保存自定义模板。</p>}
    {preview.error&&<p className="error">{preview.error} <button className="btn" onClick={preview.reload}>重新读取项目默认模板</button></p>}
    <div className="vt-list">{profiles.map(p=><button type="button" disabled={action.busy} key={p.id} aria-pressed={p.id===edit.id}
      className="vt-item" onClick={()=>{if(p.id!==edit.id)start(p);}}>
      <span className="row"><strong>{p.name}</strong>{builtin(p)&&<Tag>内置</Tag>}{p.id===defaultId&&<Tag tone="cyan">项目默认</Tag>}</span>
      <span className="small ink2">{formatName(p)} · 最长 {p.maxSeconds} 秒 · {p.grouping==="natural"?"自然合写":"按原拍摄段"}</span>
      {p.description&&<span className="small ink2">{p.description}</span>}</button>)}</div>
    <form className="vt-form" onSubmit={e=>{e.preventDefault();if(!locked&&dirty&&!action.busy)void save();}}>
      <div className="spread vt-edit-header"><div><h2>{locked?"查看模板":edit.id?"编辑模板":"新建模板"}</h2>
        <p className="set-card-desc">{locked?"内置模板可复制后修改。":"英文描述。对白、歌词和画面文字保留原文。"}</p></div>
        <div className="row">{preset&&!dirty&&edit.id!==defaultId&&<button type="button" className="btn primary" disabled={action.busy} onClick={makeDefault}>设为默认</button>}
        {pid&&<button type="button" className="btn" disabled={action.busy} onClick={()=>{
          action.clear();update({id:"",name:edit.name+" 副本"});
        }}><Copy size={14}/>复制模板</button>}
        {dirty&&<button className="btn" type="button" disabled={action.busy} onClick={()=>start(current)}>放弃更改</button>}
        {!locked&&<button type="submit" className="btn primary" disabled={action.busy||!dirty}>保存模板</button>}</div>
      </div>
      {notice&&<div role="status" className="ok">{notice}</div>}
      <ErrorLine error={action.error}/>
      <fieldset disabled={action.busy} className="vt-fields">
        <div className="vt-grid">
          <label className="vt-field">模板名称<input aria-label="模板名称" required readOnly={locked} value={edit.name} onChange={e=>update({name:e.target.value})}/></label>
          <label className="vt-field">输出格式<select aria-label="输出格式" disabled={locked} value={edit.format} onChange={e=>changeFormat(e.target.value)}>
            <option value="h3">官方 H3</option><option value="happywan">HappyWan</option></select></label>
          <label className="vt-field">覆盖范围<select aria-label="覆盖范围" disabled={locked} value={edit.grouping} onChange={e=>update({grouping:e.target.value})}>
            <option value="original">按原拍摄段</option><option value="natural">按剧情自然合写</option></select></label>
        </div>
        <label className="vt-field">用途说明<input aria-label="用途说明" readOnly={locked} placeholder="可不填" value={edit.description??""} onChange={e=>update({description:e.target.value})}/></label>
        <div className="vt-block"><h3>时长与素材限制</h3>
          <p>每条提示词单独计算。参考数量填 0 表示禁用，留空使用当前格式的上限。</p>
          <div className="vt-grid">{numbers.map(([k,n])=><label key={k} className="vt-field">{n}
            <input aria-label={n} type="number" readOnly={locked} required={k==="maxSeconds"} min={["maxSeconds","minSeconds","maxChars"].includes(k)?1:0}
              placeholder={k==="maxSeconds"?"必填":String(limits[k]??"可不填")} value={edit[k]??""}
              onChange={e=>update({[k]:e.target.value===""?null:Number(e.target.value)})}/>
            {edit[k]!=null&&edit[k]>limits[k]&&<small>按格式上限 {limits[k]} 执行</small>}</label>)}</div>
        </div>
        <div className="vt-block"><h3>声音</h3><p>沿用本集已锁定的对白和声音权限。原生配乐只控制视频自带的背景音乐，关闭后保留对白、环境声和动作音效，不影响后期配乐。{edit.soundMode==="off"&&"静音期间保留下方选择，解除静音后恢复。"}</p>
          <div className="vt-grid">{modes.map(([k,n])=><label key={k} className="vt-field">{n}
            <select aria-label={n} disabled={locked||(edit.soundMode==="off"&&k!=="soundMode")} value={edit[k]} onChange={e=>update({[k]:e.target.value})}>
              <option value="inherit">跟随本集</option><option value="on">开启</option><option value="off">{k==="soundMode"?"静音":"关闭"}</option></select></label>)}</div>
        </div>
        {edit.outputTemplate && <div className="vt-block">
          <h3>最终输出模板</h3>
          <p>双花括号中的参数由工作台替换。角色、同框比例和画面风格英文定稿来自项目「制作基准」，无需在这里重复填写。各参数保留一次，沿用所选格式的栏目顺序。</p>
          {([
            ["body","成稿结构","references 按实际图序收录角色和素材，pair_rules 为同框比例，原图和承接图按图号连续排列。visual_style 可放在开头或故事栏。"],
            ["reference","素材引用行","保留行首的 label 和冒号。description 为角色定稿或该素材的用途说明。"],
            ["identity","固定角色行","character 为锁定的角色英文原文。可选 scope 表示出镜范围。"],
            ["frame","承接图引用行","12 按图号放入参考图列表。保留行首的 label 和冒号，可选 shots 为适用镜号。"],
            ["cue","承接镜头引用","12 补入对应镜头的承接图提示，label 为实际图号。"],
            ["shot","逐镜行","保留开头的镜号、时间和格位参数。action 包含本镜动作、必要的状态变化、镜头与声音。"]
          ] as const).map(([key,label,help])=><label key={key} className="vt-field">{label}
            <span className="small muted">{help}</span>
            <textarea className="vt-output" aria-label={label} readOnly={locked} spellCheck={false}
              rows={key==="body"?15:2} value={edit.outputTemplate[key]}
              onChange={e=>update({outputTemplate:{...edit.outputTemplate,[key]:e.target.value}})}/>
          </label>)}
        </div>}
        <div className="vt-block"><h3>给写稿模型的要求</h3><p>这里控制写什么、详略和拍法。成稿排版使用上方模板。必要变化随动作写在对应镜头，未变状态不重复。示例编号不用于本集，必需原图不可省略。{!locked&&"点击栏目旁的短语，在光标处插入英文写作要求。"}</p>
          <label className="vt-field">总写作要求<textarea aria-label="总写作要求" required rows={6} readOnly={locked} value={edit.instructions} onChange={e=>update({instructions:e.target.value})}/></label>
          {sections.map(section=><WritingSection key={section.id} section={section} locked={locked} value={edit.sections?.[section.id]??""}
            change={text=>update({sections:{...edit.sections,[section.id]:text}})}/>)}
          {edit.format==="h3"&&edit.h3Example!=null&&<details className="vt-example">
            <summary>H3 六节格式示例（仅供参考）</summary>
            <textarea aria-label="H3 六节格式示例" rows={10} readOnly={locked} value={edit.h3Example}
              onChange={e=>update({h3Example:e.target.value})}/>
          </details>}
          <label className="vt-field">补充要求（选填）<textarea aria-label="补充要求" rows={2} placeholder="有额外要求时再填写，留空不影响上面的规则。" readOnly={locked} value={edit.supplement??""} onChange={e=>update({supplement:e.target.value})}/></label>
        </div>
      </fieldset>
      {!locked&&<div className="set-card-footer"><button type="submit" className="btn primary" disabled={action.busy||!dirty}>保存全部更改</button><ErrorLine error={action.error}/></div>}
    </form>
  </>;
}
