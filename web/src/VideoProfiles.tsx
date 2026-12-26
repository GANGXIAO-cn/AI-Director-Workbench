import {useEffect, useState} from "react";
import {cmd} from "./api";
import {ErrorLine, useAction, useQuery} from "./ui";

type Selection = {musicChannel?:string; videoChannel?:string; videoProfileId?:string; skipVideoGeneration?:boolean};
export type Profile = Record<string,any>;
export type Templates = {profiles:Profile[];formatLimits:Record<string,Record<string,number>>};
type Catalog = Templates & {musicDefault?:string; channels:Profile[]; defaultId:string};
// Project tabs stay mounted when the director opens Settings.
export function useDefaultTemplateChange(pid:string,reload:()=>Promise<void>) {
  useEffect(()=>{
    const refresh=(e:Event)=>{if((e as CustomEvent).detail===pid) void reload();};
    window.addEventListener("project-default-template-changed",refresh);
    return ()=>window.removeEventListener("project-default-template-changed",refresh);
  },[pid,reload]);
}
export const numbers = [
  ["maxSeconds","最长秒数"],["minSeconds","最短秒数"],["maxChars","正文最多字符"],
  ["maxImages","图片张数"],["maxVideos","视频段数"],["maxAudios","音频段数"],
  ["maxTotal","参考合计"],["maxVideoSeconds","参考视频总秒数"],["maxAudioSeconds","参考音频总秒数"]
];

export function SkipVideo({value,change}:{value:Selection;change:(v:Selection)=>void}) {
  return <label className="row" style={{gap:6}}><input type="checkbox" checked={!!value.skipVideoGeneration}
    onChange={e=>{
      const next = {...value,skipVideoGeneration:e.target.checked};
      if(!next.skipVideoGeneration && next.videoChannel==="none") delete next.videoChannel;
      change(next);
    }}/>不生成视频</label>;
}

type Picker = {
  music?:boolean; pid:string; value:Selection; change?:(v:Selection)=>void;
  aspectRatio?:string; frozenProfile?:Profile; onValidityChange?:(valid:boolean)=>void;
};

