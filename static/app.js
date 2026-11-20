(() => {
  'use strict';
  const state = {tab:'all', search:'', config:'all', source:'all', project:'0', sort:'score', items:[], current:null};
  const sources = {fl:'FL.ru', '1clancer':'1CLancer', freelancehunt:'Freelancehunt', hh:'HeadHunter',
    superjob:'SuperJob', weblancer:'Weblancer', yellowhub:'YellowHub', openradar:'OpenRadar',
    infostart:'Инфостарт', kwork:'Kwork', freelance_ru:'Freelance.ru', contractis:'CONTRACTIS',
    flaks:'Flaks', habr_career:'Хабр Карьера', telegram:'Telegram', manual:'Ручной импорт'};
  const manualLinks = [
    ['HeadHunter', 'https://hh.ru/search/vacancy'],
    ['Инфостарт', 'https://infostart.ru/project/'],
    ['Kwork', 'https://kwork.ru/projects'],
    ['Freelance.ru', 'https://freelance.ru/task'],
    ['CONTRACTIS', 'https://contractis.ru/freelance/dlya-programmistov-1c'],
    ['Flaks', 'https://flaks.pro/zakazy/1s'],
    ['Хабр Карьера', 'https://career.habr.com/vacancies'],
    ['YellowHub', 'https://yellowhub.ru/orders/'],
    ['Telegram · Заказы 1С', 'https://t.me/freelancer_1c'],
    ['Telegram · Удалёнка', 'https://t.me/distantwork_ru'],
    ['Telegram · Задачи по 1С', 'https://t.me/zadahi_po_1c'],
    ['Telegram · Digital Tender', 'https://t.me/digitaltender'],
  ];
  const pageSize = 100;
  const $ = id => document.getElementById(id);
  const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const fmtDate = value => (value && /^\d{4}-\d{2}-\d{2}/.test(value)) ? value.slice(8,10)+'.'+value.slice(5,7)+'.'+value.slice(0,4) : 'без даты';
  const statuses = {new:'Новый',ready:'Готов к работе',contacted:'Был контакт',client:'Стал клиентом',failed_interview:'Не прошёл собеседование',no_response:'Игнорирует',rejected:'Не подходит',considering:'В работе (раньше)',applied:'Отклик отправлен (раньше)'};
  const pipelineStatuses = {unprocessed:'Не запущено',queued:'В очереди',processing:'Выполняется',ready:'Готово',failed:'Ошибка — этап можно повторить в очереди'};
  const jobStatuses = {queued:'В очереди',running:'Выполняется',completed:'Готово',failed:'Ошибка',skipped_stale:'Пропущен: объявление обновилось'};
  const badge = cfg => `<span class="chip ${cfg === 'РКБ / ЖКХ' ? 'chip-jkh' : cfg === 'БП' ? 'chip-bp' : ''}">${escapeHtml(cfg)}</span>`;
  let toastTimer;
  let refreshId = 0;
  let drawerRevision = 0;
  let drawerOpener;
  const appShell = document.querySelector('.app-shell');

  async function getJson(url) {
    const r = await fetch(url, {cache:'no-store'});
    const data = await r.json();
    if (!r.ok) throw new Error(data.error || `Ошибка HTTP ${r.status}`);
    return data;
  }
  async function postJson(url, body={}) {
    const r = await fetch(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    const data = await r.json();
    if (!r.ok) throw new Error(data.error || `Ошибка HTTP ${r.status}`);
    return data;
  }
  async function patchJson(url, body) {
    const r=await fetch(url,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const data=await r.json();if(!r.ok)throw new Error(data.error||`Ошибка HTTP ${r.status}`);return data;
  }
  function toast(message, error=false) {
    const node=$('toast'); node.textContent=message; node.classList.toggle('error', error); node.classList.remove('hidden');
    clearTimeout(toastTimer); toastTimer=setTimeout(()=>node.classList.add('hidden'), error ? 8000 : 3800);
  }
  function showDialog(type, title, body) {
    drawerRevision++;
    state.current=null;
    if (!appShell.inert) drawerOpener = document.activeElement;
    $('drawer-type').textContent=type;
    $('drawer-title').textContent=title;
    $('drawer-content').innerHTML=body;
    $('overlay').classList.remove('hidden'); $('overlay').setAttribute('aria-hidden','false');
    appShell.inert = true;
    document.body.style.overflow='hidden';
    $('close-dialog').focus();
  }
  function hideDialog() {
    drawerRevision++;
    $('overlay').classList.add('hidden'); $('overlay').setAttribute('aria-hidden','true');
    $('drawer-content').replaceChildren();
    document.body.style.overflow=''; state.current=null;
    appShell.inert = false;
    if (drawerOpener?.isConnected) drawerOpener.focus({preventScroll:true});
  }
  function safeUrl(str) {
    try {let u=new URL(str); return ['https:','http:'].includes(u.protocol)?u.href:'';} catch {return '';}
  }
  const titlePrice = /;\s*цена:\s*(\d[\d\s]*(?:[.,]\d{1,2})?)\s*(?:руб\.?|₽|RUB)\s*$/i;
  function salaryAmount(item) {
    const {salary_from:from,salary_to:to,currency} = item;
    if (from == null && to == null) {
      const listed = titlePrice.exec(item.title);
      return listed ? Number(listed[1].replace(/\s/g,'').replace(',','.')).toLocaleString('ru-RU') + ' ₽' : '';
    }
    const fmt = n => Number(n).toLocaleString('ru-RU');
    const unit = ['RUR', 'RUB'].includes(currency) ? '₽' : currency || '';
    const amount = from === to ? fmt(from) : from == null ? `до ${fmt(to)}` : to == null ? `от ${fmt(from)}` : `${fmt(from)} – ${fmt(to)}`;
    return `${amount} ${unit}`.trim();
  }
  function salaryText(item) {
    const amount = salaryAmount(item);
    if (amount) return `${item.employment === 'Фриланс-заказ' ? 'Бюджет заказа' : 'Оплата в вакансии'}: ${amount}`;
    return item.source === 'hh' && item.description_excerpt ? 'Оплата указана в сводке, если её передал HH' : 'Бюджет не указан';
  }
  function rowHtml(item) {
    const conf = (item.config_names || []).slice(0,2).map(badge).join('') || '<span class="muted-text">—</span>';
    let scoreClass = item.score>=60?'':item.score>=40?'score-mid':'score-low';
    let sourceTag = item.demo ? 'ДЕМО' : sources[item.source];
    return `<button class="lead-row" data-id="${item.id}" aria-label="Открыть: ${escapeHtml(item.title)}">
      <span class="lead-info"><span class="lead-title" title="${escapeHtml(item.title)}">${escapeHtml(item.title)}</span><span class="lead-meta">${sourceTag ? `<span class="${item.demo ? 'lead-demo' : ''}">${escapeHtml(sourceTag)}</span><span class="tiny-sep"></span>` : ''}${item.employer ? `<span>${escapeHtml(item.employer)}</span><span class="tiny-sep"></span>` : ''}<span class="lead-date">${fmtDate(item.published_at)}</span></span></span>
      <span class="config-col">${conf}</span><span class="score-col"><span class="score-pill ${scoreClass}">${item.score}<span class="score-max">/100</span></span></span>
      <span class="status-col"><span class="status status-${escapeHtml(item.status)}">${statuses[item.status]||'Новый'}</span></span><span class="lead-arrow" aria-hidden="true">↗</span></button>`;
  }
  async function refresh(append=false) {
    if (state.tab === 'chat') return;
    const request = ++refreshId;
    const q = new URLSearchParams({q:state.search, status:state.tab, config:state.config, source:state.source,
      project:state.project, sort:state.sort, limit:pageSize, offset:append?state.items.length:0});
    const more = $('load-more');
    more.disabled = true;
    try {
      const [leads, stats] = await Promise.all([getJson('/api/leads?'+q), getJson('/api/stats')]);
      if (request !== refreshId) return;
      state.items=append ? state.items.concat(leads.items) : leads.items;
      $('stat-total').textContent=stats.total;
      $('stat-promising').textContent=stats.promising;
      $('stat-projects').textContent=stats.projects;
      $('nav-total').textContent=stats.total;
      $('nav-promising').textContent=stats.promising;
      $('queue-count').textContent=`Очередь: ${stats.queued_jobs ?? 0}`;
      $('results-count').textContent=`(${state.items.length}${leads.has_more ? '+' : ''})`;
      $('demo-indicator').textContent=stats.demo ? `${stats.demo} демонстрационных объявлений — не реальные заказы` : '';
      const rows = leads.items.map(rowHtml).join('');
      if (append) $('lead-list').insertAdjacentHTML('beforeend', rows);
      else $('lead-list').innerHTML=rows || `<div class="empty-state"><h3>Ничего не найдено</h3><p>Измените фильтры, загрузите заказы или добавьте объявление вручную.</p><button class="btn btn-secondary" id="empty-import">+ Добавить объявление</button></div>`;
      if (!state.items.length) $('empty-import')?.addEventListener('click', openImport);
      more.classList.toggle('hidden', !leads.has_more);
    } catch (e) {
      if (request !== refreshId) return;
      if (!append) {
        $('lead-list').innerHTML='<div class="empty-state">Не удалось загрузить данные</div>';
        more.classList.add('hidden');
      }
      toast(e.message,true);
    } finally {
      if (request === refreshId) more.disabled = false;
    }
  }
  async function openLead(id) {
    const revision = ++drawerRevision;
    try {
      const item=await getJson('/api/leads/'+id);
      if (revision !== drawerRevision) return;
      if (!item?.id) throw new Error('Запись не найдена');
      const reply=$('reply-text');
      const editedReply=state.current===id && reply.value!==reply.defaultValue ? reply.value : null;
      const noteText=state.current===id ? $('interaction-note').value : '';
      const link=safeUrl(item.url);
      const reasons=(item.reasons||[]).length?item.reasons.map(x=>`<div class="insight">${escapeHtml(x)}</div>`).join(''):'<div class="muted-text">Нет определённых преимуществ.</div>';
      const risks=(item.risks||[]).length?item.risks.map(x=>`<div class="insight risk">${escapeHtml(x)}</div>`).join(''):'<div class="muted-text">Явные риски не выявлены. Требуется ручная проверка.</div>';
      const questions=(item.questions||[]).map(x=>`<div class="insight">${escapeHtml(x)}</div>`).join('');
      const ai=item.ai_analysis || {};
      const hasAI=Boolean(item.ai_updated && ai.summary);
      const aiList = xs => (xs || []).map(x=>`<div class="insight">${escapeHtml(x)}</div>`).join('');
      const aiPanel=hasAI ? `<div class="ai-report">
          <div class="ai-title">${item.ai_model==='local-rules'?'Локальный анализ':'✦ Облачный анализ'} <span class="ai-subtitle">${escapeHtml(item.ai_model)} · ${escapeHtml(item.ai_updated)}</span></div>
          <p class="ai-summary">${escapeHtml(ai.summary)}</p>
          <div class="ai-evaluation"><span class="ai-fit">${escapeHtml(ai.fit||'проверить')}</span>${ai.configuration_kind && ai.configuration_kind !== 'Неизвестно' ? `<span>Тип конфигурации: ${escapeHtml(ai.configuration_kind)}</span>` : ''}<span>Уверенность: ${escapeHtml(ai.confidence||'низкая')}</span></div>
          <div class="detail-label">ОЦЕНКА ПРИГОДНОСТИ</div><div class="detail-text">${escapeHtml(ai.fit_reason||'')}</div>
          <div class="detail-label">ПОТРЕБНОСТИ ЗАКАЗЧИКА</div>${aiList(ai.client_needs)}
          <div class="detail-label">ВОЗМОЖНЫЕ РИСКИ</div>${aiList(ai.risks)}
          <div class="detail-label">ВОПРОСЫ</div>${aiList(ai.questions)}
        </div>` : '<p class="muted-text" style="font-size:12px">Пока использованы только локальные правила. Запустите анализ вручную, если подключили облачный API.</p>';

      showDialog(item.demo?'ДЕМОНСТРАЦИОННОЕ ОБЪЯВЛЕНИЕ':sources[item.source] || 'КАРТОЧКА ЛИДА',item.title,`
        <div class="inline-row"><div>${(item.config_names||[]).map(badge).join('')}</div><button class="star-btn ${item.favorite?'liked':''}" id="favorite-lead" title="Избранное">${item.favorite?'★':'☆'}</button></div>
        <div class="detail-meta"><div class="detail-grid"><div><span class="fieldlabel">${item.source === 'hh' ? 'Работодатель' : 'Заказчик'}</span><div class="detail-value">${escapeHtml(item.employer||'Не указан')}</div></div><div><span class="fieldlabel">Релевантность</span><div class="detail-value">${item.score}/100 · ${escapeHtml(item.complexity)}</div></div><div><span class="fieldlabel">Тип конфигурации</span><div class="detail-value">${escapeHtml(item.config_kind)}</div></div><div><span class="fieldlabel">Формат</span><div class="detail-value">${escapeHtml(item.project_type)}</div></div></div></div>
        <div class="detail-label">УСЛОВИЯ</div><div class="detail-value">${escapeHtml(salaryText(item))}${item.employment?' · '+escapeHtml(item.employment):''}</div>
        ${link?`<a class="link-external" href="${escapeHtml(link)}" target="_blank" rel="noopener noreferrer">Открыть объявление на площадке ↗</a>`:''}
        <div class="detail-label">${item.description_excerpt ? 'КРАТКОЕ ОПИСАНИЕ' : 'ОПИСАНИЕ'}</div><div class="detail-text">${escapeHtml(item.description||'Описание не предоставлено')}</div>
        <div class="detail-label">ПОЧЕМУ ПОДХОДИТ</div>${reasons}
        <div class="detail-label">ВОПРОСЫ И РИСКИ</div>${risks}
        <div class="detail-label">ЧТО УТОЧНИТЬ У ЗАКАЗЧИКА</div>${questions}
        <div class="detail-label">КОМПАНИЯ · ПРОВЕРЕННЫЕ ДАННЫЕ</div>
        <div class="crm-panel" id="org-panel"><p class="crm-muted">Загружаем профиль организации…</p></div>
        <div class="ai-heading"><span class="detail-label">КОНВЕЙЕР: АНАЛИЗ → ОБОГАЩЕНИЕ → ОТКЛИК</span><button class="btn btn-primary ai-run" id="queue-lead">↻ Запустить</button></div>
        <p class="input-help">Статус: <strong id="pipeline-state">${escapeHtml(pipelineStatuses[item.pipeline_state]||pipelineStatuses.unprocessed)}</strong>. Без ключа ИИ используются локальные правила; ИНН и выручка не подставляются без источника.</p>
        <button class="btn btn-secondary" id="refresh-pipeline">Обновить результат</button>
        <div class="ai-heading"><span class="detail-label">ОБЛАЧНЫЙ АНАЛИЗ</span><button class="btn btn-secondary ai-run" id="analyze-lead">✦ Анализ отдельно</button></div>
        <div class="input-help">Текст объявления и название компании передаются настроенному облачному провайдеру.</div>
        <div id="ai-report-area">${aiPanel}</div>
        <details class="crm-panel">
          <summary class="ai-title">Консультация по объявлению</summary>
          <form id="consult-form">
            <label class="fieldlabel" for="consult-question">Вопрос</label>
            <textarea class="reply-field" id="consult-question" maxlength="1500" required placeholder="Например, что уточнить перед оценкой этой задачи?"></textarea>
            <p class="input-help">Вопрос и текст объявления передаются настроенному облачному провайдеру.</p>
            <button class="btn btn-secondary" type="submit">Спросить консультанта</button>
            <div class="detail-text" id="consult-answer" role="status"></div>
          </form>
        </details>
        <div class="detail-label">ЧЕРНОВИК ОТКЛИКА <span class="muted-text">· можно отредактировать перед копированием</span></div>
        <textarea class="reply-field" id="reply-text" aria-label="Черновик отклика">${escapeHtml(item.draft_text || (hasAI&&ai.draft_reply?ai.draft_reply:item.reply))}</textarea>
        <div class="drawer-actions"><button id="copy-reply" class="btn btn-primary">Копировать отклик</button><button id="open-status" class="btn btn-secondary">Изменить статус</button></div>
        <div id="status-panel" class="hidden"><div class="detail-label">СТАТУС ЛИДА</div><select class="select-status" id="status-select">${Object.entries(statuses).map(([k,v])=>`<option value="${k}" ${item.status===k?'selected':''}>${v}</option>`).join('')}</select></div>
        <div class="detail-label">ИСТОРИЯ И ВЗАИМОДЕЙСТВИЯ</div>
        <div class="crm-panel"><form id="interaction-form"><label class="fieldlabel">Новое действие</label><div class="crm-fields"><div><select class="select-status" id="interaction-kind"><option value="note">Заметка</option><option value="message">Сообщение</option><option value="call">Звонок</option><option value="meeting">Встреча</option><option value="email">Письмо</option><option value="proposal">Предложение</option></select></div><div><button type="submit" class="btn btn-secondary" style="width:100%">Записать в историю</button></div><div class="wide"><textarea class="reply-field" id="interaction-note" maxlength="4000" placeholder="Что сделали и о чём договорились?" required></textarea></div></div></form><div id="history-list" class="crm-muted">Загружаем историю…</div></div>
        <p class="input-help" style="margin-top:20px">Оценка /100 основана на локальных правилах. Ответ модели не заменяет проверку ТЗ, условий и фактов.</p>`);
      state.current=item.id;
      if (editedReply !== null) $('reply-text').value=editedReply;
      $('interaction-note').value=noteText;
      const card=$('queue-lead');
      const orgPanel=$('org-panel');
      const historyList=$('history-list');
      card.addEventListener('click',async()=>{
        const button=$('queue-lead');button.disabled=true;
        try {const res=await postJson(`/api/v1/leads/${item.id}/pipeline`,{});
          toast(res.job?.created?'Конвейер поставлен в очередь':'Для этой версии уже запускалась обработка');
          await refresh();if(card.isConnected)await openLead(id);
        }catch(e){toast(e.message,true);button.disabled=false;}
      });
      $('refresh-pipeline').addEventListener('click', async()=>{
        await openLead(id);
        await refresh();
      });
      (async()=>{
        try {
          const org=await getJson(`/api/v1/organizations/${item.organization_id}`);
          if (!orgPanel.isConnected) return;
          orgPanel.innerHTML=`<div class="crm-top"><h3>${escapeHtml(org.name||'Организация не установлена')}</h3><span class="crm-status-pill">${org.verified_at?'Данные указаны':'Не проверено'}</span></div>
            <form id="org-form"><div class="crm-fields">
            <div><label class="fieldlabel">ИНН</label><input id="org-inn" class="input-field" value="${escapeHtml(org.inn||'')}" placeholder="10 или 12 цифр"></div>
            <div><label class="fieldlabel">ОКВЭД</label><input id="org-okved" class="input-field" value="${escapeHtml(org.okved||'')}" placeholder="Например, 62.01"></div>
            <div class="wide"><label class="fieldlabel">Отрасль</label><input id="org-sector" class="input-field" value="${escapeHtml(org.sector||'')}" placeholder="Например, розничная торговля"></div>
            <div><label class="fieldlabel">Выручка, ₽</label><input id="org-revenue" type="number" min="0" class="input-field" value="${org.revenue??''}" placeholder="Неизвестно"></div>
            <div><label class="fieldlabel">Отчётный год</label><input id="org-year" type="number" min="2000" max="2100" class="input-field" value="${org.revenue_year??''}" placeholder="2025"></div>
            <div class="wide"><label class="fieldlabel">Ссылка на источник</label><input id="org-source" class="input-field" value="${escapeHtml(org.source_url||'')}" placeholder="https://..." maxlength="1500"></div>
            </div><p class="crm-help">Данные вводятся только по проверенному источнику. HH не предоставляет гарантированную выручку или ИНН.</p><button type="submit" class="btn btn-secondary">Сохранить компанию</button></form>`;
          $('org-form').addEventListener('submit',async e=>{e.preventDefault();
            const updates={sector:$('org-sector').value.trim(),
              inn:$('org-inn').value.trim()||null,okved:$('org-okved').value.trim(),
              revenue:$('org-revenue').value===''?null:Number($('org-revenue').value),
              revenue_year:$('org-year').value===''?null:Number($('org-year').value),
              source_url:$('org-source').value.trim()};
            try{await patchJson(`/api/v1/organizations/${org.id}`,updates);toast('Профиль компании сохранён');if(card.isConnected)await openLead(id)}catch(err){toast(err.message,true)}
          });
        } catch(err){orgPanel.textContent='Информация об организации недоступна';}
      })();
      async function loadHistory(){
        try {const results=await getJson(`/api/v1/leads/${item.id}/history`);
          const names={created:'Объявление получено',source_updated:'Объявление изменилось',status_changed:'Изменён статус',favorite_changed:'Избранное',pipeline_queued:'Обработка поставлена в очередь',analysis_completed:'Анализ выполнен',employer_enriched:'Карточка работодателя дополнена',enrichment_skipped:'Нет проверенных данных для обогащения',organization_verified:'Данные компании обновлены',interaction_added:'Записано взаимодействие',job_completed:'Этап завершён',job_failed:'Ошибка этапа',job_recovered:'Прерванный этап возвращён в очередь',job_skipped_stale:'Этап пропущен: объявление обновилось',draft_prepared:'Черновик подготовлен'};
          historyList.innerHTML=results.items.length?results.items.map(e=>`<div class="history-item"><div class="history-title">${escapeHtml(names[e.type]||e.type)}</div><div class="history-meta">${escapeHtml(e.created_at)} · ${escapeHtml(e.actor)}</div><div class="history-details">${escapeHtml(e.details?.note||e.details?.error|| (e.details?.stage ? 'Этап: '+e.details.stage : ''))}</div></div>`).join(''):'<p class="crm-muted">История пока пустая.</p>';
        }catch(e){historyList.textContent='Не удалось загрузить историю';}
      }
      loadHistory();
      $('interaction-form').addEventListener('submit',async e=>{e.preventDefault();
        try{await postJson(`/api/v1/leads/${item.id}/interactions`,{kind:$('interaction-kind').value,note:$('interaction-note').value});
          if(card.isConnected){$('interaction-note').value='';await loadHistory()}await refresh();toast('Событие добавлено');}catch(err){toast(err.message,true)}
      });
      $('analyze-lead').addEventListener('click', async()=>{
        const button=$('analyze-lead');button.disabled=true;button.textContent='✦ Анализируем…';
        try {await postJson(`/api/leads/${item.id}/analyze`,{});if(card.isConnected)await openLead(id);toast('Анализ готов. Проверьте черновик и факты.');}
        catch(e){toast(e.message,true);button.disabled=false;button.textContent='✦ Повторить анализ';}
      });
      $('consult-form').addEventListener('submit', async e=>{
        e.preventDefault();
        const form=e.currentTarget;
        const button=form.querySelector('button[type=submit]');
        const answer=$('consult-answer');
        button.disabled=true;
        answer.textContent='Готовим ответ…';
        try {
          const result=await postJson(`/api/v1/leads/${item.id}/consult`, {question:$('consult-question').value});
          answer.textContent=result.answer;
        } catch(error) {
          answer.textContent=error.message;
        } finally {
          button.disabled=false;
        }
      });
      $('favorite-lead').addEventListener('click',async()=>{
        try {await postJson(`/api/leads/${item.id}/favorite`, {value:!item.favorite});if(card.isConnected)await openLead(id);await refresh();} catch(e){toast(e.message,true)}
      });
      $('copy-reply').addEventListener('click',async()=>{
        const text=$('reply-text').value;
        try {await navigator.clipboard.writeText(text);toast('Отклик скопирован. Проверьте его перед отправкой.')}catch(e){
          $('reply-text').select();document.execCommand('copy');toast('Текст выделен для копирования.');
        }
      });
      $('open-status').addEventListener('click',()=>{$('status-panel').classList.toggle('hidden')});
      $('status-select').addEventListener('change',async(e)=>{
        try{await postJson(`/api/leads/${item.id}/status`,{value:e.target.value});toast('Статус обновлён');await refresh();if(card.isConnected)await openLead(id)}catch(err){toast(err.message,true)}
      });
    } catch(e){toast(e.message,true)}
  }
  async function openJobs(){
    showDialog('ОБРАБОТКА','Очередь задач',`<button id="refresh-jobs" class="btn btn-secondary">Обновить очередь</button><div id="jobs-list">Загружаем…</div>`);
    $('refresh-jobs').addEventListener('click',()=>{openJobs();refresh()});
    const list=$('jobs-list');
    try {const result=await getJson('/api/v1/jobs');
      list.innerHTML=result.items.length?result.items.map(job=>`<div class="crm-panel"><div class="crm-top"><h3>Лид #${job.lead_id} · ${escapeHtml(job.stage)}</h3><span class="crm-status-pill">${escapeHtml(jobStatuses[job.status]||job.status)}</span></div>
        <p class="crm-muted">Попытки: ${job.attempts} · ${escapeHtml(job.created_at)}</p>${job.error?`<p class="insight risk">${escapeHtml(job.error)}</p>`:''}
        ${job.status==='failed'?`<button class="btn btn-secondary retry-job" data-id="${job.id}">Повторить этап</button>`:''}</div>`).join(''):'<p class="crm-muted">Очередь пуста. Запусти обработку из карточки лида.</p>';
      list.querySelectorAll('.retry-job').forEach(button=>button.addEventListener('click',async()=>{
        button.disabled=true;
        try{await postJson(`/api/v1/jobs/${Number(button.dataset.id)}/retry`,{});toast('Этап снова в очереди');await refresh();if(list.isConnected)await openJobs()}catch(e){toast(e.message,true);button.disabled=false}
      }));
    }catch(e){if(list.isConnected){toast(e.message,true);list.textContent='Не удалось получить очередь'}}
  }
  function openImport() {
    showDialog('НОВЫЙ ЛИД','Добавить объявление',`
      <p class="input-help">Вставьте текст вакансии или заявки. Локальные правила автоматически определят конфигурацию, риски и создадут черновик отклика.</p>
      <form id="import-form"><div class="input-row"><label class="fieldlabel" for="manual-title">Название задачи *</label><input class="input-field" id="manual-title" required maxlength="300" placeholder="Например, обработка загрузки Excel в БП"></div>
      <div class="input-row"><label class="fieldlabel" for="manual-employer">Компания</label><input class="input-field" id="manual-employer" maxlength="300" placeholder="Если известно"></div>
      <div class="input-row"><label class="fieldlabel" for="manual-url">Ссылка на объявление</label><input class="input-field" id="manual-url" placeholder="https://..."></div>
      <div class="input-row"><label class="fieldlabel" for="manual-description">Описание задачи *</label><textarea class="reply-field" id="manual-description" required placeholder="Вставьте полный текст объявления..."></textarea></div>
      <button type="submit" class="btn btn-primary" style="width:100%">Добавить и проанализировать</button></form>`);
    $('import-form').addEventListener('submit',async(e)=>{
      e.preventDefault();const submit=e.currentTarget.querySelector('button[type=submit]');submit.disabled=true;
      try{const data=await postJson('/api/leads/import', {title:$('manual-title').value, employer:$('manual-employer').value,url:$('manual-url').value,description:$('manual-description').value});if(submit.isConnected)await openLead(data.id);await refresh();toast('Объявление добавлено')}
      catch(err){toast(err.message,true);submit.disabled=false}
    });
  }
  function openScan(source) {
    const isBatch = source === 'search';
    const isHH = source === 'hh';
    const key = `radar.search.${source}`;
    const defaults = isHH
      ? {required:'', any:'', exclude:'', project:'проект, подработка, частичная занятость', project_only:true, require_project:false, limit:'12'}
      : {required:'', any:'', exclude:'', min_budget:'', max_budget:'', currency:'RUB', limit:'30'};
    let prefs = defaults;
    try {prefs = {...defaults, ...JSON.parse(localStorage.getItem(key) || '{}')}} catch {}
    const label = isBatch ? 'Выбранные площадки' : sources[source];
    showDialog(isBatch ? 'ИСТОЧНИКИ' : `ИСТОЧНИК • ${label.toUpperCase()}`, isBatch ? 'Поиск проектов' : `Поиск на ${label}`,`
      ${isBatch ? '' : `<div class="alert" id="scan-source-status">${isHH ? 'Проверяем настройки HeadHunter…' : 'Поиск в открытой RSS-ленте FL.ru.'}</div>`}
      <form id="scan-form" style="margin-top:${isBatch ? '0' : '25px'}">
      ${isBatch ? '<fieldset class="scan-sources" id="scan-sources"><legend class="fieldlabel">Где искать</legend><div id="scan-options" class="crm-muted">Загружаем источники…</div></fieldset>' : ''}
      <p class="input-help">Разделяйте слова и фразы запятыми. Фильтры сохраняются в браузере.</p>
      <button type="button" class="small-link" id="scan-preset-1c">Фильтры для 1С</button>
      <div class="input-row"><label class="fieldlabel" for="scan-required">Обязательные слова</label><input class="input-field" id="scan-required" name="required" maxlength="500" required placeholder="Например, дизайн сайта"></div>
      <div class="input-row"><label class="fieldlabel" for="scan-any">Любое из группы</label><input class="input-field" id="scan-any" name="any" maxlength="500" placeholder="Например, Figma, дизайн-система"></div>
      <div class="input-row"><label class="fieldlabel" for="scan-exclude">Исключить</label><input class="input-field" id="scan-exclude" name="exclude" maxlength="500" placeholder="Например, стажировка"></div>
      ${isHH ? `
      <div class="input-row"><label class="fieldlabel" for="scan-project">Проектные слова</label><input class="input-field" id="scan-project" name="project" maxlength="500"></div>
      <div class="input-row"><label class="fieldlabel"><input type="checkbox" name="project_only"> Подработка и частичная занятость</label></div>
      <div class="input-row"><label class="fieldlabel"><input type="checkbox" name="require_project"> Обязательно наличие проектных слов</label></div>` : `
      <div class="input-row crm-fields"><div><label class="fieldlabel" for="scan-budget">Бюджет заказа от</label><input class="input-field" id="scan-budget" name="min_budget" type="number" min="0" max="999999999" placeholder="Любой"></div>
      <div><label class="fieldlabel" for="scan-max-budget">Бюджет заказа до</label><input class="input-field" id="scan-max-budget" name="max_budget" type="number" min="0" max="999999999" placeholder="Любой"></div>
      ${isBatch ? '<div><label class="fieldlabel" for="scan-currency">Валюта бюджета</label><select class="select-status" id="scan-currency" name="currency"><option value="RUB">RUB · ₽</option><option value="UAH">UAH · ₴</option><option value="USD">USD · $</option><option value="EUR">EUR · €</option><option value="PLN">PLN · zł</option></select></div>' : ''}
      <p class="input-help wide">При заданных границах из заказов отбираются только те, у которых есть сумма${isBatch ? ' в выбранной валюте. Для вакансий бюджетный фильтр не применяется' : ' в рублях'}.</p></div>
      <div class="input-row"><label class="fieldlabel"><input type="checkbox" name="small_only"> Только задачи с признаками небольшого объёма</label></div>`}
      <div class="input-row"><label class="fieldlabel"><input type="checkbox" id="scan-auto-pipeline"> Поставить объявления в очередь обработки</label></div>
      <div class="input-row"><label class="fieldlabel" for="scan-limit">Результатов ${isBatch ? 'на площадку' : 'не больше'}</label><select id="scan-limit" name="limit" class="select-status"><option value="5">5</option><option value="12">12</option><option value="20">20</option><option value="30">30</option></select></div>
      <button type="submit" class="btn btn-primary" style="width:100%">Начать поиск</button><p class="input-help hidden" id="scan-progress" role="status"></p>
      ${isBatch ? '<button type="button" class="btn btn-secondary hidden" id="scan-retry">Повторить для недоступных</button>' : ''}</form>
      ${isBatch ? `<div class="drawer-actions"><button type="button" class="btn btn-secondary" id="scan-open">Настроить поиск в HH</button></div>
      <div class="detail-label">ОТКРЫТЬ ПЛОЩАДКУ ВРУЧНУЮ</div><div class="drawer-actions">
      ${manualLinks.map(([name, url]) => `<a class="small-link" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(name)} ↗</a>`).join('')}
      <button type="button" class="small-link" id="scan-manual">Добавить объявление</button></div>` : ''}`);
    const form = $('scan-form');
    const progress = $('scan-progress');
    const retry = $('scan-retry');
    const outcomes = new Map();
    let lastRequest;
    let failedSources = [];
    for (const [name, value] of Object.entries(prefs)) {
      const field = form.elements.namedItem(name);
      if (field?.type === 'checkbox') field.checked = value === true;
      else if (field) field.value = String(value);
    }
    $('scan-preset-1c').addEventListener('click', ()=>{
      $('scan-required').value = '1С';
      $('scan-any').value = isHH ? 'ЖКХ, РКБ, Бухгалтерия, обработка' : '';
      $('scan-exclude').value = 'Битрикс, стажировка';
      $('scan-required').focus();
    });
    const submit = form.querySelector('button[type=submit]');
    if (isHH) {
      const status = $('scan-source-status');
      getJson('/api/hh/config').then(result=>{
        status.textContent=result.message;
      })
        .catch(()=>{status.textContent='Настройки HH можно указать в локальном файле .env.'});
    }
    if (isBatch) {
      const options = $('scan-options');
      submit.disabled=true;
      $('scan-open').addEventListener('click',()=>openScan('hh'));
      $('scan-manual').addEventListener('click',openImport);
      getJson('/api/v1/sources').then(result=>{
        const savedSources = Array.isArray(prefs.sources) ? prefs.sources : null;
        const knownSources = prefs.knownSources || ['fl','1clancer','freelancehunt','hh','superjob'];
        options.innerHTML=result.items.map(item=>{
          const checked = item.ready && (savedSources && knownSources.includes(item.id)
            ? savedSources.includes(item.id) : item.default_selected);
          const detail = item.setup || item.note;
          return `<label class="scan-option"><input type="checkbox" name="sources" value="${escapeHtml(item.id)}" ${checked ? 'checked' : ''} ${item.ready ? '' : 'disabled'}><span>${escapeHtml(item.name)}${detail ? `<small>${escapeHtml(detail)}</small>` : ''}</span></label>`;
        }).join('');
        submit.disabled=false;
      }).catch(error=>{options.textContent=error.message});
    }
    const count = item => item.scanned
      ? `Найдено ${item.scanned} · новых ${item.added} · обновлено ${item.updated} · без изменений ${item.existing}`
      : 'По этим фильтрам ничего не найдено.';
    const summary = () => [...outcomes.values()].map(item=>{
      const name=sources[item.source] || item.source;
      const message=item.error?.startsWith(name+': ') ? item.error.slice(name.length+2) : item.error;
      return `${name} — ${message || count(item)}`;
    }).join('\n');
    async function runScan(payload) {
      progress.classList.remove('hidden');
      submit.disabled=true;
      if (retry) retry.disabled=true;
      progress.textContent=isBatch ? 'Проверяем выбранные площадки…' : `Получаем данные ${label}…`;
      try {
        const result=await postJson(`/api/v1/import/${source}`,payload);
        if (isBatch) {
          for (const item of result.items) outcomes.set(item.source,item);
          failedSources = result.items.filter(item=>item.error).map(item=>item.source);
        }
        const message = isBatch ? summary() : count(result);
        if (form.isConnected) progress.textContent=message;
        else toast(message);
        await refresh();
      } catch(err) {
        failedSources = payload.sources;
        if (form.isConnected) progress.textContent=[summary(),err.message].filter(Boolean).join('\n');
        else toast(err.message,true);
      } finally {
        submit.disabled=false;
        if (retry) {
          retry.disabled=false;
          retry.classList.toggle('hidden', !failedSources.length);
        }
      }
    }
    retry?.addEventListener('click',()=>{
      if (lastRequest && failedSources.length) runScan({...lastRequest,sources:failedSources});
    });
    form.addEventListener('submit',async e=>{
      e.preventDefault();
      const formData = new FormData(form);
      const selected = formData.getAll('sources');
      if (isBatch && !selected.length) {
        progress.classList.remove('hidden');
        progress.textContent='Выберите хотя бы одну площадку.';
        return;
      }
      formData.delete('sources');
      const filters = Object.fromEntries(formData);
      const limit = Number(filters.limit);
      delete filters.limit;
      for (const field of form.querySelectorAll('input[type=checkbox][name]:not([name=sources])')) filters[field.name]=field.checked;
      const knownSources = [...form.querySelectorAll('input[name=sources]')].map(input=>input.value);
      try {localStorage.setItem(key, JSON.stringify({...filters, limit, sources:selected, knownSources}))} catch {}
      lastRequest={filters,limit,sources:selected,project_only:filters.project_only,
        auto_pipeline:$('scan-auto-pipeline').checked};
      outcomes.clear();
      failedSources=[];
      await runScan(lastRequest);
    });
  }
  let searchTimer;
  $('query').addEventListener('input',e=>{clearTimeout(searchTimer);searchTimer=setTimeout(()=>{state.search=e.target.value;refresh()},230)});
  $('config-filter').addEventListener('change',e=>{state.config=e.target.value;refresh()});
  const sourceFilter = $('source-filter');
  for (const [id, name] of Object.entries(sources)) sourceFilter.add(new Option(name, id), sourceFilter.options.length-1);
  sourceFilter.addEventListener('change',e=>{state.source=e.target.value;refresh()});
  $('project-filter').addEventListener('change',e=>{state.project=e.target.value;refresh()});
  $('sort').addEventListener('change',e=>{state.sort=e.target.value;refresh()});
  document.querySelectorAll('.nav-button').forEach(button=>button.addEventListener('click',()=>{
    document.querySelectorAll('.nav-button').forEach(b=>{
      b.classList.toggle('active', b===button);
      b.setAttribute('aria-pressed', String(b===button));
    });
    state.tab=button.dataset.tab;
    const chatOpen = state.tab === 'chat';
    $('leads-view').classList.toggle('hidden', chatOpen);
    $('chat-view').classList.toggle('hidden', !chatOpen);
    if (chatOpen) {
      refreshId++;
      window.scrollTo(0,0);
    } else {
      refresh();
    }
  }));
  const chatForm = $('chat-form');
  const chatMessage = $('chat-message');
  const chatSend = chatForm.querySelector('.chat-send');
  const chatTop = $('chat-top');
  const chatHistory = [];
  let chatPending = false;
  chatMessage.addEventListener('input',()=>{chatSend.disabled=chatPending || !chatMessage.value.trim()});
  chatMessage.addEventListener('keydown',event=>{
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      if (!chatSend.disabled) chatForm.requestSubmit(chatSend);
    }
  });
  function rankedOrderCount(text) {
    // Only a plain ranking is local. Requests with extra criteria go to the consultant.
    const query = text.toLowerCase().replace(/[!?.,:;–—-]/g, ' ').replace(/\s+/g, ' ').trim();
    const match = /^(?:(?:чат|привет|покажи|дай|выведи|пожалуйста|есть варианты по заказам) )*топ(?: ([1-9]\d?))?(?: (?:заказов|заказа|заказ))?(?: по оценке)?$/.exec(query);
    return match ? Number(match[1] || 5) : 0;
  }

  function orderHost(url) {
    const href = safeUrl(url);
    return href ? new URL(href).hostname.replace(/^www\./, '') : '';
  }

  async function rankedOrders(limit) {
    const recommendations = [];
    let offset = 0;
    while (recommendations.length < limit) {
      const query = new URLSearchParams({project:'orders', sort:'score', limit:pageSize, offset});
      const page = await getJson('/api/v1/leads?' + query);
      for (const item of page.items) {
        if (item.demo || item.source === 'telegram' || ['t.me','telegram.me'].includes(orderHost(item.url))) continue;
        recommendations.push(item);
        if (recommendations.length === limit) break;
      }
      if (!page.has_more || !page.items.length) break;
      offset += page.items.length;
    }
    const answer = recommendations.length ? 'Заказы по оценке Radar' : 'В базе пока нет фриланс-заказов для подборки.';
    return {answer, recommendations};
  }

  function orderLinkKey(value) {
    const href = safeUrl(value);
    if (!href) return '';
    const url = new URL(href);
    for (const key of Array.from(url.searchParams.keys())) {
      if (/^(utm_|hhtm)|^(gclid|fbclid)$/i.test(key)) url.searchParams.delete(key);
    }
    url.searchParams.sort();
    const host = url.host.replace(/^www\./, '');
    let path = url.pathname.replace(/\/+$/, '');
    if (host === '1clancer.ru') path = path.replace(/^\/offer\/taskId=/i, '/task/');
    return host + path + url.search;
  }

  async function consultantReply(question) {
    const reply = await postJson('/api/v1/chat',{messages:[...chatHistory.slice(-10),question]});
    const answer = reply.answer || '';
    const list = /^\s*(?:\*\*)?\d+[.)]\s+/m.test(answer);
    if (reply.recommendations?.length) {
      return {answer:list ? 'Подборка заказов' : answer, recommendations:reply.recommendations};
    }
    // A running older server may still return only prose. Link identities survive paraphrased titles.
    const links = answer.match(/https?:\/\/[^\s<>"\])]+/gi) || [];
    if (!links.length || (!list && links.length < 2)) return reply;
    const keys = [...new Set(links.map(link=>orderLinkKey(link.replace(/[.,;*!]+$/,''))).filter(Boolean))];
    let items = state.items;
    if (!keys.every(key=>items.some(item=>orderLinkKey(item.url) === key))) {
      try {
        // The consultant receives the first 100 leads ordered by score, independent of the list filters.
        items = (await getJson('/api/v1/leads?sort=score&limit=100')).items;
      } catch {
        return reply;
      }
    }
    const byLink = new Map(items.filter(item=>!item.demo).map(item=>[orderLinkKey(item.url),item]));
    const recommendations = keys.map(key=>byLink.get(key)).filter(Boolean);
    return {
      answer:list && recommendations.length && recommendations.length === keys.length ? 'Подборка заказов' : answer,
      recommendations
    };
  }

  function chatOrderCard(item) {
    const href = safeUrl(item.url);
    const platform = (item.source === 'openradar' && orderHost(href)) || sources[item.source] || item.source || 'Не указана';
    const title = item.title.replace(titlePrice, '').trim() || item.title;
    const budget = salaryAmount(item);
    const description = (item.description || '').replace(/\s+/g, ' ').trim();
    const summary = item.reason || (description.length > 210 ? description.slice(0,210).replace(/\s+\S*$/, '') + '…' : description);
    const score = Number.isFinite(item.score) ? Math.max(0, Math.min(100,item.score)) : null;
    const card = document.createElement('article');
    card.className = 'chat-card';
    card.innerHTML = `
      <header class="chat-card-head"><h3>${escapeHtml(title)}</h3><span class="chat-platform" aria-label="Площадка">${escapeHtml(platform)}</span></header>
      <dl class="chat-card-fields">
        <div><dt>Бюджет</dt><dd class="chat-budget">${escapeHtml(budget || 'Не указан')}</dd></div>
        <div><dt>Оценка Radar</dt><dd class="chat-score">${score === null ? 'Нет оценки' : `<strong>${score}<small>/100</small></strong><meter min="0" max="100" value="${score}" aria-hidden="true"></meter>`}</dd></div>
      </dl>
      ${summary ? `<div class="chat-summary"><span class="fieldlabel">${item.reason ? 'Почему подходит' : 'Кратко о задаче'}</span><p>${escapeHtml(summary)}</p></div>` : ''}
      <footer>${href ? `<a class="chat-card-link" href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer">Открыть объявление <span aria-hidden="true">↗</span></a>` : '<span class="muted-text">Ссылка не указана</span>'}</footer>`;
    return card;
  }

  function showChatMessage(text, assistant=false, cards=[]) {
    const message = document.createElement('div');
    message.className = 'chat-message';
    message.classList.toggle('chat-answer', assistant);
    message.classList.toggle('chat-selection', cards.length > 0);
    const paragraph = document.createElement('p');
    if (assistant) {
      for (const part of text.split(/(https?:\/\/[^\s<>"\])]+)/g)) {
        const link = /^https?:\/\//.test(part) && safeUrl(part);
        if (!link) {paragraph.append(part);continue;}
        const anchor = document.createElement('a');
        anchor.href = link;
        anchor.target = '_blank';
        anchor.rel = 'noopener noreferrer';
        anchor.textContent = part;
        paragraph.append(anchor);
      }
    } else paragraph.textContent = text;
    if (text) message.append(paragraph);
    if (cards.length) {
      const grid = document.createElement('div');
      grid.className = 'chat-cards';
      grid.append(...cards.map(chatOrderCard));
      message.append(grid);
    }
    const thread = $('chat-thread');
    thread.classList.remove('hidden');
    thread.append(message);
    if (state.tab === 'chat') message.scrollIntoView({block:assistant ? 'start' : 'nearest'});
    return message;
  }
  chatForm.addEventListener('submit',async event=>{
    event.preventDefault();
    const quick = chatTop && event.submitter === chatTop;
    const text = quick ? chatTop.textContent : chatMessage.value.trim();
    if (!text || chatPending) return;
    const message = showChatMessage(text);
    chatPending = true;
    if (!quick) chatMessage.value = '';
    chatSend.disabled = true;
    if (chatTop) chatTop.disabled = true;
    $('chat-status').textContent = 'Radar отвечает…';
    try {
      const count = rankedOrderCount(text);
      const {answer,recommendations=[]} = count
        ? await rankedOrders(count)
        : await consultantReply(text);
      showChatMessage(answer,true,recommendations);
      const previousSelection = recommendations.map(item=>`${item.id}. ${item.title}`).join('\n');
      chatHistory.push(text,[answer,previousSelection].filter(Boolean).join('\n').slice(0,6000));
      if (chatHistory.length > 10) chatHistory.splice(0,2);
      $('chat-status').textContent = 'Консультант Radar';
    } catch(error) {
      message.remove();
      if (!$('chat-thread').children.length) $('chat-thread').classList.add('hidden');
      if (!quick && !chatMessage.value) chatMessage.value = text;
      $('chat-status').textContent = error.message;
    } finally {
      chatPending = false;
      if (chatTop) chatTop.disabled = false;
      chatSend.disabled = !chatMessage.value.trim();
    }
  });
  $('lead-list').addEventListener('click',e=>{const row=e.target.closest('.lead-row');if(row)openLead(Number(row.dataset.id))});
  $('jobs-open').addEventListener('click',openJobs);
  $('import-open').addEventListener('click',openImport);
  $('sources-open').addEventListener('click',()=>openScan('search'));
  $('fl-open').addEventListener('click',()=>openScan('fl'));
  $('load-more').addEventListener('click',()=>refresh(true));
  $('close-dialog').addEventListener('click',hideDialog);document.querySelector('.overlay-backdrop').addEventListener('click',hideDialog);
  document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!$('overlay').classList.contains('hidden'))hideDialog()});
  $('demo-seed').addEventListener('click',async()=>{try{await postJson('/api/demo/seed');await refresh();toast('Демо-объявления добавлены')}catch(e){toast(e.message,true)}});
  $('demo-clear').addEventListener('click',async()=>{if(!confirm('Удалить вымышленные демо-объявления? Реальные и вручную добавленные записи сохранятся.'))return;try{const x=await postJson('/api/demo/clear');await refresh();toast(`Удалено ${x.removed} демо-записей`)}catch(e){toast(e.message,true)}});
  $('export-button').addEventListener('click',()=>{$('export-menu').classList.toggle('hidden')});
  document.addEventListener('click',e=>{if(!e.target.closest('.drop-wrap'))$('export-menu').classList.add('hidden')});
  getJson('/api/ai/status').then(s=>{
    const label=$('ai-state');
    label.textContent=s.enabled ? `Ключ ${s.provider} указан` : 'Локальный анализ';
    if(s.enabled) label.title=`Анализ · ${s.model}\nКонсультация · ${s.consult_model}`;
  }).catch(()=>{$('ai-state').textContent='Режим анализа не определён';});
  refresh();
})();
