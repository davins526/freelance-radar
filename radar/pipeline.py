"""Independent durable job execution. No network or AI work inside the HH importer."""
from __future__ import annotations
import os
import json
from hashlib import sha256
from radar.ai import CloudAnalyzer, cloud_configuration, PLUSVIBE, PLUSVIBE_PAID_MODEL
from radar.hh import HHClient, HHError
from radar import crm
from radar.sources import telegram_lead
from radar import qualification as jev, dossier
from radar.settings import cloud_allowed, flag
from radar.transport import ProviderError


def cached(store, lead, stage, model, version, state, call):
    key = sha256(json.dumps([model, version, state], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    result = store.cached_result(stage, key)
    if result is None:
        delay = store.model_cooldown(stage)
        if delay:
            raise ProviderError('Провайдер на паузе после отказа', delay=delay, transient=True)
        if not store.reserve_model_call(stage):
            raise ProviderError('Дневной лимит фоновых вызовов модели исчерпан')
        try:
            result = call()
        except ProviderError as error:
            if error.status in (401,402,429) or 'decisions_upstream_refused' in str(error):
                minimum = 60 if error.status == 429 else 300
                delay = store.model_cooldown(stage, max(error.delay or 0, minimum))
                if error.transient:
                    error.delay = max(error.delay or 0, delay)
            raise
        store.cache_result(stage, key, model, version, lead['id'], result)
    return result


def qualify(store, lead, factory):
    if reason := jev.rule_rejection(lead):
        return {'route':'REJECT', 'reason':reason, 'analyze':False}
    _, key = cloud_configuration()
    if factory or (cloud_allowed(lead) and flag('RADAR_JEV_ENABLED')):
        model = os.getenv('RADAR_JEV_MODEL') or jev.MODEL
        try:
            result = cached(store, lead, 'qualify', model, jev.VERSION, jev.state_for(lead),
                            lambda: (factory() if factory else jev.JevClient(key, model=model)).classify(lead))
        except ProviderError as error:
            if error.status not in (400,401,402):
                raise
            if flag('RADAR_DEEP_REVIEW') and cloud_allowed(lead) and lead['score'] >= 60 and error.status != 402:
                return {'route':'REVIEW','reason':str(error),'analyze':True}
            raise
        route, reason = jev.route(result['value'], excerpt=lead['description_excerpt'])
        return {**result, 'route':route, 'reason':reason, 'analyze':route == 'KEEP' or route == 'REVIEW' and flag('RADAR_DEEP_REVIEW')}
    return {'route':'REVIEW', 'reason':'Jev выключен или источник не разрешён для облачного анализа',
            'analyze':cloud_allowed(lead) and flag('RADAR_DEEP_REVIEW') and lead['score'] >= 60}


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


def process_one(store, ai_factory=None, hh_factory=None, jev_factory=None):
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
        use_cloud = not telegram_lead(lead) and bool(cloud_configuration()[1]) and (
            not flag('RADAR_MVP_ENABLED') or cloud_allowed(lead))
        if job['stage']=='qualify':
            result = qualify(store, lead, jev_factory)
        elif job['stage']=='deep':
            if not ai_factory and not cloud_allowed(lead):
                raise ProviderError('DeepSeek: передача с этого источника не разрешена')
            _, key = cloud_configuration()
            model = os.getenv('RADAR_DEEP_MODEL') or PLUSVIBE_PAID_MODEL
            def invoke():
                ai = ai_factory() if ai_factory else CloudAnalyzer(key, model=model, provider=PLUSVIBE)
                return {**dossier.analyze(ai, lead), 'model': model}
            result = cached(store, lead, 'deep', model, dossier.VERSION, dossier.state_for(lead), invoke)
            result = {**result, 'enrich': lead['source']=='hh' and bool(lead['employer_id'])}
        elif job['stage']=='classify':
            if flag('RADAR_MVP_ENABLED') and not cloud_allowed(lead):
                raise ProviderError('Источник не разрешён для облачного анализа')
            ai = ai_factory() if ai_factory else CloudAnalyzer.from_environment('analysis')
            result = ai.classify(lead)
        elif job['stage']=='analyze':
            if ai_factory or use_cloud:
                ai = ai_factory() if ai_factory else CloudAnalyzer.from_environment('analysis')
                analysis=ai.analyze(lead)
                model=getattr(ai,'model','test-ai')
            else:
                analysis=local_analysis(lead)
                model='local-rules'
            analysis.pop('draft_reply',None)  # Draft stage occurs after enrichment.
            result={'analysis':analysis,'model':model}
        elif job['stage']=='enrich':
            # Source-backed enrichment only. Never invent INN/revenue.
            result={'skip_details':{'reason':'Нет доступного подтверждённого источника'}}
            if lead.get('source')=='hh' and lead.get('employer_id') and (hh_factory or os.getenv('HH_ACCESS_TOKEN') or (os.getenv('HH_CLIENT_ID') and os.getenv('HH_CLIENT_SECRET'))):
                try:
                    result['employer']=store.cached_employer(lead['organization_id'])
                    if result['employer'] is None:
                        client=hh_factory() if hh_factory else HHClient.from_environment()
                        result['employer']=client.get_employer(lead['employer_id'])
                    else:
                        result = {'skip_details':{'reason':'Использованы ранее полученные сведения HH'}}
                except HHError as err:
                    if err.status not in (401,403,404):
                        raise
                    result['skip_details']={'reason':'Карточка работодателя недоступна в HH','http_status':err.status}
        elif job['stage']=='draft':
            org=store.organization(lead.get('organization_id')) or {}
            if ai_factory or use_cloud:
                ai = ai_factory() if ai_factory else CloudAnalyzer.from_environment('consult')
                draft=ai.draft(lead,org,lead.get('ai_analysis') or {})
                model=getattr(ai,'model','test-ai')
            else:
                draft=lead.get('reply') or ''
                model='local-rules'
            result={'draft':draft,'model':model}
        else:
            raise ValueError('Неизвестный этап')
        outcome['status']=store.finish_job(job,True,result=result)
    except Exception as exc:
        delay = None
        if isinstance(exc, ProviderError) and exc.transient:
            delay = max(exc.delay or 0, min(900, 10 * 2 ** min(job['attempts'], 6)))
        error = str(exc) if isinstance(exc, (ProviderError, HHError)) else f'Внутренняя ошибка этапа: {type(exc).__name__}'
        outcome['status']=store.finish_job(job,False,error,retry_delay=delay)
        if outcome['status']=='failed':
            outcome['error']=error[:250]
    return outcome


def process_batch(store, limit=15, **kwargs):
    output=[]
    for _ in range(min(100,max(1,int(limit)))):
        outcome=process_one(store,**kwargs)
        if outcome is None:break
        output.append(outcome)
    return output
