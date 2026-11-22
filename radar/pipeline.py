"""Independent durable job execution. No network or AI work inside the HH importer."""
from __future__ import annotations
import os
import json
import time
from hashlib import sha256
from radar.ai import CloudAnalyzer, cloud_configuration, PLUSVIBE, PLUSVIBE_PAID_MODEL
from radar.hh import HHClient, HHError
from radar import crm
from radar.sources import telegram_lead
from radar import qualification as jev, dossier, classification, validation
from radar.settings import cloud_allowed, flag, daily_model_limit
from radar.transport import InvalidModelResponse, ProviderError, QuotaExceeded

# A configuration stub is not a qualification: the stage is recorded as `skipped`.
SKIPPED_REASON = 'Jev выключен или источник не разрешён для облачного анализа'


def cached(store, lead, stage, model, version, state, call):
    key = sha256(json.dumps([model, version, state], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    result = store.cached_result(stage, key)
    if result is not None:
        return {**result, 'cached': True} if isinstance(result, dict) else result
    delay = store.model_cooldown(stage)
    if delay:
        raise ProviderError('Провайдер на паузе после отказа', delay=delay, transient=True)
    call_id = store.reserve_model_call(stage, lead_id=lead.get('id'), model=model)
    if call_id is None:
        # A quota refusal is deferred, not failed: the same job runs on the next budget (D2).
        raise QuotaExceeded(f'Дневной лимит фоновых вызовов модели исчерпан '
                            f'({daily_model_limit()} за сутки): этап отложен до следующего прогона')
    started = time.monotonic()
    try:
        result = call()
    except ProviderError as error:
        store.finish_model_call(call_id, status='error', error=str(error),
                                duration_ms=round((time.monotonic() - started) * 1000))
        if error.status in (401,402,429) or 'decisions_upstream_refused' in str(error):
            minimum = 60 if error.status == 429 else 300
            delay = store.model_cooldown(stage, max(error.delay or 0, minimum))
            if error.transient:
                error.delay = max(error.delay or 0, delay)
        raise
    except Exception as error:
        store.finish_model_call(call_id, status='error', error=f'{type(error).__name__}: {error}',
                                duration_ms=round((time.monotonic() - started) * 1000))
        raise
    store.finish_model_call(call_id, status='ok', result=result,
                            duration_ms=round((time.monotonic() - started) * 1000))
    store.cache_result(stage, key, model, version, lead['id'], result)
    return result


def uncached(result):
    """Split the cache marker from the stored result (a cached answer is not a paid call)."""
    if isinstance(result, dict):
        return bool(result.get('cached')), {key: value for key, value in result.items() if key != 'cached'}
    return False, result


def qualify(store, lead, factory):
    if reason := jev.rule_rejection(lead):
        return {'route':'REJECT', 'reason':reason, 'analyze':False}
    _, key = cloud_configuration()
    if cloud_allowed(lead) and (factory or flag('RADAR_JEV_ENABLED')):
        model = os.getenv('RADAR_JEV_MODEL') or jev.MODEL
        if flag('RADAR_INTELLIGENCE_V2', True):
            return commercial_classification(store, lead, factory, key, model)
        state = jev.state_for(lead)
        cached_hit, result = uncached(cached(store, lead, 'qualify', model, jev.VERSION, state,
                        lambda: (factory() if factory else jev.JevClient(key, model=model)).classify(lead)))
        route, reason = jev.route(result['value'], excerpt=state['description_excerpt'])
        if not cached_hit:
            store.record_intelligence_run(lead_id=lead['id'], stage='qualify', model=model,
                                          prompt_version=jev.VERSION, source_hash=source_hash(lead),
                                          raw=result.get('raw'), structured=result.get('value'),
                                          usage=result.get('usage'), duration_ms=result.get('duration_ms'))
        return {**result, 'schema_version':jev.VERSION, 'route':route, 'reason':reason,
                'analyze':route == 'KEEP' or route == 'REVIEW' and flag('RADAR_DEEP_REVIEW')}
    # Not a verdict: the stage never ran. Marked so the job ends as `skipped` and a later
    # configuration change can re-queue it without `force`.
    return {'route':'REVIEW', 'reason':SKIPPED_REASON, 'analyze':False, 'skipped':True}


def commercial_classification(store, lead, factory, key, model):
    """Jev v2: nature, multi-category work types, relevance, validated route."""
    state = classification.state_for(lead)
    cached_hit, result = uncached(cached(store, lead, 'qualify', model, classification.VERSION, state,
                    lambda: (factory() if factory else jev.JevClient(key, model=model)).classify(
                        lead, questions=classification.QUESTIONS, state=state)))
    values = classification.normalize(result['raw'])
    source = f"{lead['title']} {lead['description']}"
    excerpt = bool(state['description_excerpt'])
    quotes = classification.evidence(source, values)
    checked = validation.validate_classification(values, source=source, evidence=quotes, excerpt=excerpt)
    route, reason = classification.route(values, excerpt=excerpt)
    adjusted, note = validation.safe_route(route, checked)
    if note:
        reason = f'{reason} · {note}' if adjusted == route else note
    record = {'ok': checked['ok'], 'issues': checked['issues'], 'warnings': checked['warnings'],
              'values': checked['values'], 'explanation': classification.explain(values),
              'evidence': classification.evidence(source, values),
              'prompt_version': classification.VERSION, 'model': model}
    if not cached_hit:
        store.record_intelligence_run(lead_id=lead['id'], stage='qualify', model=model,
                                      prompt_version=classification.VERSION, source_hash=source_hash(lead),
                                      raw=result.get('raw'), structured=record,
                                      usage=result.get('usage'), duration_ms=result.get('duration_ms'))
    return {**result, 'value': values, 'classification': record, 'schema_version': classification.VERSION,
            'route': adjusted, 'reason': reason,
            'analyze': adjusted in ('KEEP', 'REVIEW') or flag('RADAR_REJECT_ANALYSIS')}


def source_hash(lead):
    return sha256(f"{lead['title']}\n{lead['description']}".encode('utf-8')).hexdigest()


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


def process_one(store, ai_factory=None, hh_factory=None, jev_factory=None, priority=(), stages=None,
                lead_ids=None):
    """Run one queued stage. Returns None when queue is empty, otherwise stage result.

    ``lead_ids`` limits claiming to a curated batch (pilot run): every other queued job is
    left untouched, so a scoped run cannot spend model budget outside the selection.
    """
    job=store.claim_next(priority, stages, lead_ids)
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
            rejected = lead['route'] == 'REJECT'
            if rejected and not flag('RADAR_REJECT_ANALYSIS'):
                outcome['status'] = store.finish_job(job, False, 'DeepSeek: публикация отклонена')
                return outcome
            if not cloud_allowed(lead):
                raise ProviderError('DeepSeek: передача с этого источника не разрешена')
            _, key = cloud_configuration()
            model = os.getenv('RADAR_DEEP_MODEL') or PLUSVIBE_PAID_MODEL
            qualified = (lead.get('commercial_classification') or {}).get('values')
            def invoke():
                ai = ai_factory() if ai_factory else CloudAnalyzer(key, model=model, provider=PLUSVIBE)
                return {**dossier.analyze(ai, lead, qualified), 'model': model}
            cached_hit, result = uncached(cached(store, lead, 'deep', model, dossier.VERSION,
                                                 dossier.state_for(lead), invoke))
            checked = result.get('validation') or {}
            route = lead['route'] or 'REVIEW'
            if qualified:
                route, note = validation.apply_dossier(route, checked)
                if note:
                    checked['route_note'] = note
            dossier_value = result['dossier']
            suspect = bool(rejected and (dossier_value.get('recommendation') == 'respond'
                                         or (dossier_value.get('confidence') or 0) >= .7
                                         and dossier_value.get('task_category') in ('development', 'consultation')))
            if suspect:
                checked['false_negative_suspect'] = True
            if not cached_hit:
                store.record_intelligence_run(lead_id=lead['id'], stage='deep', model=model,
                                              prompt_version=dossier.VERSION, source_hash=source_hash(lead),
                                              raw=result.get('raw'), structured=dossier_value,
                                              usage=result.get('usage'), duration_ms=result.get('duration_ms'))
            result = {**result, 'validation': checked, 'route': route,
                      'false_negative_suspect': suspect,
                      'enrich': lead['source']=='hh' and bool(lead['employer_id'])}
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
        outcome['status']=store.finish_job(job,True,result=result,
                                           skipped=bool(isinstance(result, dict) and result.get('skipped')))
    except QuotaExceeded as exc:
        # The ledger refused the call: keep the work for the next run, do not call it an error.
        outcome['status']=store.finish_job(job,False,str(exc),deferred=True)
        outcome['deferred']=True
    except Exception as exc:
        delay = None
        if isinstance(exc, InvalidModelResponse) and job['attempts'] == 1:
            delay = 30
        elif isinstance(exc, ProviderError) and exc.transient:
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
