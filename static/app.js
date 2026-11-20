/* 1C Freelance Radar — локальный интерфейс. Сторонних CDN и зависимостей нет. */
(() => {
  'use strict';
  const state = {tab:'all', search:'', config:'all', sort:'score', items:[], current:null};
  const $ = id => document.getElementById(id);
  const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const fmtDate = value => (value && /^\d{4}-\d{2}-\d{2}/.test(value)) ? value.slice(8,10)+'.'+value.slice(5,7)+'.'+value.slice(0,4) : 'без даты';
  const statuses = {new:'Новый',ready:'Готов к работе',contacted:'Был контакт',client:'Стал клиентом',failed_interview:'Не прошёл собеседование',no_response:'Игнорирует',rejected:'Не подходит',considering:'В работе (раньше)',applied:'Отклик отправлен (раньше)'};
  const pipelineStatuses = {unprocessed:'Не запущено',queued:'В очереди',processing:'Выполняется',ready:'Готово',failed:'Ошибка — этап можно повторить в очереди'};
  const jobStatuses = {queued:'В очереди',running:'Выполняется',completed:'Готово',failed:'Ошибка',skipped_stale:'Пропущен: объявление обновилось'};
  const badge = cfg => `<span class="chip ${cfg === 'РКБ / ЖКХ' ? 'chip-jkh' : cfg === 'БП' ? 'chip-bp' : ''}">${escapeHtml(cfg)}</span>`;
  let toastTimer;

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
    $('drawer-type').textContent=type;
    $('drawer-title').textContent=title;
    $('drawer-content').innerHTML=body;
    $('overlay').classList.remove('hidden'); $('overlay').setAttribute('aria-hidden','false');
    document.body.style.overflow='hidden';
    $('close-dialog').focus();
  }
  function hideDialog() {
    $('overlay').classList.add('hidden'); $('overlay').setAttribute('aria-hidden','true');
    document.body.style.overflow=''; state.current=null;
  }
  function safeUrl(str) {
    try {let u=new URL(str); return ['https:','http:'].includes(u.protocol)?u.href:'';} catch {return '';}
  }
  function salaryText(item) {
    const {salary_from:from,salary_to:to,currency} = item;
    if (from == null && to == null) return 'Бюджет не указан';
    const fmt = n => Number(n).toLocaleString('ru-RU');
    return 'Зарплата в вакансии: '+(from!=null?fmt(from):'—')+' – '+(to!=null?fmt(to):'—')+' '+(currency||'');
  }
  function rowHtml(item) {
    let conf = item.config_names?.length ? item.config_names.slice(0,2).map(badge).join('') : '<span class="chip chip-unknown">Не указано</span>';
    let scoreClass = item.score>=60?'':item.score>=40?'score-mid':'score-low';
    let demotag = item.demo ? '<span class="lead-demo">ДЕМО</span><span class="tiny-sep"></span>' : '';
    return `<button class="lead-row" data-id="${item.id}" aria-label="Открыть: ${escapeHtml(item.title)}">
      <span class="lead-info"><span class="lead-title" title="${escapeHtml(item.title)}">${escapeHtml(item.title)}</span><span class="lead-meta">${demotag}<span>${escapeHtml(item.employer || 'Работодатель не указан')}</span><span class="tiny-sep"></span><span class="lead-date">${fmtDate(item.published_at)}</span></span></span>
      <span class="config-col">${conf}</span><span class="score-col"><span class="score-pill ${scoreClass}">${item.score}<span class="score-max">/100</span></span></span>
      <span class="status-col"><span class="status status-${escapeHtml(item.status)}">${statuses[item.status]||'Новый'}</span></span><span class="lead-arrow" aria-hidden="true">↗</span></button>`;
  }
  async function refresh() {
    const q = new URLSearchParams({q:state.search, status:state.tab==='favorites'?'all':state.tab, config:state.config, sort:state.sort, fav:state.tab==='favorites'?'1':'0'});
    try {
      const [leads, stats] = await Promise.all([getJson('/api/leads?'+q), getJson('/api/stats')]);
      state.items=leads.items;
      $('stat-total').textContent=stats.total;
      $('stat-promising').textContent=stats.promising;
      $('stat-projects').textContent=stats.projects;
      $('stat-favorites').textContent=stats.favorites;
      $('nav-total').textContent=stats.total;
      $('queue-count').textContent=`Очередь: ${stats.queued_jobs ?? 0}`;
      $('results-count').textContent='('+leads.items.length+')';
      $('demo-indicator').textContent=stats.demo ? `${stats.demo} демонстрационных объявлений — не реальные заказы` : '';
      $('lead-list').innerHTML=leads.items.length ? leads.items.map(rowHtml).join('') : `<div class="empty-state"><h3>Ничего не найдено</h3><p>Измените фильтры, загрузите демо или добавьте объявление вручную.</p><button class="btn btn-secondary" id="empty-import">+ Добавить объявление</button></div>`;
      if (!leads.items.length) $('empty-import').addEventListener('click', openImport);
    } catch (e) { $('lead-list').innerHTML=`<div class="empty-state">Не удалось загрузить данные</div>`; toast(e.message,true); }
  }
  async function openLead(id) {
    try {
      const item=await getJson('/api/leads/'+id);
      if (!item?.id) throw new Error('Запись не найдена');
      state.current=item.id;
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
          <div class="ai-evaluation"><span class="ai-fit">${escapeHtml(ai.fit||'проверить')}</span><span>Тип: ${escapeHtml(ai.configuration_kind||'Неизвестно')}</span><span>Уверенность: ${escapeHtml(ai.confidence||'низкая')}</span></div>
          <div class="detail-label">ОЦЕНКА ПРИГОДНОСТИ</div><div class="detail-text">${escapeHtml(ai.fit_reason||'')}</div>
          <div class="detail-label">ПОТРЕБНОСТИ ЗАКАЗЧИКА</div>${aiList(ai.client_needs)}
          <div class="detail-label">ВОЗМОЖНЫЕ РИСКИ</div>${aiList(ai.risks)}
          <div class="detail-label">ВОПРОСЫ</div>${aiList(ai.questions)}
        </div>` : '<p class="muted-text" style="font-size:12px">Пока использованы только локальные правила. Запустите анализ вручную, если подключили облачный API.</p>';

      showDialog(item.demo?'ДЕМОНСТРАЦИЯ • НЕ РЕАЛЬНОЕ ОБЪЯВЛЕНИЕ':'ДЕТАЛИ ВАКАНСИИ',item.title,`
        <div class="inline-row"><div>${(item.config_names||[]).map(badge).join('')||'<span class="chip chip-unknown">Конфигурация неизвестна</span>'}</div><button class="star-btn ${item.favorite?'liked':''}" id="favorite-lead" title="Избранное">${item.favorite?'★':'☆'}</button></div>
        <div class="detail-meta"><div class="detail-grid"><div><span class="fieldlabel">Работодатель</span><div class="detail-value">${escapeHtml(item.employer||'Не указан')}</div></div><div><span class="fieldlabel">Релевантность</span><div class="detail-value">${item.score}/100 · ${escapeHtml(item.complexity)}</div></div><div><span class="fieldlabel">Тип конфигурации</span><div class="detail-value">${escapeHtml(item.config_kind)}</div></div><div><span class="fieldlabel">Формат</span><div class="detail-value">${escapeHtml(item.project_type)}</div></div></div></div>
        <div class="detail-label">УСЛОВИЯ</div><div class="detail-value">${escapeHtml(salaryText(item))}${item.employment?' · '+escapeHtml(item.employment):''}</div>
        ${link?`<a class="link-external" href="${escapeHtml(link)}" target="_blank" rel="noopener noreferrer">Открыть объявление на площадке ↗</a>`:'<p class="muted-text" style="font-size:11px">В демоверсии ссылка на реальное объявление отсутствует.</p>'}
        <div class="detail-label">ОПИСАНИЕ</div><div class="detail-text">${escapeHtml(item.description||'Описание не предоставлено')}</div>
        <div class="detail-label">ПОЧЕМУ ПОДХОДИТ</div>${reasons}
        <div class="detail-label">ВОПРОСЫ И РИСКИ</div>${risks}
        <div class="detail-label">ЧТО УТОЧНИТЬ У ЗАКАЗЧИКА</div>${questions}
        <div class="detail-label">КОМПАНИЯ · ПРОВЕРЕННЫЕ ДАННЫЕ</div>
        <div class="crm-panel" id="org-panel"><p class="crm-muted">Загружаем профиль организации…</p></div>
        <div class="ai-heading"><span class="detail-label">КОНВЕЙЕР: АНАЛИЗ → ОБОГАЩЕНИЕ → ОТКЛИК</span><button class="btn btn-primary ai-run" id="queue-lead">↻ Запустить</button></div>
        <p class="input-help">Статус: <strong id="pipeline-state">${escapeHtml(pipelineStatuses[item.pipeline_state]||pipelineStatuses.unprocessed)}</strong>. Без ключа ИИ используются локальные правила; ИНН и выручка не подставляются без источника.</p>
        <button class="btn btn-secondary" id="refresh-pipeline">Обновить результат</button>
        <div class="ai-heading"><span class="detail-label">ОБЛАЧНЫЙ ИИ · СТАРЫЙ РЕЖИМ</span><button class="btn btn-secondary ai-run" id="analyze-lead">✦ Анализ отдельно</button></div>
        <div class="input-help">При нажатии текст объявления и название компании передаются OpenRouter. Не отправляйте сюда персональные или закрытые данные.</div>
        <div id="ai-report-area">${aiPanel}</div>
        <div class="detail-label">ЧЕРНОВИК ОТКЛИКА <span class="muted-text">· можно отредактировать перед копированием</span></div>
        <textarea class="reply-field" id="reply-text" aria-label="Черновик отклика">${escapeHtml(item.draft_text || (hasAI&&ai.draft_reply?ai.draft_reply:item.reply))}</textarea>
        <div class="drawer-actions"><button id="copy-reply" class="btn btn-primary">Копировать отклик</button><button id="open-status" class="btn btn-secondary">Изменить статус</button></div>
        <div id="status-panel" class="hidden"><div class="detail-label">СТАТУС ЛИДА</div><select class="select-status" id="status-select">${Object.entries(statuses).map(([k,v])=>`<option value="${k}" ${item.status===k?'selected':''}>${v}</option>`).join('')}</select></div>
        <div class="detail-label">ИСТОРИЯ И ВЗАИМОДЕЙСТВИЯ</div>
        <div class="crm-panel"><form id="interaction-form"><label class="fieldlabel">Новое действие</label><div class="crm-fields"><div><select class="select-status" id="interaction-kind"><option value="note">Заметка</option><option value="message">Сообщение</option><option value="call">Звонок</option><option value="meeting">Встреча</option><option value="email">Письмо</option><option value="proposal">Предложение</option></select></div><div><button type="submit" class="btn btn-secondary" style="width:100%">Записать в историю</button></div><div class="wide"><textarea class="reply-field" id="interaction-note" maxlength="4000" placeholder="Что сделали и о чём договорились?" required></textarea></div></div></form><div id="history-list" class="crm-muted">Загружаем историю…</div></div>
        <p class="input-help" style="margin-top:20px">Оценка /100 основана на локальных правилах. Ответ модели не заменяет проверку ТЗ, условий и фактов.</p>`);
      $('queue-lead').addEventListener('click',async()=>{
        const button=$('queue-lead');button.disabled=true;
        try {const res=await postJson(`/api/v1/leads/${item.id}/pipeline`,{});
          toast(res.job?.created?'Конвейер поставлен в очередь':'Для этой версии уже запускалась обработка');
          await refresh();await openLead(id);
        }catch(e){toast(e.message,true);button.disabled=false;}
      });
      $('refresh-pipeline').addEventListener('click', async()=>{
        const reply=$('reply-text');
        const note=$('interaction-note');
        const editedReply=reply.value!==reply.defaultValue ? reply.value : null;
        const noteText=note.value;
        await openLead(id);
        if (state.current===id) {
          if (editedReply!==null) $('reply-text').value=editedReply;
          $('interaction-note').value=noteText;
        }
        await refresh();
      });
      (async()=>{
        try {
          const org=await getJson(`/api/v1/organizations/${item.organization_id}`);
          $('org-panel').innerHTML=`<div class="crm-top"><h3>${escapeHtml(org.name||'Организация не установлена')}</h3><span class="crm-status-pill">${org.verified_at?'Данные указаны':'Не проверено'}</span></div>
            <form id="org-form"><div class="crm-fields">
            <div><label class="fieldlabel">ИНН</label><input id="org-inn" class="input-field" value="${escapeHtml(org.inn||'')}" placeholder="10 или 12 цифр"></div>
            <div><label class="fieldlabel">ОКВЭД</label><input id="org-okved" class="input-field" value="${escapeHtml(org.okved||'')}" placeholder="Например, 62.01"></div>
            <div class="wide"><label class="fieldlabel">Отрасль</label><input id="org-sector" class="input-field" value="${escapeHtml(org.sector||'')}" placeholder="ЖКХ, торговля, франчайзи 1С…"></div>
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
            try{await patchJson(`/api/v1/organizations/${org.id}`,updates);toast('Профиль компании сохранён');await openLead(id)}catch(err){toast(err.message,true)}
          });
        } catch(err){if($('org-panel'))$('org-panel').textContent='Информация об организации недоступна';}
      })();
      async function loadHistory(){
        try {const results=await getJson(`/api/v1/leads/${item.id}/history`);
          const names={created:'Объявление получено',source_updated:'Объявление изменилось',status_changed:'Изменён статус',favorite_changed:'Избранное',pipeline_queued:'Обработка поставлена в очередь',analysis_completed:'Анализ выполнен',employer_enriched:'Карточка работодателя дополнена',enrichment_skipped:'Нет проверенных данных для обогащения',organization_verified:'Данные компании обновлены',interaction_added:'Записано взаимодействие',job_completed:'Этап завершён',job_failed:'Ошибка этапа',job_recovered:'Прерванный этап возвращён в очередь',job_skipped_stale:'Этап пропущен: объявление обновилось',draft_prepared:'Черновик подготовлен'};
          if($('history-list'))$('history-list').innerHTML=results.items.length?results.items.map(e=>`<div class="history-item"><div class="history-title">${escapeHtml(names[e.type]||e.type)}</div><div class="history-meta">${escapeHtml(e.created_at)} · ${escapeHtml(e.actor)}</div><div class="history-details">${escapeHtml(e.details?.note||e.details?.error|| (e.details?.stage ? 'Этап: '+e.details.stage : ''))}</div></div>`).join(''):'<p class="crm-muted">История пока пустая.</p>';
        }catch(e){if($('history-list'))$('history-list').textContent='Не удалось загрузить историю';}
      }
      loadHistory();
      $('interaction-form').addEventListener('submit',async e=>{e.preventDefault();
        try{await postJson(`/api/v1/leads/${item.id}/interactions`,{kind:$('interaction-kind').value,note:$('interaction-note').value});
          $('interaction-note').value='';await loadHistory();toast('Событие добавлено');}catch(err){toast(err.message,true)}
      });
      $('analyze-lead').addEventListener('click', async()=>{
        const button=$('analyze-lead');button.disabled=true;button.textContent='✦ Анализируем…';
        try {await postJson(`/api/leads/${item.id}/analyze`,{});await openLead(id);toast('Анализ готов. Проверьте черновик и факты.');}
        catch(e){toast(e.message,true);button.disabled=false;button.textContent='✦ Повторить анализ';}
      });
      $('favorite-lead').addEventListener('click',async()=>{
        try {await postJson(`/api/leads/${item.id}/favorite`, {value:!item.favorite});await openLead(id); await refresh();} catch(e){toast(e.message,true)}
      });
      $('copy-reply').addEventListener('click',async()=>{
        const text=$('reply-text').value;
        try {await navigator.clipboard.writeText(text);toast('Отклик скопирован. Проверьте его перед отправкой.')}catch(e){
          $('reply-text').select();document.execCommand('copy');toast('Текст выделен для копирования.');
        }
      });
      $('open-status').addEventListener('click',()=>{$('status-panel').classList.toggle('hidden')});
      $('status-select').addEventListener('change',async(e)=>{
        try{await postJson(`/api/leads/${item.id}/status`,{value:e.target.value});toast('Статус обновлён');await refresh();await openLead(id)}catch(err){toast(err.message,true)}
      });
    } catch(e){toast(e.message,true)}
  }
  async function openJobs(){
    showDialog('ОБРАБОТКА • JOBS','Очередь задач',`<p class="crm-muted">Этапы выполняются отдельно от импорта HH. Неудачные задачи можно повторить вручную.</p><div id="jobs-list">Загружаем…</div>`);
    try {const result=await getJson('/api/v1/jobs');
      $('jobs-list').innerHTML=result.items.length?result.items.map(job=>`<div class="crm-panel"><div class="crm-top"><h3>Лид #${job.lead_id} · ${escapeHtml(job.stage)}</h3><span class="crm-status-pill">${escapeHtml(jobStatuses[job.status]||job.status)}</span></div>
        <p class="crm-muted">Попытки: ${job.attempts} · ${escapeHtml(job.created_at)}</p>${job.error?`<p class="insight risk">${escapeHtml(job.error)}</p>`:''}
        ${job.status==='failed'?`<button class="btn btn-secondary retry-job" data-id="${job.id}">Повторить этап</button>`:''}</div>`).join(''):'<p class="crm-muted">Очередь пуста. Запусти обработку из карточки лида.</p>';
      document.querySelectorAll('.retry-job').forEach(button=>button.addEventListener('click',async()=>{
        try{await postJson(`/api/v1/jobs/${Number(button.dataset.id)}/retry`,{});toast('Этап снова в очереди');await openJobs()}catch(e){toast(e.message,true)}
      }));
    }catch(e){toast(e.message,true);if($('jobs-list'))$('jobs-list').textContent='Не удалось получить очередь';}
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
      try{const data=await postJson('/api/leads/import', {title:$('manual-title').value, employer:$('manual-employer').value,url:$('manual-url').value,description:$('manual-description').value});hideDialog();await refresh();await openLead(data.id);toast('Объявление добавлено')}
      catch(err){toast(err.message,true);submit.disabled=false}
    });
  }
  function openScan() {
    showDialog('ИСТОЧНИК • HEADHUNTER','Сканирование вакансий HH',`
      <div class="alert">HH может потребовать OAuth-токен и вернуть 403/CAPTCHA. Настройка выполняется локально через файл .env. Программа не обходит ограничения площадки.</div>
      <form id="scan-form" style="margin-top:25px"><div class="input-row"><label class="fieldlabel" for="scan-required">Обязательные слова (AND)</label><input class="input-field" id="scan-required" value="1С"></div>
      <div class="input-row"><label class="fieldlabel" for="scan-any">Любое из группы (OR)</label><input class="input-field" id="scan-any" value="ЖКХ, РКБ, Бухгалтерия, обработка"></div>
      <div class="input-row"><label class="fieldlabel" for="scan-project">Проектные слова (OR, необязательно)</label><input class="input-field" id="scan-project" value="проект, подработка, частичная занятость"></div>
      <div class="input-row"><label class="fieldlabel" for="scan-exclude">Исключить (NOT)</label><input class="input-field" id="scan-exclude" placeholder="Например, стажер"></div>
      <div class="input-row"><label class="fieldlabel"><input type="checkbox" id="scan-project-required"> Обязательно наличие проектных слов</label></div>
      <div class="input-row"><label class="fieldlabel"><input type="checkbox" id="scan-auto-pipeline"> Поставить найденные объявления в очередь ИИ-анализа</label></div>
      <div class="input-row"><label class="fieldlabel" for="scan-limit">Вакансий на запрос</label><select id="scan-limit" class="select-status"><option value="5">5 — быстрый тест</option><option value="12" selected>12 — обычный режим</option><option value="20">20 — расширенный</option></select></div>
      <p class="input-help">Получаем свежие вакансии за 7 дней и полное описание максимум 30 уникальных записей. Это поиск вакансий, не обязательно разовых заказов.</p>
      <button type="submit" class="btn btn-primary" style="width:100%">Начать сбор данных</button><p class="input-help hidden" id="scan-progress">Идёт получение данных HH. Не закрывайте окно до завершения.</p></form>`);
    $('scan-form').addEventListener('submit',async(e)=>{
      e.preventDefault();const submit=e.currentTarget.querySelector('button[type=submit]');submit.disabled=true;$('scan-progress').classList.remove('hidden');
      try{const filters={required:$('scan-required').value,any:$('scan-any').value,project:$('scan-project').value,exclude:$('scan-exclude').value,require_project:$('scan-project-required').checked};
        const result=await postJson('/api/v1/import/hh',{filters,limit:Number($('scan-limit').value),auto_pipeline:$('scan-auto-pipeline').checked});
        hideDialog();await refresh();toast(`Получено ${result.scanned} уникальных вакансий HH`);
      }catch(err){toast(err.message,true);$('scan-progress').textContent='Сбор не завершён: '+err.message}
      finally{submit.disabled=false}
    });
  }
  let searchTimer;
  $('query').addEventListener('input',e=>{clearTimeout(searchTimer);searchTimer=setTimeout(()=>{state.search=e.target.value;refresh()},230)});
  $('config-filter').addEventListener('change',e=>{state.config=e.target.value;refresh()});
  $('sort').addEventListener('change',e=>{state.sort=e.target.value;refresh()});
  document.querySelectorAll('.nav-button').forEach(button=>button.addEventListener('click',()=>{
    document.querySelectorAll('.nav-button').forEach(b=>{
      b.classList.toggle('active', b===button);
      b.setAttribute('aria-pressed', String(b===button));
    });
    state.tab=button.dataset.tab;refresh();
  }));
  $('lead-list').addEventListener('click',e=>{const row=e.target.closest('.lead-row');if(row)openLead(Number(row.dataset.id))});
  $('jobs-open').addEventListener('click',openJobs);
  $('import-open').addEventListener('click',openImport); $('scan-open').addEventListener('click',openScan);
  $('close-dialog').addEventListener('click',hideDialog);document.querySelector('.overlay-backdrop').addEventListener('click',hideDialog);
  document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!$('overlay').classList.contains('hidden'))hideDialog()});
  $('demo-seed').addEventListener('click',async()=>{try{await postJson('/api/demo/seed');await refresh();toast('Демо-объявления добавлены')}catch(e){toast(e.message,true)}});
  $('demo-clear').addEventListener('click',async()=>{if(!confirm('Удалить вымышленные демо-объявления? Реальные и вручную добавленные записи сохранятся.'))return;try{const x=await postJson('/api/demo/clear');await refresh();toast(`Удалено ${x.removed} демо-записей`)}catch(e){toast(e.message,true)}});
  $('export-button').addEventListener('click',()=>{$('export-menu').classList.toggle('hidden')});
  document.addEventListener('click',e=>{if(!e.target.closest('.drop-wrap'))$('export-menu').classList.add('hidden')});
  getJson('/api/ai/status').then(s=>{$('ai-state').textContent=s.enabled?'OpenRouter подключён':'Локальный анализ';}).catch(()=>{$('ai-state').textContent='Режим анализа не определён';});
  refresh();
})();
