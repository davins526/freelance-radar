"""Independent durable job execution. No network or AI work inside the HH importer."""
from __future__ import annotations
import os
from radar.ai import OpenRouterAnalyzer, DEFAULT_MODEL
from radar.hh import HHClient, HHError
from radar import crm


def local_analysis(lead):
    return {
        'summary': (lead.get('title') or '')[:350],
        'client_needs': (lead.get('reasons') or [])[:5],
        'configuration_names': lead.get('config_names') or [],
        'configuration_kind': ({'Самописная / нетиповая (по тексту)':'Самописная',
                                'Типовая с доработками (по тексту)':'Типовая с доработками',
                                'Типовая (по тексту)':'Типовая'}.get(lead.get('config_kind'),'Неизвестно')),
        'confidence': 'низкая', 'fit': 'проверить',
        'fit_reason': 'Локальная эвристика без ИИ; требуется ручная оценка.',
        'risks': lead.get('risks') or [], 'questions': lead.get('questions') or [],
        'draft_reply': '',
    }


def process_one(store, ai_factory=None, hh_factory=None):
    """Run one queued stage. Returns None when queue is empty, otherwise stage result."""
    job=store.claim_next()
    if job is None:
        return None
    lead_id=job['lead_id']
    outcome={'id':job['id'],'stage':job['stage']}
    try:
        lead=store.get(lead_id)
        if not lead or not crm.matches_version(job['version_key'],lead):
            outcome['status']=store.finish_job(job,False)
            return outcome
        ai_key=os.getenv('OPENROUTER_API_KEY','').strip()
        if job['stage']=='analyze':
            if ai_factory:
                ai=ai_factory()
                analysis=ai.analyze(lead)
                model=getattr(ai,'model','test-ai')
            elif ai_key:
                ai=OpenRouterAnalyzer(ai_key,os.getenv('OPENROUTER_MODEL',DEFAULT_MODEL))
                analysis=ai.analyze(lead)
                model=ai.model
            else:
                analysis=local_analysis(lead)
                model='local-rules'
            analysis.pop('draft_reply',None)  # Draft stage occurs after enrichment.
            result={'analysis':analysis,'model':model}
        elif job['stage']=='enrich':
            # Source-backed enrichment only. Never invent INN/revenue.
            result={'skip_details':{'reason':'Нет доступного подтверждённого источника'}}
            if lead.get('source')=='hh' and lead.get('employer_id') and (hh_factory or os.getenv('HH_ACCESS_TOKEN') or (os.getenv('HH_CLIENT_ID') and os.getenv('HH_CLIENT_SECRET'))):
                client=hh_factory() if hh_factory else HHClient.from_environment()
                try:
                    result['employer']=client.get_employer(lead['employer_id'])
                except HHError as err:
                    if err.status not in (401,403,404):
                        raise
                    result['skip_details']={'reason':'Карточка работодателя недоступна в HH','http_status':err.status}
        elif job['stage']=='draft':
            org=store.organization(lead.get('organization_id')) or {}
            if ai_factory:
                ai=ai_factory()
                draft=ai.draft(lead,org,lead.get('ai_analysis') or {})
                model=getattr(ai,'model','test-ai')
            elif ai_key:
                ai=OpenRouterAnalyzer(ai_key,os.getenv('OPENROUTER_MODEL',DEFAULT_MODEL))
                draft=ai.draft(lead,org,lead.get('ai_analysis') or {})
                model=ai.model
            else:
                draft=lead.get('reply') or ''
                model='local-rules'
            result={'draft':draft,'model':model}
        else:
            raise ValueError('Неизвестный этап')
        outcome['status']=store.finish_job(job,True,result=result)
    except Exception as exc:
        # Error is recorded for explicit retry; never loses the lead.
        outcome['status']=store.finish_job(job,False,str(exc))
        if outcome['status']=='failed':
            outcome['error']=str(exc)[:250]
    return outcome


def process_batch(store, limit=15, **kwargs):
    output=[]
    for _ in range(min(100,max(1,int(limit)))):
        outcome=process_one(store,**kwargs)
        if outcome is None:break
        output.append(outcome)
    return output
