import {useEffect,useState,useRef} from 'react';
import {cmd} from './api';
import {RoleModelSelect} from './RoleModelSelect';
import {useQuery,useAction,ErrorLine,executorStatusText} from './ui';

export const INITIAL_PLAN={create:{provider:'codex',model:null,effort:null},review:{provider:'codex',model:null,effort:null},expert:{provider:'codex',model:null,effort:null}};
export function useExecutorPlan(initial?:any) {
  const query=useQuery<any>('executor_defaults');
  const [plan,setPlan]=useState<any>(initial || INITIAL_PLAN);
  const initialized=useRef(!!initial);
  useEffect(()=>{if(query.data&&!initialized.current){initialized.current=true;setPlan(query.data);}},[query.data]);
  return {plan,setPlan,error:query.error};
}
function ConnectionStatus({provider}:{provider:string}) {
  const identity=useQuery<any>('executor_identity',{provider});
  return <small>{identity.error || executorStatusText(provider,identity.data)}</small>;
}
export function ExecutorPlanFields({plan,onChange,saveDefault=true,horizontal=false}:{plan:any;onChange:(plan:any)=>void;saveDefault?:boolean;horizontal?:boolean}) {
  const catalog=useQuery<any>('model_catalog');
  const act=useAction();const [saved,setSaved]=useState(false);
  useEffect(() => {
    const onChanged = () => { void catalog.reload(); };
    window.addEventListener("model-catalog-changed", onChanged);
    return () => window.removeEventListener("model-catalog-changed", onChanged);
  }, [catalog.reload]);
  const change=(role:string,slot:any)=>{setSaved(false);onChange({...plan,[role]:slot});};
  return <div className={horizontal ? "role-plan-wrap" : "col"}>
    <div className={horizontal ? "role-plan-grid" : "col"}>{(['create','review','expert'] as const).map(role=>{
      const slot=plan[role] || plan.create;
      const roleMeta = {
        create: {title: '起草（写稿 AI）', desc: '负责故事、剧本、分镜、提示词起草与返修'},
        review: {title: '独审（独立评审）', desc: '负责冷读复述、核对风险与提交审查意见'},
        expert: {title: '专家（裁决推进）', desc: '负责独立裁决、收窄返修范围并自动推进'},
      }[role];
      return <div key={role} className={horizontal ? "role-plan-slot" : undefined}>
        {horizontal && <div className="role-plan-slot-head"><strong>{roleMeta.title}</strong><span className="muted tiny">{roleMeta.desc}</span></div>}
        <RoleModelSelect allowOtherEfforts label={{create:'起草',review:'独审',expert:'专家'}[role]} slot={slot} catalog={catalog.data}
          onChange={value=>change(role,value)}/>
        <div className="role-plan-status"><ConnectionStatus provider={slot.provider}/></div>
      </div>;
    })}</div>
    {saveDefault&&<div className={horizontal ? "role-plan-actions" : undefined}><button className={`btn ${horizontal && !saved ? "primary" : ""}`} disabled={act.busy} onClick={()=>act.run(async()=>{await cmd('save_executor_defaults',{plan});setSaved(true);})}>{saved?'已设为默认':'设为默认'}</button></div>}
    <ErrorLine error={act.error}/>{catalog.error&&<p className="error">{catalog.error}</p>}
  </div>;
}
export function ExecutorDefaults({horizontal=false}:{horizontal?:boolean}={}) {
  const {plan,setPlan,error}=useExecutorPlan();
  return <section className={`card line ${horizontal ? "role-defaults-card" : ""}`}>
    <div className="role-defaults-head">
      <div><h2>默认分工</h2><p className="muted small">新集开工与制作对话默认使用以下角色模型配置；单集内也可以随时单独切换。</p></div>
    </div>
    <ExecutorPlanFields plan={plan} onChange={setPlan} horizontal={horizontal}/>
    {error&&<p className="error">{error}</p>}
  </section>;
}
