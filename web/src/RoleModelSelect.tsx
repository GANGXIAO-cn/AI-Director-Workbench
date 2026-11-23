import {PROVIDER_LABEL} from './ui';

type Slot = {provider:string; model:string|null; effort:string|null};
type Model = {id:string|null; label:string; efforts:(string|null)[]; enabled:boolean};
export type ModelSource = {label?:string; models:Model[]};
type Catalog = {text:Record<string,ModelSource>};

export function RoleModelSelect({label,slot,catalog,onChange,allowOtherEfforts=false}:{label:string;slot:Slot;catalog?:Catalog;onChange:(slot:Slot)=>void;allowOtherEfforts?:boolean}) {
  const sources=Object.entries(catalog?.text ?? {});
  if (sources.some(([,source])=>source.models.some(m=>m.enabled!==true))) {
    return <span role="status">请重启工作台服务，以加载「我的模型服务」已启用的型号。</span>;
  }
  const model=catalog?.text[slot.provider]?.models.find(m=>m.id===(slot.model ?? null));
  const value=model ? JSON.stringify([slot.provider,model.id]) : '';
  const listed=model?.efforts ?? [];
  const api=slot.provider.startsWith('api:');
  const useManualEfforts=api ? !listed.some(Boolean) : allowOtherEfforts;
  const efforts=useManualEfforts?[null,'low','medium','high','xhigh','max']:listed;
  return <div className="row small">
    <label>{label} <select aria-label={label+'型号'} value={value} disabled={!sources.length} onChange={e=>{
      const [provider,model]=JSON.parse(e.target.value);
      onChange({provider,model,effort:null});
    }}>
      {!value && <option value="" disabled>{!catalog?'正在读取型号…':!sources.length?'尚未启用型号':slot.model?slot.model+'（未启用）':'请选择型号'}</option>}
      {sources.map(([provider,source])=>{
        const name=source.label ?? PROVIDER_LABEL[provider] ?? provider;
        return <optgroup label={name} key={provider}>{source.models.map(m=>
          <option key={JSON.stringify(m.id)} value={JSON.stringify([provider,m.id])}>{name} · {m.label}</option>)}</optgroup>;
      })}
    </select></label>
    {model && (efforts.some(Boolean) || slot.effort) && <select aria-label={label+'推理强度'} value={slot.effort??''} onChange={e=>onChange({...slot,effort:e.target.value||null})}>
      {Array.from(new Set([...efforts,slot.effort??null])).map(e=><option key={e??''} value={e??''}>{e??'默认强度'}{Boolean(e) && !listed.includes(e)?(api?(useManualEfforts?'':'（原选择）'):'（清单未列）'):''}</option>)}
    </select>}
    {catalog && !sources.length && <a href="#/sys/settings/providers">设置可用型号</a>}
  </div>;
}