export function VideoProfiles({pid,value,change,aspectRatio,frozenProfile,onValidityChange,music}:Picker) {
  const query=useQuery<Catalog>("video_profiles",{project_id:pid});
  // A project tab can stay mounted while the director edits a template in Settings.
  useEffect(()=>{
    const refresh=(e:Event)=>{if((e as CustomEvent).detail===pid) void query.reload();};
    window.addEventListener("video-templates-changed",refresh);
    const musicChanged=()=>void query.reload();
    window.addEventListener("music-channel-changed",musicChanged);
    return ()=>{window.removeEventListener("video-templates-changed",refresh);window.removeEventListener("music-channel-changed",musicChanged);};
  },[pid,query.reload]);
  const {profiles:library=[],channels=[],defaultId,formatLimits={}}=query.data??{};
  const profiles=library.map(p=>frozenProfile && frozenProfile.id===p.id?frozenProfile:p);
  const cid=value.videoChannel && value.videoChannel!=="default"?value.videoChannel:(value.skipVideoGeneration?"none":defaultId);
  const channel=channels.find(c=>c.id===cid);
  const id=value.videoProfileId||"h3";
  const profile=profiles.find(p=>p.id===id);
  const manual=value.skipVideoGeneration;
  const badRatio=!!(!manual && aspectRatio && channel && !channel.aspects.includes(aspectRatio));
  useEffect(()=>{if(query.data)onValidityChange?.(!badRatio);},[query.data,badRatio,onValidityChange]);
  if(!query.data) return <span className="muted small">{query.error || "正在读取视频设置…"}</span>;
  const limits=profile?formatLimits[profile.format]??{}:{};
  const effective=(k:string)=>Math.min(profile?.[k]??Infinity,limits[k]??Infinity);
  return <div className="col" style={{gap:8,minWidth:0}}>
    <div className="row">
      <label style={{maxWidth:"100%"}}>视频提示词模板　<select style={{maxWidth:"100%"}} aria-label="视频提示词方案" disabled={!change} value={id}
        onChange={e=>change?.({...value,videoProfileId:e.target.value})}>
        {!profile&&<option value={id}>所选模板不可用</option>}
        {profiles.map(p=><option value={p.id} key={p.id}>{p.name}</option>)}
      </select></label>
      <label style={{maxWidth:"100%"}}>视频通道　<select style={{maxWidth:"100%"}} aria-label="视频通道" disabled={!change} value={cid}
        onChange={e=>change?.({...value,videoChannel:e.target.value,videoProfileId:id})}>
        {manual&&<option value="none">不使用通道</option>}
        {!channel&&cid!=="none"&&<option value={cid}>所选通道不可用</option>}
        {channels.map(c=><option value={c.id} key={c.id}>{c.name}{c.id===defaultId?" · 默认":""}{!c.enabled?" · 已停用":!c.connected?" · 未配置":""}</option>)}
      </select></label>
      {music&&!manual&&<label>独立配乐　<select aria-label="独立配乐通道" value={value.musicChannel||"default"}
          onChange={e=>change?.({...value,musicChannel:e.target.value})}>
        {!frozenProfile&&<option value="default">随默认（{query.data.musicDefault==="sound"?"GPT Sound":"Suno"}）</option>}
        <option value="suno">RunningHub · Suno</option>
        <option value="sound">Codex · GPT Sound</option>
      </select></label>}
    </div>
    {profile&&<div className="small ink2">
      {profile.format==="happywan"?"HappyWan":"H3"} · 英文描述 · 保留对白和画面原文 · {profile.grouping==="natural"?"相邻原段可自然合写":"按原拍摄段"}<br/>
      每条最多 {effective("maxSeconds")} 秒{profile.maxSeconds>effective("maxSeconds")&&"（模板填写 "+profile.maxSeconds+" 秒，按格式上限）"}
      {profile.minSeconds?" · 最短 "+profile.minSeconds+" 秒":""}
      {profile.maxChars?" · 最多 "+profile.maxChars+" 字符":""}
      {numbers.slice(3).map(([k,n])=>Number.isFinite(effective(k))&&<span key={k}> · {n} ≤ {effective(k)}</span>)}
      {" · "}{profile.soundMode==="off"?"静音":profile.soundMode==="on"?"生成声音":"声音随本集"}
      {profile.soundMode!=="off" && profile.nativeMusic!=="inherit" && (profile.nativeMusic==="on"?" · 原生配乐":" · 无原生配乐")}
    </div>}
    {manual&&<span className="small">完成 11 后可下载图文包，自行生成和剪辑。可在 13 上传整片。</span>}
    {badRatio&&<span role="alert" className="error">{channel?.name} 不支持本集画幅 {aspectRatio}。支持 {channel?.aspects.join("、")}。</span>}
  </div>;
}

export function EpisodeVideo({pid,ep,refresh}:{pid:string;ep:any;refresh:()=>Promise<void>}) {
  const [value,setValue]=useState<Selection|null>(null);
  const [valid,setValid]=useState(true);
  const act=useAction();
  if(!value)return <button className="btn" onClick={()=>setValue({musicChannel:ep.effective.musicChannel||"suno",videoChannel:ep.effective.videoChannel||"h3",videoProfileId:ep.effective.videoProfileId||"h3"})}>起草前更换视频模板或通道</button>;
  return <div className="col"><VideoProfiles music pid={pid} frozenProfile={ep.effective.videoProfile} aspectRatio={ep.effective.aspectRatio} onValidityChange={setValid}
    value={{...value,skipVideoGeneration:!!ep.effective.skipVideoGeneration}} change={({videoChannel,videoProfileId,musicChannel})=>setValue({videoChannel,videoProfileId,musicChannel})}/>
    <div className="row"><button className="btn primary" disabled={act.busy||!valid} onClick={()=>act.run(async()=>{
      await cmd("episode_spec_change",{episode_id:ep.id,key:"videoSelection",value,confirm:true});
      await refresh();setValue(null);
    })}>仅应用于本集</button><button className="btn" onClick={()=>setValue(null)}>取消</button></div><ErrorLine error={act.error}/></div>;
}
