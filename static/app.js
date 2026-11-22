(() => {
  'use strict';
  const state = {tab:'all', search:'', taskType:'all', config:'all', source:'all', project:'0', sort:'score', route:'feed', gate:'', reason:'', mode:'all', items:[], current:null};
  const modeKey = 'radar.workMode';
  try {const saved = localStorage.getItem(modeKey); if (['dev','cons'].includes(saved)) state.mode = saved;} catch {}
  let runtime = {};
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
  const modeButtons = [...$('work-mode').querySelectorAll('[data-mode]')];
  let modeCounts = null;
  const modeNames = {dev:'Разработка', cons:'Консультации', untyped:'Без типа'};
  function modeTitle(button) {
    const name = modeNames[button.dataset.mode] || button.dataset.mode;
    const total = modeCounts?.[button.dataset.mode];
    const rule = modeCounts?.preliminary?.[button.dataset.mode] ?? 0;
    const active = button.dataset.mode === state.mode;
    if (total != null) {
      return `${name}: ${total}${rule ? `, из них ${rule} определено по тексту без ИИ` : ''}` +
        (active ? ' · нажмите, чтобы сбросить режим' : '');
    }
    const hint = {dev:'Показать только задачи на разработку', cons:'Показать только консультации',
                  untyped:'Показать лиды без определённого типа работы'};
    return active
      ? `Сбросить режим ${button.dataset.mode.toUpperCase()}`
      : (hint[button.dataset.mode] || button.dataset.mode);
  }
  function syncMode() {
    for (const button of modeButtons) {
      const active = button.dataset.mode === state.mode;
      button.setAttribute('aria-pressed', String(active));
      button.title = modeTitle(button);
    }
  }
  syncMode();
  for (const button of modeButtons) button.addEventListener('click', () => {
    state.mode = state.mode === button.dataset.mode ? 'all' : button.dataset.mode;
    syncMode();
    try {localStorage.setItem(modeKey, state.mode);} catch {}
    if (state.tab === 'chat') selectTab('all'); else refresh();
    toast(state.mode === 'all' ? 'Показаны все задачи'
      : `Режим ${button.dataset.mode.toUpperCase()} · ${(modeNames[button.dataset.mode] || '').toLowerCase()}`);
  });
  const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const fmtDate = value => (value && /^\d{4}-\d{2}-\d{2}/.test(value)) ? value.slice(8,10)+'.'+value.slice(5,7)+'.'+value.slice(0,4) : 'без даты';
  const statuses = {new:'Новый',ready:'Готов к работе',contacted:'Был контакт',client:'Стал клиентом',failed_interview:'Не прошёл собеседование',no_response:'Игнорирует',rejected:'Не подходит',considering:'В работе (раньше)',applied:'Отклик отправлен (раньше)'};
  // Lifecycle labels: the reason a lead left the feed and the state of the publication on
  // the board. Kept next to `statuses` because they are shown together and never merged.
  const archiveReasons = {closed:'Снято заказчиком',expired:'Истёк срок',stale:'Устарел',rejected:'Отклонено',duplicate:'Дубль',manual:'Вручную',other:'Другое'};
  const sourceStatuses = {active:'Объявление на месте',closed:'Заказ закрыт',expired:'Срок истёк',unknown:'Актуальность не проверялась',unavailable:'Площадка недоступна — не закрытие'};
  const taskTypes = {development:'Разработка',consultation:'Консультация',other:'Другая задача',unclear:'Нужно уточнить'};
  let classifiedCount;
  let pipelineRevision;
  const pipelineStatuses = {unprocessed:'Не запущено',queued:'В очереди',processing:'Выполняется',ready:'Готово',review:'Нужна проверка',rejected:'Отклонён квалификацией',deferred:'Отложено до следующего прогона (дневной лимит)',failed:'Ошибка — этап можно повторить в очереди'};
  const jobStatuses = {queued:'В очереди',running:'Выполняется',completed:'Готово',deferred:'Отложено до следующего прогона (лимит)',failed:'Ошибка',skipped:'Пропущено по настройке',skipped_stale:'Пропущен: объявление обновилось'};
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
  async function deleteJson(url) {
    const r=await fetch(url,{method:'DELETE',cache:'no-store'});
    const data=await r.json();
    if(!r.ok){
      // 409 names what blocks the deletion: show it instead of a generic failure.
      const detail = Array.isArray(data.blockers) ? ` (${data.blockers.join('; ')})` : '';
      throw new Error((data.error||`Ошибка HTTP ${r.status}`)+detail);
    }
    return data;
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
  function rowHtml(item) {
    const task = taskTypes[item.effective_task_type ?? item.task_type];
    // `rule` means the type came from the local text rule, not from Jev or DeepSeek.
    const taskChip = task ? `<span class="chip task-chip"${item.task_kind_source === 'rule'
      ? ' title="Тип работы определён по тексту, без ИИ — предварительно"' : ''}>${escapeHtml(task)}${item.task_kind_source === 'rule' ? ' ≈' : ''}</span>` : '';
    const conf = (item.config_names || []).slice(0,2).map(badge).join('') || '<span class="muted-text">—</span>';
    // The feed is ordered by the explainable score; the old heuristic stays as a fallback
    // for a database that has not been rescored yet.
    const ranking = item.ranking || {};
    const score = ranking.score ?? item.commercial?.attractiveness ?? item.score;
    let scoreClass = score>=60?'':score>=40?'score-mid':'score-low';
    const scoreTitle = ranking.explanation
      ? `Почему ${Number.isFinite(score) ? score : '—'}/100: ${ranking.explanation}`
      : 'Оценка не рассчитана';
    const gateChip = ranking.gate
      ? `<span class="chip gate-chip" title="Не проходит в основную ленту">${escapeHtml(ranking.gate_label || ranking.gate)}</span>` : '';
    // A hand-restored lead stays in the feed with its reason visible: the chip says the
    // decision was the operator's, not the rule's.
    const overrideChip = ranking.override
      ? `<span class="chip override-chip" title="Возвращён в ленту вручную: отбор исключал его по причине «${escapeHtml(ranking.gate_label || ranking.gate)}»">возвращён вручную</span>` : '';
    // «Успеть сейчас»: дедлайн ближе суток и мало предложений — такие заказы уходят первыми.
    const urgentChip = item.urgent
      ? `<span class="chip urgent-chip" title="${escapeHtml(item.urgent.reason)}">Успеть сейчас</span>` : '';
    // Lifecycle chips: why the lead is in the archive, whether the board refused the card
    // (which is *not* a closure), and whether the operator pinned it to the feed.
    const archive = item.archive || {};
    const archiveChip = archive.archived
      ? `<span class="chip archive-chip" title="В архиве с ${escapeHtml(archive.archived_at || '')}">${escapeHtml(archiveReasons[archive.reason] || 'Архив')}</span>` : '';
    const closedChip = archive.source_status === 'closed'
      ? '<span class="chip closed-chip" title="Площадка сообщила, что заказ закрыт">закрыт на площадке</span>' : '';
    const unavailableChip = archive.source_status === 'unavailable'
      ? '<span class="chip unavailable-chip" title="Площадка не отдала страницу: это не признак закрытия">источник недоступен</span>' : '';
    const keepChip = archive.keep_active
      ? '<span class="chip keep-chip" title="Закреплён в ленте: политика 7 дней его не архивирует">закреплён</span>' : '';
    let sourceTag = item.demo ? 'ДЕМО' : sources[item.source];
    return `<button class="lead-row" data-id="${item.id}" aria-label="Открыть: ${escapeHtml(item.title)}">
      <span class="lead-info"><span class="lead-title" title="${escapeHtml(item.title)}">${escapeHtml(item.title)}</span><span class="lead-meta">${sourceTag ? `<span class="${item.demo ? 'lead-demo' : ''}">${escapeHtml(sourceTag)}</span><span class="tiny-sep"></span>` : ''}${item.employer ? `<span>${escapeHtml(item.employer)}</span><span class="tiny-sep"></span>` : ''}<span class="lead-date">${fmtDate(item.published_at)}</span>${task ? taskChip : ''}${urgentChip}${gateChip}${overrideChip}${archiveChip}${closedChip}${unavailableChip}${keepChip}</span></span>
      <span class="config-col">${conf}</span><span class="score-col"><span class="score-pill ${scoreClass}" title="${escapeHtml(scoreTitle)}">${Number.isFinite(score) ? `${score}<span class="score-max">/100</span>` : '—'}</span></span>
      <span class="status-col"><span class="status status-${escapeHtml(item.status)}">${statuses[item.status]||'Новый'}</span></span><span class="lead-arrow" aria-hidden="true">↗</span></button>`;
  }
  async function refresh(append=false) {
    if (state.tab === 'chat') return;
    const request = ++refreshId;
    const q = new URLSearchParams({q:state.search, status:state.tab, config:state.config, source:state.source,
      project:state.project, task_type:state.taskType, sort:state.sort, route:state.route, gate:state.gate, reason:state.reason, work_mode:state.mode, counts:'1', limit:pageSize, offset:append?state.items.length:0});
    const more = $('load-more');
    more.disabled = true;
    try {
      const [leads, stats] = await Promise.all([getJson('/api/leads?'+q), getJson('/api/stats')]);
      if (request !== refreshId) return;
      classifiedCount = stats.classified;
      pipelineRevision = stats.revision;
      state.items=append ? state.items.concat(leads.items) : leads.items;
      const counts = leads.counts || stats;
      $('stat-total').textContent=counts.total;
      $('stat-promising').textContent=counts.promising;
      $('stat-projects').textContent=counts.projects;
      // The tab counter is the size of the base, not of the current filter: otherwise the
      // archive tab would claim «Все лиды 96» while the base holds 337.
      // The tab lists the feed, so its counter is the feed size; the whole base stays in
      // the title, and the archive keeps its own tab (QA M4).
      $('nav-total').textContent=stats.feed ?? stats.total;
      $('nav-total').title=`В базе ${stats.total}, в ленте ${stats.feed ?? '—'}`;
      $('nav-promising').textContent=counts.promising;
      $('nav-archive').textContent=stats.archived ?? '—';
      modeCounts = counts.modes
        ? {dev: counts.modes.dev ?? 0, cons: counts.modes.cons ?? 0, untyped: counts.untyped ?? 0,
           preliminary: counts.modes_preliminary || {}}
        : null;
      // `modes` carries DEV/CONS; untyped rows are counted next to it (QA M1).
      for (const mode of ['dev','cons']) $('count-'+mode).textContent = counts.modes?.[mode] ?? '—';
      $('count-untyped').textContent = counts.untyped ?? '—';
      syncMode();
      $('queue-count').textContent=`Очередь: ${stats.queued_jobs ?? 0}`;
      const ttfr = stats.outreach?.ttfr_top10;
      const ttfrNote = ttfr?.samples ? ` · TTFR топ-10: ${Number(ttfr.median_hours).toLocaleString('ru-RU')} ч` : '';
      $('commercial-stats').textContent = runtime.mvp ? `Уникальные: ${stats.unique_leads} · REVIEW: ${stats.decisions?.REVIEW || 0} · REJECT: ${stats.decisions?.REJECT || 0} · Досье: ${stats.dossiers} · Выиграно за 7 дней: ${stats.outcomes?.events?.won?.leads || 0}${ttfrNote}` : '';
      $('results-count').textContent=`(${counts.matched ?? state.items.length})`;
      $('demo-indicator').textContent=stats.demo ? `${stats.demo} демонстрационных объявлений — не реальные заказы` : '';
      const rows = leads.items.map(rowHtml).join('');
      if (append) $('lead-list').insertAdjacentHTML('beforeend', rows);
      else if (rows) $('lead-list').innerHTML=rows;
      else {
        // A search with no hits is not «the CONS mode is empty»: the hint must name the
        // query that produced it, otherwise the user is told about a mode they never chose
        // (QA D-6).
        const query = (state.search || '').trim();
        const hint = query
          ? `По запросу «${query}» ничего не найдено. Измените запрос или сбросьте фильтры.`
          : state.route === 'archive'
            ? (state.reason
              ? `В архиве нет записей с причиной «${archiveReasons[state.reason] || state.reason}». Сбросьте фильтр причины.`
              : 'Архив пуст. Сюда уходят закрытые и устаревшие объявления, а также всё, что вы архивировали вручную.')
          : state.mode === 'all'
            ? 'Измените фильтры, загрузите заказы или добавьте объявление вручную.'
            : `В режиме ${state.mode.toUpperCase()} пока нет подходящих задач. Тип работы берётся из досье DeepSeek, классификации Jev или, если ИИ ещё не запускался, из текста объявления (помечено ≈).`;
        $('lead-list').innerHTML=`<div class="empty-state"><h3>Ничего не найдено</h3><p>${escapeHtml(hint)}</p><div id="empty-warnings"></div>${
          query ? '<button class="btn btn-secondary" id="empty-reset-search">Сбросить поиск</button>'
          : state.route === 'archive' ? '<button class="btn btn-secondary" id="empty-reset-reason">Показать весь архив</button>'
          : state.mode === 'all' ? '<button class="btn btn-secondary" id="empty-import">+ Добавить объявление</button>'
            : '<button class="btn btn-secondary" id="empty-reset-mode">Показать все задачи</button>'}</div>`;
        renderEmptyWarnings();
        $('empty-reset-reason')?.addEventListener('click', () => {
          state.reason = '';
          $('reason-filter').value = '';
          refresh();
        });
        if (query) $('empty-reset-search')?.addEventListener('click', () => {
          state.search = '';
          const input = $('query');
          if (input) input.value = '';
          refresh();
        });
        if (!query && state.mode === 'all') $('empty-import')?.addEventListener('click', openImport);
        // A mode saved in localStorage must never trap the feed behind an empty result.
        $('empty-reset-mode')?.addEventListener('click', () => {
          state.mode = 'all';
          try {localStorage.setItem(modeKey, 'all');} catch {}
          syncMode(); refresh();
        });
      }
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
      const sameLead = state.current === id;
      const body = $('drawer-content');
      const activeTab = sameLead ? body.querySelector('[aria-selected="true"]')?.dataset.section : 'overview';
      const opened = sameLead ? [...body.querySelectorAll('details[open][id]')].map(el=>el.id) : [];
      const scrollPosition = sameLead ? body.scrollTop : 0;
      const focusId = sameLead ? document.activeElement?.id : '';
      const reply = $('reply-text');
      const editedReply = sameLead && reply.value !== reply.defaultValue ? reply.value : null;
      const noteText = sameLead ? $('interaction-note').value : '';
      const noteKind = sameLead ? $('interaction-kind').value : 'note';
      const consultQuestion = sameLead ? $('consult-question').value : '';
      const consultAnswer = sameLead ? $('consult-answer').textContent : '';
      const orgDraft = sameLead ? [...body.querySelectorAll('#org-form input')]
        .filter(input=>input.value !== input.defaultValue).map(input=>[input.id,input.value]) : [];
      const link = safeUrl(item.url);
      const ai = item.ai_analysis || {};
      const deep = item.dossier || {};
      const jev = item.qualification?.value;
      const jevModel = item.qualification?.model;
      const classification = item.commercial_classification?.values || {};
      const priorities = item.priorities || {};
      const check = item.validation || {};
      const natureLabels = {CLIENT_PROJECT:'Заказ на проект',EMPLOYMENT_VACANCY:'Штатная вакансия',SERVICE_OFFER:'Предложение услуг',ADVERTISEMENT:'Реклама',OTHER:'Другое',UNKNOWN:'Не определено'};
      const workLabels = {PROJECT_DEVELOPMENT:'Разработка проекта',CUSTOMIZATION:'Доработка',INTEGRATION:'Интеграция или обмен',CONFIGURATION:'Настройка',CONSULTATION:'Консультация',SUPPORT:'Сопровождение',OTHER:'Другое'};
      const dimensionLabels = {TECHNICAL_FIT:'Техническое соответствие',COMMERCIAL_VALUE:'Коммерческая ценность',URGENCY:'Срочность',INFORMATION_RELIABILITY:'Надёжность сведений'};
      const percent = v => Number.isFinite(v) ? `${Math.round(v * 100)}%` : '—';
      const distribution = name => Object.entries(jev?.evidence?.[name]?.probabilities || {})
        .map(([label, value]) => `${label}: ${percent(value)}`).join(' · ');
      const commercial = item.commercial || {};
      const rubric = {team_fit:'Соответствие команде',feasibility:'Выполнимость',profit:'Потенциальная прибыль',housing:'ЖКХ',freshness:'Свежесть',urgency:'Срочность по сроку',delegation:'Делегирование',clarity:'Ясность ТЗ',customer:'Надёжность заказчика',repeatability:'Повторные задачи',product:'Тиражирование'};
      const intakeReasons = {'1c_ecosystem':'Признаки экосистемы 1С',related_scope:'Смежная задача',work_signal:'Есть признаки запрошенной работы',offer_or_rental_title:'Заголовок похож на предложение услуг, продажу или аренду',housing_signal:'Признаки ЖКХ / РКБ',specialized_source:'Профильный источник',no_work_or_ecosystem_signal:'Нет признаков работы или экосистемы 1С',search_terms_match:'Совпадение с поисковыми терминами',configured_exclusion_is_context_only:'Исключение учтено только как контекст'};
      const range = (values, unit) => values?.length === 2 ? values.map(v=>Number(v).toLocaleString('ru-RU')).join(' – ') +' '+unit : 'Неизвестно';
      const links = (item.publications || []).filter(p=>safeUrl(p.url));
      const hasAI = Boolean(item.ai_updated && ai.summary);
      const sections = {overview:'Обзор', review:'Разбор', reply:'Отклик'};
      const tabs = Object.entries(sections).map(([section,label])=>`<button type="button" role="tab"
        id="tab-${section}" data-section="${section}" aria-controls="panel-${section}">${label}</button>`).join('');
      const source = item.source === 'openradar' ? orderHost(link) || sources.openradar : sources[item.source] || item.source;
      const overline = [item.demo ? 'Демо' : source, item.published_at && fmtDate(item.published_at),
        item.urgent ? '⚡ Успеть сейчас' : ''].filter(Boolean).join(' · ');
      const description = item.description?.trim() || 'Описание не указано.';
      const preview = description.replace(/\s+/g,' ').slice(0,320).replace(/\s+\S*$/, '');
      // Explainability: every factor that produced the position is shown with its weight
      // and its contribution, so the user can see the logic and dispute it.
      const ranking = item.ranking || {};
      const rankingFactors = (ranking.factors || []).filter(f => f.known);
      const rankingSummary = ranking.override
        ? `Возвращён вручную в ленту · отбор: ${escapeHtml(ranking.gate_label || ranking.gate)} · скор ${Number(ranking.score)}/100`
        : ranking.gate
          ? `Почему не в ленте · ${escapeHtml(ranking.gate_label || ranking.gate)} · скор ${Number(ranking.score)}/100`
          : `Почему наверху · ${Number(ranking.score)}/100`;
      // The one manual path out of the audit: explicit, confirmed, and reversible. The
      // reason stays in `rank_gate`, so nothing about the rule is rewritten here.
      // A lead the team rejected (REJECT) does not return by this button: the qualification
      // decision is separate, and the card says so instead of offering a failing action.
      const rejected = item.route === 'REJECT';
      const gateAction = runtime.mvp && !runtime.read_only && !item.demo
        ? (ranking.override
          ? '<button type="button" id="gate-remove" class="btn btn-secondary">Убрать из ленты</button>'
          : ranking.gate && !rejected
            ? '<button type="button" id="gate-restore" class="btn btn-secondary">Вернуть в ленту</button>'
            : '')
        : '';
      // Lifecycle: the archive decision and the «закрепить» flag are two independent
      // actions (owner's clarification У1). «Вернуть в ленту» from the audit does not pin
      // the lead: the 7-day policy keeps applying unless it is pinned, in a CRM status or
      // a favourite.
      const archive = item.archive || {};
      const lifecycleInfo = `<p class="crm-muted">Актуальность объявления: ${escapeHtml(sourceStatuses[archive.source_status] || archive.source_status || 'не проверялась')}`
        + `${archive.last_checked_at ? ` · проверено ${escapeHtml(archive.last_checked_at)}` : ' · ссылка ещё не проверялась'}`
        + `${archive.closed_at ? ` · закрыто ${escapeHtml(archive.closed_at)}` : ''}`
        + `${archive.archived ? ` · в архиве с ${escapeHtml(archive.archived_at)} · причина: ${escapeHtml(archiveReasons[archive.reason] || archive.reason)}` : ''}`
        + `${archive.keep_active ? ' · закреплён в ленте' : ''}</p>`;
      const lifecycleActions = runtime.mvp && !runtime.read_only && !item.demo
        ? (archive.archived
          ? '<button type="button" id="archive-restore" class="btn btn-secondary">Вернуть в ленту</button>'
            + '<button type="button" id="lead-delete" class="btn btn-secondary danger-link">Удалить окончательно</button>'
          : `<label class="lead-status">Архивировать <select id="archive-reason" aria-label="Причина архива">${Object.entries(archiveReasons).map(([key,label])=>`<option value="${key}" ${key==='manual'?'selected':''}>${label}</option>`).join('')}</select></label>`
            + '<button type="button" id="archive-lead" class="btn btn-secondary">В архив</button>')
          + `<button type="button" id="keep-toggle" class="btn btn-secondary">${archive.keep_active ? 'Снять закрепление' : 'Закрепить в ленте'}</button>`
        : '';
      const rankingBlock = ranking.score != null ? `<details class="lead-disclosure"${ranking.gate ? ' open' : ''}>
        <summary>${rankingSummary}</summary>
        ${ranking.override ? `<p class="crm-muted">Решение принято вручную${ranking.override_at ? ' ' + escapeHtml(ranking.override_at) : ''}: причина исключения сохранена в истории и в аудите.</p>` : ''}
        ${ranking.gate && rejected && !ranking.override ? '<p class="crm-muted">Лид отклонён решением команды (REJECT). Чтобы вернуть его в ленту, сначала измените решение в разделе «Разбор».</p>' : ''}
        <p>${escapeHtml(ranking.explanation || 'Нет данных для объяснения')}</p>
        <ul class="ranking-factors">${rankingFactors.map(f => `<li><span>${escapeHtml(f.label)}</span> <span class="muted-text">вес ${f.weight}</span> <span>${f.value == null ? 'нет данных' : f.value}</span> <strong>${f.contribution > 0 ? '+' : ''}${Math.round(f.contribution)}</strong></li>`).join('')}</ul>
        <p class="crm-muted">Веса ${escapeHtml(ranking.version || '')} · неизвестный фактор не обнуляет оценку, его вес перераспределяется.</p>
      </details>` : '';
      const longDescription = description.length > 420 || description.split('\n').length > 6;
      const facts = [
        ['Тип задачи',taskTypes[item.effective_task_type ?? item.task_type]
          ? taskTypes[item.effective_task_type ?? item.task_type] +
            (item.task_kind_source === 'rule' ? ' (по тексту, без ИИ)' : '') : ''],
        ['Заказчик',item.employer],
        [item.classification_verified ? 'Теги проверены ИИ' : 'Предварительные теги',
          (item.config_names || []).join(', ') || (item.classification_verified ? 'Без тегов' : '')],
        ['Тип конфигурации',item.config_kind !== 'Не определено' && item.config_kind],
        ['Формат',item.employment || (item.project_type !== 'Не подтверждено' && item.project_type)],
        ['Объём',item.complexity],
        ['Обнаружено',item.first_seen], ['Срок',item.deadline],
      ].filter(([,value])=>value);
      function findings(label, ...groups) {
        const values = [...new Set(groups.flat().filter(Boolean))];
        return values.length ? `<section class="lead-findings"><h3>${label}</h3><ul>${values.map(value=>`<li>${escapeHtml(value)}</li>`).join('')}</ul></section>` : '';
      }
      showDialog(overline,item.title.replace(titlePrice,'').trim() || item.title,`
        <div class="lead-bar"><div class="lead-tabs" role="tablist" aria-label="Разделы карточки">${tabs}</div>
          <button type="button" id="favorite-lead" class="star-btn ${item.favorite?'liked':''}" aria-label="Избранное" aria-pressed="${Boolean(item.favorite)}" title="Избранное">${item.favorite?'★':'☆'}</button></div>
        <section id="panel-overview" role="tabpanel" aria-labelledby="tab-overview" class="lead-pane">
          <dl class="lead-metrics"><div><dt>${item.employment === 'Фриланс-заказ' ? 'Бюджет' : 'Оплата'}</dt>
            <dd>${escapeHtml(salaryAmount(item) || (item.employment === 'Фриланс-заказ' ? 'Не указан' : 'Не указана'))}</dd></div>
            <div><dt>${ranking.score != null ? 'Оценка для команды' : (item.route ? 'Привлекательность' : 'Оценка Radar')}</dt><dd class="lead-rating">${scoreMarkup(ranking.score ?? (item.route ? commercial.attractiveness : item.score))}</dd></div></dl>
          ${rankingBlock}
          ${lifecycleInfo}
          <div class="lead-controls">
            ${link ? `<a class="btn btn-primary" href="${escapeHtml(link)}" target="_blank" rel="noopener noreferrer">Открыть объявление ↗</a>` : ''}
            ${gateAction}
            ${lifecycleActions}
            <label class="lead-status">Статус <select id="status-select" aria-label="Статус лида">${Object.entries(statuses).map(([k,v])=>`<option value="${k}" ${item.status===k?'selected':''}>${v}</option>`).join('')}</select></label>
          </div>
          <h3>${item.description_excerpt ? 'Краткое описание' : 'Задача'}</h3>
          ${longDescription ? `<details id="lead-description" class="lead-description"><summary><span class="lead-preview">${escapeHtml(preview)}…</span><span class="read-more">Читать полностью</span><span class="read-less">Свернуть описание</span></summary><div class="detail-text">${escapeHtml(description)}</div></details>` : `<div class="detail-text">${escapeHtml(description)}</div>`}
          <dl class="lead-facts">${facts.map(([label,value])=>`<div><dt>${label}</dt><dd>${escapeHtml(value)}</dd></div>`).join('')}</dl>
          ${links.length > 1 || item.master_id !== item.id || item.duplicate_candidates?.length ? `<details class="lead-disclosure"><summary>Источники и совпадения</summary><p>Основная карточка: #${Number(item.master_id || item.id)}</p><ul>${links.map(p=>`<li><a href="${escapeHtml(safeUrl(p.url))}" target="_blank" rel="noopener noreferrer">${escapeHtml(sources[p.source] || p.source)}</a> · ${fmtDate(p.published_at)}</li>`).join('')}${(item.duplicate_candidates || []).map(p=>`<li>Возможное совпадение: #${Number(p.id)} · ${escapeHtml(p.reason)}</li>`).join('')}</ul></details>` : ''}
          <details id="lead-company" class="lead-disclosure"><summary>Реквизиты заказчика</summary><div id="org-panel"><p class="crm-muted">Загружаем профиль…</p></div></details>
        </section>
        <section id="panel-review" role="tabpanel" aria-labelledby="tab-review" class="lead-pane" hidden>
          ${item.intake?.decision ? `<details class="lead-disclosure"><summary>Первичный отбор · ${escapeHtml(({candidate:'Кандидат',scan_quota:'Сохранено сверх лимита очереди',no_signal:'Не поставлено в очередь'})[item.intake.decision])}</summary><ul>${(item.intake.reasons || []).map(reason=>`<li>${escapeHtml(intakeReasons[reason] || reason)}</li>`).join('')}</ul></details>` : ''}
          ${item.route ? `<div class="lead-verdict"><strong>${escapeHtml(item.route)}</strong> · ${escapeHtml(item.qualification?.reason)}<p>${escapeHtml(deep.summary)}</p></div>
          <dl class="lead-facts"><div><dt>Достоверность / покрытие</dt><dd>${commercial.confidence ?? '—'}/100 · ${commercial.coverage ?? '—'}%</dd></div><div><dt>Срочность</dt><dd>${commercial.urgency ?? '—'}/100</dd></div>
          <div><dt>Возраст</dt><dd>${commercial.age_hours ?? '—'} ч</dd></div><div><dt>Трудозатраты (оценка)</dt><dd>${deep.estimated_hours ? range([deep.estimated_hours.min,deep.estimated_hours.max],'ч') : 'Неизвестно'} · ${escapeHtml(deep.estimated_hours?.reason)}</dd></div>
          <div><dt>Себестоимость</dt><dd>${range(commercial.cost_rub,'₽')}${commercial.hourly_cost_rub ? ' · ставка '+Number(commercial.hourly_cost_rub)+' ₽/ч' : ''}</dd></div><div><dt>Потенциальная прибыль</dt><dd>${range(commercial.profit_rub,'₽')}</dd></div>
          <div><dt>Рекомендация</dt><dd>${escapeHtml(({respond:'Откликнуться',review:'Уточнить',decline:'Не откликаться'})[deep.recommendation] || 'Проверить вручную')}</dd></div><div><dt>Конфигурация, версия платформы</dt><dd>${escapeHtml([deep.configuration,deep.platform_version].filter(x=>x && x!=='unknown').join(' · ') || 'Неизвестны')}</dd></div></dl>
          <details class="lead-disclosure"><summary>Из чего сложилась оценка</summary><ul>${Object.entries(commercial.factors || {}).map(([k,v])=>`<li>${escapeHtml(rubric[k] || k)}: ${v.value ?? 'нет данных'} (вес ${v.weight}%)</li>`).join('')}</ul></details>` : ''}
          ${jev && jevModel ? `<details id="jev-details" class="lead-disclosure"><summary>Квалификация Jev</summary>
          <p>${escapeHtml(jevModel)} · ${escapeHtml(item.automatic_route)}</p>
          <dl class="lead-facts"><div><dt>Признаки 1С (Noul)</dt><dd>${percent(jev.one_c)}</dd></div>
          <div><dt>Конфигурация и категория (Choice)</dt><dd>${escapeHtml(jev.configuration)} · ${escapeHtml(jev.category)}</dd></div>
          <div><dt>Распределение по конфигурациям</dt><dd>${escapeHtml(distribution('configuration') || '—')}</dd></div>
          <div><dt>Соответствие профилю (Score)</dt><dd>${percent(jev.preliminary_score / 100)} · уверенность ${percent(jev.confidence)}</dd></div>
          <div><dt>Распределение по уровням</dt><dd>${escapeHtml(distribution('fit') || '—')}</dd></div></dl></details>` : ''}
          ${classification.nature ? `<details id="intelligence-details" class="lead-disclosure"><summary>Коммерческая классификация Jev</summary>
          <p><strong>${escapeHtml(natureLabels[classification.nature] || classification.nature)}</strong> · релевантность ${classification.relevance ?? 'Неизвестно'}/100 · уверенность ${percent(classification.confidence)}</p>
          <p>${Object.entries(classification.work_types || {}).filter(([,value])=>value>=.5).map(([key,value])=>`${escapeHtml(workLabels[key] || key)}: ${percent(value)}`).join(' · ') || 'Виды работ не определены'}</p>
          ${(item.commercial_classification.evidence || []).length ? `<ul>${item.commercial_classification.evidence.map(quote=>`<li>«${escapeHtml(quote)}»</li>`).join('')}</ul>` : ''}
          ${item.commercial_classification.explanation ? `<p class="crm-muted">${escapeHtml(item.commercial_classification.explanation)}</p>` : ''}</details>` : ''}
          ${Object.keys(priorities.dimensions || {}).length ? `<details class="lead-disclosure"><summary>Коммерческий приоритет</summary>
          <dl class="lead-facts">${Object.entries(priorities.dimensions).map(([key,value])=>`<div><dt>${escapeHtml(dimensionLabels[key] || key)}</dt><dd>${value.value ?? 'Неизвестно'} · вес ${value.weight}</dd></div>`).join('')}</dl>
          <p>Итоговый приоритет: ${priorities.overall ?? 'Неизвестно'}/100</p></details>` : ''}
          ${(check.issues || []).length || (check.warnings || []).length ? `<details class="lead-disclosure"><summary>Проверка выводов модели</summary>
          ${(check.issues || []).map(issue=>`<p>${escapeHtml(issue)}</p>`).join('')}${(check.warnings || []).map(warning=>`<p class="crm-muted">${escapeHtml(warning)}</p>`).join('')}</details>` : ''}
          ${runtime.mvp && !item.demo ? `<label>Решение команды <select id="review-route" aria-label="Решение команды">${[['','По автоматической оценке'],['KEEP','Оставить'],['REVIEW','Нужна проверка'],['REJECT','Отклонить']].map(([key,label])=>`<option value="${key}" ${key===item.manual_route?'selected':''}>${label}</option>`).join('')}</select></label>` : ''}
          ${deep.problem ? `<p><strong>Проблема заказчика:</strong> ${escapeHtml(deep.problem)}</p>` : ''}
          ${deep.expected_result || deep.deliverable ? `<p><strong>Ожидаемый результат:</strong> ${escapeHtml(deep.expected_result || deep.deliverable)}</p>` : ''}
          ${deep.fit_reason ? `<p><strong>Оценка соответствия:</strong> ${escapeHtml(deep.fit_reason)}</p>` : ''}
          ${deep.budget ? `<p><strong>Бюджет по тексту:</strong> ${Number(deep.budget.amount).toLocaleString('ru-RU')} ${escapeHtml(deep.budget.currency || '')}${deep.budget.quote ? ` · «${escapeHtml(deep.budget.quote)}»` : ''}</p>` : ''}
          ${deep.deadline ? `<p><strong>Срок по тексту:</strong> ${escapeHtml(deep.deadline.text || '')}${deep.deadline.quote ? ` · «${escapeHtml(deep.deadline.quote)}»` : ''}</p>` : ''}
          ${deep.scope?.size && deep.scope.size !== 'unknown' ? `<p><strong>Объём:</strong> ${escapeHtml(({small:'небольшой',medium:'средний',large:'крупный'})[deep.scope.size] || deep.scope.size)}${deep.scope.reason ? ` · ${escapeHtml(deep.scope.reason)}` : ''}</p>` : ''}
          ${Number.isFinite(deep.confidence) ? `<p><strong>Уверенность досье:</strong> ${Math.round(deep.confidence*100)}%</p>` : ''}
          ${findings('API и протоколы',deep.api_protocols)}${findings('Ограничения системы',deep.constraints)}${findings('Внешние системы',deep.external_systems)}${findings('Направления',commercial.opportunities)}${findings('Факты (цитаты)',deep.facts)}${findings('Предположения',deep.assumptions)}${findings('Неизвестные сведения',deep.unknowns)}${findings('Навыки',deep.required_skills)}
          ${hasAI ? `<div class="lead-verdict"><strong>${escapeHtml(ai.fit || 'Оценка')}</strong><p>${escapeHtml(ai.summary)}</p>${ai.fit_reason ? `<p>${escapeHtml(ai.fit_reason)}</p>` : ''}</div>` : ''}
          ${findings('Что уточнить',deep.questions,ai.questions,item.questions)}
          ${findings('Риски',deep.risks,ai.risks,item.risks)}
          ${findings('Почему подходит',item.reasons)}
          ${findings('Потребности заказчика',ai.client_needs)}
          <details id="lead-processing" class="lead-disclosure"><summary>Обработка и анализ</summary>
            <p class="lead-pipeline-status">Состояние обработки · <strong id="pipeline-state">${escapeHtml(pipelineStatuses[item.pipeline_state]||pipelineStatuses.unprocessed)}</strong></p>
            <ol class="lead-steps" aria-label="Порядок обработки">${runtime.mvp && !item.demo ? '<li data-stage="qualify">Квалификация</li><li data-stage="deep">Глубокий анализ</li><li data-stage="enrich">Данные компании</li>' : '<li data-stage="analyze">Анализ</li><li data-stage="enrich">Данные компании</li><li data-stage="draft">Черновик</li>'}</ol>
            <div class="drawer-actions"><button id="queue-lead" class="btn btn-primary">Запустить обработку</button><button id="refresh-pipeline" class="btn btn-secondary">Обновить</button></div>
            <div class="lead-model"><button id="analyze-lead" class="btn btn-secondary">Только облачный анализ</button>
            <p class="input-help">Текст объявления и название компании передаются настроенному провайдеру ИИ.</p>
            ${hasAI ? `<p class="input-help">${escapeHtml(item.ai_model)} · ${escapeHtml(item.ai_updated)}${ai.confidence ? ' · Уверенность: '+escapeHtml(ai.confidence) : ''}${ai.configuration_kind && ai.configuration_kind !== 'Неизвестно' ? ' · '+escapeHtml(ai.configuration_kind) : ''}</p>` : ''}</div>
          </details>
          <details id="lead-consult" class="lead-disclosure"><summary>Консультация по объявлению</summary>
            <form id="consult-form"><label class="fieldlabel" for="consult-question">Вопрос</label><textarea class="reply-field" id="consult-question" maxlength="1500" required></textarea>
            <p class="input-help">Вопрос и текст объявления передаются настроенному провайдеру ИИ.</p>
            <button class="btn btn-secondary" type="submit">Спросить консультанта</button><div class="detail-text" id="consult-answer" role="status"></div></form>
          </details>
        </section>
        <section id="panel-reply" role="tabpanel" aria-labelledby="tab-reply" class="lead-pane" hidden>
          ${item.urgent ? `<p class="urgent-note">⚡ Успеть сейчас: ${escapeHtml(item.urgent.reason)}. Отклик уже собран — проверьте и отправьте вручную.</p>` : ''}
          <label class="fieldlabel" for="reply-text">Черновик отклика под этот заказ</label>
          <textarea class="reply-field lead-draft" id="reply-text">${escapeHtml(item.draft_text || item.reply)}</textarea>
          <div class="drawer-actions"><button id="copy-reply" class="btn btn-primary">Копировать отклик</button>
            ${link ? `<a class="btn btn-secondary" href="${escapeHtml(link)}" target="_blank" rel="noopener noreferrer">Открыть заказ на площадке ↗</a>` : ''}
            ${item.demo ? '' : '<button id="mark-outreach" class="btn btn-secondary">Отметить: откликнулся</button>'}</div>
          <p class="crm-help">Radar готовит текст и фиксирует время отклика. Сообщение заказчику отправляете вы сами — автоматической отправки нет.</p>
          <div class="drawer-actions"><button id="generate-draft" class="btn btn-secondary">Пересобрать отклик по ТЗ</button></div>
          ${runtime.mvp && !item.demo ? `<details class="lead-disclosure"><summary>Зафиксировать коммерческий результат</summary><form id="commercial-form"><select id="commercial-kind" aria-label="Событие"><option value="sent">Отклик отправлен вручную</option><option value="response">Получен ответ</option><option value="won">Заказ получен</option><option value="payment">Получена оплата</option><option value="cost">Себестоимость</option><option value="time">Затраченное время</option></select>
          <input id="commercial-value" class="input-field" type="number" min="0.01" step="0.01" aria-label="Сумма в рублях или время в минутах" placeholder="Сумма, ₽ / время, мин" hidden><button type="submit" class="btn btn-secondary">Зафиксировать</button></form></details>` : ''}
          <details id="lead-history" class="lead-disclosure"><summary>История и заметки</summary>
            <form id="interaction-form"><div class="crm-fields"><div><label class="fieldlabel" for="interaction-kind">Действие</label>
            <select class="select-status" id="interaction-kind"><option value="note">Заметка</option><option value="message">Сообщение</option><option value="call">Звонок</option><option value="meeting">Встреча</option><option value="email">Письмо</option><option value="proposal">Предложение</option></select></div>
            <div class="wide"><label class="fieldlabel" for="interaction-note">Что произошло</label><textarea class="reply-field" id="interaction-note" maxlength="4000" required></textarea></div></div>
            <button type="submit" class="btn btn-secondary">Записать в историю</button></form><div id="history-list" class="crm-muted">Загружаем историю…</div>
          </details>
        </section>`);
      state.current=item.id;
      const tabButtons = [...body.querySelectorAll('[role="tab"]')];
      function selectSection(section) {
        for (const tab of tabButtons) {
          const selected = tab.dataset.section === section;
          tab.setAttribute('aria-selected', String(selected));
          tab.tabIndex = selected ? 0 : -1;
          $(tab.getAttribute('aria-controls')).hidden = !selected;
        }
        body.scrollTop = 0;
      }
      selectSection(activeTab || 'overview');
      for (const [index,tab] of tabButtons.entries()) {
        tab.addEventListener('click',()=>selectSection(tab.dataset.section));
        tab.addEventListener('keydown',event=>{
          const n = tabButtons.length;
          const next = {ArrowLeft:(index+n-1)%n, ArrowRight:(index+1)%n, Home:0, End:n-1}[event.key];
          if (next === undefined) return;
          event.preventDefault();
          tabButtons[next].click();
          tabButtons[next].focus();
        });
      }
      for (const sectionId of opened) if ($(sectionId)) $(sectionId).open = true;
      if (editedReply !== null) $('reply-text').value = editedReply;
      $('interaction-note').value = noteText;
      $('interaction-kind').value = noteKind;
      $('consult-question').value = consultQuestion;
      $('consult-answer').textContent = consultAnswer;
      if (focusId) $(focusId)?.focus({preventScroll:true});
      body.scrollTop = scrollPosition;
      const card=$('queue-lead');
      const orgPanel=$('org-panel');
      const historyList=$('history-list');
      const steps=body.querySelectorAll('.lead-steps li');
      card.addEventListener('click',async()=>{
        const button=$('queue-lead');button.disabled=true;
        try {
          // A processed lead needs an explicit re-run; otherwise the queue silently refuses.
          const rerun = item.pipeline_state !== 'unprocessed' && item.pipeline_state !== 'queued';
          const res=await postJson(`/api/v1/leads/${item.id}/pipeline`,{force:rerun});
          toast(res.job?.created?'Обработка поставлена в очередь':'Обработка уже выполняется');
          await refresh();if(card.isConnected)await openLead(id);
        }catch(e){toast(e.message,true);button.disabled=false;}
      });
      $('refresh-pipeline').addEventListener('click', async()=>{
        await openLead(id);
        await refresh();
      });
      (async()=>{
        if (runtime.read_only) return;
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
            </div><p class="crm-help">Данные вводятся только по проверенному источнику. HH не предоставляет гарантированную выручку или ИНН.</p><button type="submit" class="btn btn-secondary">Сохранить компанию</button></form>
            ${org.facts?.length ? `<ul>${org.facts.map(f=>`<li>${escapeHtml(f.field)}: ${escapeHtml(f.value)} · ${fmtDate(f.verified_at)} · ${safeUrl(f.source_url) ? `<a href="${escapeHtml(safeUrl(f.source_url))}" target="_blank" rel="noopener noreferrer">${escapeHtml(f.verifier)}</a>` : escapeHtml(f.verifier)}</li>`).join('')}</ul>` : ''}`;
          for (const [field,value] of orgDraft) $(field).value = value;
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
        if (runtime.read_only) return;
        try {const results=await getJson(`/api/v1/leads/${item.id}/history`);
          const boundary = results.items.findIndex(e=>e.type==='pipeline_queued' || e.type==='source_updated');
          const run = boundary >= 0 && results.items[boundary].type==='pipeline_queued' ? results.items.slice(0,boundary) : [];
          for (const step of steps) {
            const event = run.find(e=>e.details?.stage===step.dataset.stage && e.type.startsWith('job_'));
            const skipped = step.dataset.stage==='enrich' && run.some(e=>e.type==='enrichment_skipped');
            const label = event?.type==='job_skipped' ? 'Пропущено по настройке' : event?.type==='job_completed' ? (skipped?'Пропущено':'Готово') : event?.type==='job_failed' ? 'Ошибка' : '';
            let status = step.querySelector('small');
            if (!status) {status=document.createElement('small');step.append(status)}
            status.textContent=label;
          }
          const names={created:'Объявление получено',source_updated:'Объявление изменилось',status_changed:'Изменён статус',favorite_changed:'Избранное',pipeline_queued:'Обработка поставлена в очередь',analysis_completed:'Анализ выполнен',employer_enriched:'Карточка работодателя дополнена',enrichment_skipped:'Нет проверенных данных для обогащения',organization_verified:'Данные компании обновлены',interaction_added:'Записано взаимодействие',job_completed:'Этап завершён',job_failed:'Ошибка этапа',job_deferred:'Этап отложен до следующего прогона (дневной лимит)',job_requeued:'Отложенный этап возвращён в очередь',job_skipped:'Этап пропущен по настройке',job_recovered:'Прерванный этап возвращён в очередь',job_skipped_stale:'Этап пропущен: объявление обновилось',draft_prepared:'Черновик подготовлен',outreach_marked:'Отклик отмечен вручную',rank_outcome:'Исход для ранжирования',rank_top10_shown:'Показан в топ-10 ленты',gate_override_restored:'Возвращён в ленту вручную',gate_override_removed:'Убран из ленты вручную — снова в аудите',link_checked:'Проверка ссылки',closed:'Площадка сообщила о закрытии',unavailable:'Источник недоступен (не закрытие)',archived:'Убран в архив',restored:'Возвращён из архива',keep_active_set:'Закреплён в ленте',keep_active_cleared:'Закрепление снято',seen_after_archive:'Замечен в сборе, остался в архиве',fingerprint_matched:'Совпадение с удалённой записью'};
          historyList.innerHTML=results.items.length?results.items.map(e=>`<div class="history-item"><div class="history-title">${escapeHtml(names[e.type]||e.type)}</div><div class="history-meta">${escapeHtml(e.created_at)} · ${escapeHtml(e.actor)}</div><div class="history-details">${escapeHtml(e.details?.note||e.details?.error|| (e.details?.stage ? 'Этап: '+e.details.stage : '') || (e.details?.gate_label ? 'Причина отбора: '+e.details.gate_label : '') || (e.details?.reason_label ? 'Причина: '+e.details.reason_label : '') || (e.details?.reason ? 'Причина: '+e.details.reason : '') || (e.details?.result ? 'Результат: '+e.details.result : ''))}</div></div>`).join(''):'<p class="crm-muted">История пока пустая.</p>';
        }catch(e){historyList.textContent='Не удалось загрузить историю';}
      }
      loadHistory();
      $('review-route')?.addEventListener('change', async event=>{
        const select=event.currentTarget; select.disabled=true;
        try {await patchJson(`/api/v1/leads/${id}/qualification`,{route:select.value});if(select.isConnected)await openLead(id);await refresh();}
        catch(e){select.value=item.manual_route || '';toast(e.message,true)} finally{select.disabled=false}
      });
      // «Вернуть в ленту» / «Убрать из ленты»: a rare, explicit, reversible decision. The
      // gate and its explanation are never edited — only the membership of the two lists.
      async function setGateOverride(restore, button) {
        button.disabled = true;
        try {
          await patchJson(`/api/v1/leads/${item.id}/gate`, {restore});
          toast(restore ? 'Лид возвращён в ленту вручную' : 'Лид снова в аудите отбора');
          if (card.isConnected) await openLead(id);
          await refresh();
          // The audit counter and the per-reason counts change on both transitions, even
          // when the operator is looking at the feed.
          loadRanking();
        } catch(e){toast(e.message,true)} finally {button.disabled=false}
      }
      $('gate-restore')?.addEventListener('click', event=>{
        if (!confirm('Вернуть лид в основную ленту? Причина исключения останется в аудите и истории.')) return;
        setGateOverride(true, event.currentTarget);
      });
      $('gate-remove')?.addEventListener('click', event=>{
        if (!confirm('Убрать лид из ленты и вернуть его в аудит отбора?')) return;
        setGateOverride(false, event.currentTarget);
      });
      // Archive: leaves the feed, keeps every event and interaction, restored by one click.
      $('archive-lead')?.addEventListener('click', async event=>{
        const button = event.currentTarget;
        const reason = $('archive-reason')?.value || 'manual';
        button.disabled = true;
        try {
          await patchJson(`/api/v1/leads/${item.id}/archive`, {reason});
          toast(`Лид в архиве · ${archiveReasons[reason] || reason}`);
          if (card.isConnected) await openLead(id);
          await refresh();
        } catch(e){toast(e.message,true)} finally {button.disabled=false}
      });
      $('archive-restore')?.addEventListener('click', async event=>{
        const button = event.currentTarget;
        button.disabled = true;
        try {
          await patchJson(`/api/v1/leads/${item.id}/restore`, {});
          toast('Лид возвращён в ленту');
          if (card.isConnected) await openLead(id);
          await refresh();
        } catch(e){toast(e.message,true)} finally {button.disabled=false}
      });
      $('keep-toggle')?.addEventListener('click', async event=>{
        const button = event.currentTarget;
        button.disabled = true;
        try {
          const value = !archive.keep_active;
          await patchJson(`/api/v1/leads/${item.id}/keep-active`, {value});
          toast(value ? 'Лид закреплён в ленте: политика 7 дней его не архивирует'
                      : 'Закрепление снято: снова действует политика 7 дней');
          if (card.isConnected) await openLead(id);
          await refresh();
        } catch(e){toast(e.message,true)} finally {button.disabled=false}
      });
      // Physical deletion: two confirmations, only for an archived row without history.
      $('lead-delete')?.addEventListener('click', async event=>{
        if (!confirm('Удалить лид окончательно? Действие необратимо.')) return;
        if (!confirm('Подтвердите ещё раз: запись, её события и версии публикации будут удалены. ' +
                     'Останется только компактный отпечаток для дедупликации.')) return;
        const button = event.currentTarget;
        button.disabled = true;
        try {
          await deleteJson(`/api/v1/leads/${item.id}`);
          hideDialog();
          await refresh();
          toast('Лид удалён окончательно');
        } catch(e){toast(e.message,true); button.disabled=false}
      });
      $('generate-draft')?.addEventListener('click',async event=>{
        const button=event.currentTarget; button.disabled=true;
        try { const result=await postJson(`/api/v1/leads/${id}/draft`,{}); if(button.isConnected) $('reply-text').value=result.draft;
          const note = result.warnings?.length ? ` Внимание: ${result.warnings.join('; ')}` : '';
          toast('Отклик пересобран по ТЗ. Проверьте его перед ручной отправкой.'+note); } catch(e){toast(e.message,true)} finally {button.disabled=false}
      });
      $('mark-outreach')?.addEventListener('click',async event=>{
        const button=event.currentTarget; button.disabled=true;
        try {
          const result=await postJson(`/api/v1/leads/${id}/outreach`,{channel:'manual'});
          const seconds=Number(result.ttfr_seconds);
          const spent=Number.isFinite(seconds)
            ? (seconds<3600 ? `${Math.max(1,Math.round(seconds/60))} мин` : `${(seconds/3600).toFixed(1)} ч`) : '—';
          toast(result.repeat ? `Отклик уже отмечен ранее · TTFR ${spent}` : `Отклик отмечен · TTFR ${spent}`);
          if(card.isConnected) await loadHistory();
          await refresh();
        } catch(e){toast(e.message,true)} finally {button.disabled=false}
      });
      $('commercial-kind')?.addEventListener('change',event=>{
        $('commercial-value').hidden=!['payment','cost','time'].includes(event.target.value);
      });
      $('commercial-form')?.addEventListener('submit',async event=>{
        event.preventDefault();
        const kind=$('commercial-kind').value, value=Number($('commercial-value').value), payload={kind};
        if (['payment','cost'].includes(kind)) payload.rub_minor=Math.round(value*100);
        if (kind==='time') payload.minutes=value;
        try {await postJson(`/api/v1/leads/${id}/commercial-events`,payload);await loadHistory();toast('Событие зафиксировано; Radar ничего не отправлял');}
        catch(e){toast(e.message,true)}
      });
      $('interaction-form').addEventListener('submit',async e=>{e.preventDefault();
        try{await postJson(`/api/v1/leads/${item.id}/interactions`,{kind:$('interaction-kind').value,note:$('interaction-note').value});
          if(card.isConnected){$('interaction-note').value='';await loadHistory()}await refresh();toast('Событие добавлено');}catch(err){toast(err.message,true)}
      });
      $('analyze-lead').addEventListener('click', async()=>{
        const button=$('analyze-lead');button.disabled=true;button.textContent='✦ Анализируем…';
        try {const result=await postJson(`/api/leads/${item.id}/analyze`,{});if(card.isConnected)await openLead(id);toast(result.job ? 'Глубокий анализ в очереди. Обновите карточку после обработки.' : 'Анализ готов. Проверьте черновик и факты.');}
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
        const button = $('favorite-lead');
        button.disabled = true;
        try {
          const favorite = !item.favorite;
          await postJson(`/api/leads/${item.id}/favorite`, {value:favorite});
          item.favorite = favorite;
          button.classList.toggle('liked',favorite);
          button.setAttribute('aria-pressed',String(favorite));
          button.textContent = favorite ? '★' : '☆';
          if (card.isConnected) await loadHistory();
          await refresh();
        } catch(e){toast(e.message,true)} finally {button.disabled=false}
      });
      $('copy-reply').addEventListener('click',async()=>{
        const text=$('reply-text').value;
        try {await navigator.clipboard.writeText(text);toast('Отклик скопирован. Проверьте его перед отправкой.')}catch(e){
          $('reply-text').select();document.execCommand('copy');toast('Текст выделен для копирования.');
        }
      });
      $('status-select').addEventListener('change',async(e)=>{
        const select=e.target;
        select.disabled=true;
        try {
          await postJson(`/api/leads/${item.id}/status`,{value:select.value});
          item.status=select.value;
          if (card.isConnected) await loadHistory();
          await refresh();
          toast('Статус обновлён');
        } catch(err){select.value=item.status;toast(err.message,true)} finally {select.disabled=false}
      });
    } catch(e){toast(e.message,true)}
  }
  async function openJobs(){
    // The bulk classification route is disabled in MVP mode, so do not offer a button that always fails.
    const classify = runtime.mvp ? '' : ' <button id="classify-existing" class="btn btn-secondary">Классифицировать имеющиеся лиды</button>';
    showDialog('ОБРАБОТКА','Очередь задач',`<button id="refresh-jobs" class="btn btn-secondary">Обновить очередь</button>${classify}<div id="jobs-toolbar"></div><div id="jobs-list">Загружаем…</div>`);
    $('refresh-jobs').addEventListener('click',()=>{openJobs();refresh()});
    $('classify-existing')?.addEventListener('click', async event=>{
      const button = event.currentTarget;
      button.disabled = true;
      try {
        const result = await postJson('/api/v1/classification/queue');
        toast(result.queued ? `Добавлено в очередь классификации: ${result.queued}` : 'Новых лидов для очереди нет');
        await refresh();
        if (button.isConnected) await openJobs();
      } catch (error) {toast(error.message,true)}
      finally {button.disabled = false}
    });
    const list=$('jobs-list');
    try {const result=await getJson('/api/v1/jobs');
      list.innerHTML=result.items.length?result.items.map(job=>`<div class="crm-panel"><div class="crm-top"><h3>Лид #${job.lead_id} · ${escapeHtml(job.stage === 'classify' ? 'Классификация' : job.stage)}</h3><span class="crm-status-pill">${escapeHtml(jobStatuses[job.status]||job.status)}</span></div>
        <p class="crm-muted">Попытки: ${job.attempts} · ${escapeHtml(job.created_at)}</p>${job.status==='skipped'?'<p class="crm-muted">Этап не выполнялся: квалификация выключена или источник не разрешён. Повтор не нужен — запустите обработку после изменения настроек.</p>':''}${job.error?`<p class="insight risk">${escapeHtml(job.error)}</p>`:''}
        ${job.status==='failed'?`<button class="btn btn-secondary retry-job" data-id="${job.id}">Повторить этап</button>`:''}</div>`).join(''):'<p class="crm-muted">Очередь пуста. Запусти обработку из карточки лида.</p>';
      const skipped = result.items.filter(job=>job.status==='skipped').length;
      const toolbar = $('jobs-toolbar');
      if (toolbar) {
        toolbar.innerHTML = skipped ? `<p class="crm-muted">Пропущено по настройке: ${skipped}. После включения источника или Jev их можно запустить заново одной кнопкой.</p><button id="requeue-skipped" class="btn btn-secondary">Перезапустить пропущенные</button>` : '';
        $('requeue-skipped')?.addEventListener('click', async event=>{
          const button = event.currentTarget; button.disabled = true;
          try {
            const answer = await postJson('/api/v1/pipeline/requeue-skipped',{});
            // A partial re-run must say how many are still blocked, not just how many were queued.
            toast(answer.warning || (answer.queued ? `Поставлено в очередь: ${answer.queued}` : 'Нечего перезапускать'));
            await refresh(); if (list.isConnected) await openJobs();
          } catch (error) {toast(error.message,true); button.disabled = false}
        });
      }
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
      <div class="input-row"><label class="fieldlabel" for="scan-exclude">${runtime.mvp ? 'Дополнительный контекст (не исключает)' : 'Исключить'}</label><input class="input-field" id="scan-exclude" name="exclude" maxlength="500" placeholder="Например, стажировка"></div>
      ${isHH ? `
      <div class="input-row"><label class="fieldlabel" for="scan-project">Проектные слова</label><input class="input-field" id="scan-project" name="project" maxlength="500"></div>
      <div class="input-row"><label class="fieldlabel"><input type="checkbox" name="project_only"> Подработка и частичная занятость</label></div>
      <div class="input-row"><label class="fieldlabel"><input type="checkbox" name="require_project"> Обязательно наличие проектных слов</label></div>` : `
      <div class="input-row crm-fields"><div><label class="fieldlabel" for="scan-budget">Бюджет заказа от</label><input class="input-field" id="scan-budget" name="min_budget" type="number" min="0" max="999999999" placeholder="Любой"></div>
      <div><label class="fieldlabel" for="scan-max-budget">Бюджет заказа до</label><input class="input-field" id="scan-max-budget" name="max_budget" type="number" min="0" max="999999999" placeholder="Любой"></div>
      ${isBatch ? '<div><label class="fieldlabel" for="scan-currency">Валюта бюджета</label><select class="select-status" id="scan-currency" name="currency"><option value="RUB">RUB · ₽</option><option value="UAH">UAH · ₴</option><option value="USD">USD · $</option><option value="EUR">EUR · €</option><option value="PLN">PLN · zł</option></select></div>' : ''}
      <p class="input-help wide">${runtime.mvp ? 'Бюджет и объём не исключают публикации при широком отборе.' : `При заданных границах из заказов отбираются только те, у которых есть сумма${isBatch ? ' в выбранной валюте. Для вакансий бюджетный фильтр не применяется' : ' в рублях'}.`}</p></div>
      <div class="input-row"><label class="fieldlabel"><input type="checkbox" name="small_only"> Только задачи с признаками небольшого объёма</label></div>`}
      <div class="input-row"><label class="fieldlabel"><input type="checkbox" id="scan-auto-pipeline"> Поставить объявления в очередь обработки</label></div>
      <div class="input-row"><label class="fieldlabel" for="scan-limit">${runtime.mvp ? 'Кандидатов в очередь' : 'Результатов'} ${isBatch ? 'на площадку' : 'не больше'}</label><select id="scan-limit" name="limit" class="select-status"><option value="5">5</option><option value="12">12</option><option value="20">20</option><option value="30">30</option></select></div>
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
      ? `Найдено ${item.scanned} · новых ${item.added} · обновлено ${item.updated} · без изменений ${item.existing}${item.queued == null ? '' : ` · в очередь ${item.queued} · сверх лимита ${item.deferred} · без сигнала ${item.no_signal}`}`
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
        let result;
        if (isBatch && runtime.async_search) {
          const run=await postJson('/api/v1/search-runs',payload);
          for (const src of run.busy) outcomes.set(src,{source:src,error:'Сбор уже запущен'});
          while (form.isConnected) {
            result=await getJson(`/api/v1/search-runs/${run.id}`);
            for (const item of result.items) outcomes.set(item.source,item.state==='running' || item.state==='queued' ? {...item,error:item.state==='running'?`Идёт поиск… Найдено: ${item.scanned || 0}`:'В очереди…'} : item);
            progress.textContent=summary();
            await refresh();
            if(result.done) break;
            await new Promise(resolve=>setTimeout(resolve,1200));
          }
          if (!form.isConnected) return;
          result={items:[...outcomes.values()]};
        } else result=await postJson(`/api/v1/import/${source}`,payload);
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
  $('task-type-filter').addEventListener('change',e=>{state.taskType=e.target.value;refresh()});
  $('route-filter').addEventListener('change',e=>{
    state.route=e.target.value; state.gate='';
    const audit = state.route === 'audit';
    $('gate-filter').classList.toggle('hidden', !audit || !runtime.mvp || runtime.read_only);
    document.querySelectorAll('.nav-button').forEach(b=>{
      const active = b.dataset.tab === (audit ? 'audit' : 'all');
      b.classList.toggle('active', active);
      b.setAttribute('aria-pressed', String(active));
    });
    if (audit) loadRanking();
    refresh();
  });
  $('gate-filter').addEventListener('change',e=>{state.gate=e.target.value;refresh()});
  $('reason-filter').addEventListener('change',e=>{state.reason=e.target.value;refresh()});
  function loadRanking() {
    return getJson('/api/v1/ranking').then(info=>{
      const gates = Object.entries(info.gates || {}).sort((a,b)=>b[1].count-a[1].count);
      const select = $('gate-filter');
      select.replaceChildren(new Option('Все причины', ''));
      for (const [code, gate] of gates) select.add(new Option(`${gate.label} · ${gate.count}`, code));
      select.value = state.gate;
      $('nav-audit').textContent = info.gated ?? 0;
      return info;
    }).catch(()=>null);
  }
  $('config-filter').addEventListener('change',e=>{state.config=e.target.value;refresh()});
  const sourceFilter = $('source-filter');
  for (const [id, name] of Object.entries(sources)) sourceFilter.add(new Option(name, id), sourceFilter.options.length-1);
  sourceFilter.addEventListener('change',e=>{state.source=e.target.value;refresh()});
  $('project-filter').addEventListener('change',e=>{state.project=e.target.value;refresh()});
  $('sort').addEventListener('change',e=>{state.sort=e.target.value;refresh()});
  function selectTab(tab) {
    document.querySelectorAll('.nav-button').forEach(b=>{
      const active = b.dataset.tab === tab;
      b.classList.toggle('active', active);
      b.setAttribute('aria-pressed', String(active));
    });
    // «Аудит отбора» and «Архив» are views of the same list: the first switches the route
    // to the leads the hard gates kept out, the second to the archived ones with a reason.
    const audit = tab === 'audit';
    const archive = tab === 'archive';
    state.tab = (audit || archive) ? 'all' : tab;
    state.route = archive ? 'archive'
      : audit ? 'audit'
      : (state.route === 'audit' || state.route === 'archive') ? 'feed' : state.route;
    state.gate = audit ? state.gate : '';
    state.reason = archive ? state.reason : '';
    $('route-filter').value = state.route;
    $('gate-filter').classList.toggle('hidden', !audit || !runtime.mvp || runtime.read_only);
    $('reason-filter').classList.toggle('hidden', !archive);
    $('reason-filter').value = state.reason;
    const chatOpen = tab === 'chat';
    $('work-mode').classList.toggle('hidden', chatOpen);
    $('leads-view').classList.toggle('hidden', chatOpen);
    $('chat-view').classList.toggle('hidden', !chatOpen);
    if (chatOpen) {
      refreshId++;
      window.scrollTo(0,0);
    } else {
      // The audit counter and the reason filter come from the ranking endpoint, so opening
      // the tab through the navigation must refresh them, not only the route dropdown.
      if (audit) loadRanking();
      refresh();
    }
  }
  document.querySelectorAll('.nav-button').forEach(button=>button.addEventListener('click',()=>selectTab(button.dataset.tab)));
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

  function scoreMarkup(value) {
    if (!Number.isFinite(value)) return 'Нет оценки';
    const score = Math.max(0,Math.min(100,value));
    return `<strong>${score}<small>/100</small></strong><meter min="0" max="100" value="${score}" aria-hidden="true"></meter>`;
  }

  function chatOrderCard(item) {
    const href = safeUrl(item.url);
    const task = taskTypes[item.effective_task_type ?? item.task_type];
    const platform = (item.source === 'openradar' && orderHost(href)) || sources[item.source] || item.source || 'Не указана';
    const title = item.title.replace(titlePrice, '').trim() || item.title;
    const budget = salaryAmount(item);
    const description = (item.description || '').replace(/\s+/g, ' ').trim();
    const summary = item.reason || (description.length > 210 ? description.slice(0,210).replace(/\s+\S*$/, '') + '…' : description);
    const card = document.createElement('article');
    card.className = 'chat-card';
    card.innerHTML = `
      <header class="chat-card-head"><h3>${escapeHtml(title)}</h3><span class="chat-platform" title="Площадка">${escapeHtml(platform)}</span></header>
      ${task ? `<span class="chip task-chip">${escapeHtml(task)}</span>` : ''}
      <dl class="chat-card-fields">
        <div><dt>Бюджет</dt><dd class="chat-budget">${escapeHtml(budget || 'Не указан')}</dd></div>
        <div><dt>Оценка Radar</dt><dd class="chat-score">${scoreMarkup(item.rank_score ?? item.commercial?.attractiveness ?? item.score)}</dd></div>
      </dl>
      ${summary ? `<div class="chat-summary"><span class="fieldlabel">${item.reason ? 'Почему подходит' : 'Кратко о задаче'}</span><p>${escapeHtml(summary)}</p></div>` : ''}
      <footer>${href ? `<a class="chat-card-link" href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer">Открыть объявление <span aria-hidden="true">↗</span></a>` : '<span class="muted-text">Ссылка не указана</span>'}</footer>`;
    if (Number.isInteger(item.id)) {
      const details = document.createElement('button');
      details.type = 'button';
      details.className = 'chat-detail-link';
      details.textContent = 'Карточка Radar';
      details.addEventListener('click',()=>openLead(item.id));
      card.querySelector('footer').append(details);
    }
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
  $('export-button').addEventListener('click',()=>{$('export-menu').classList.toggle('hidden')});
  document.addEventListener('click',e=>{if(!e.target.closest('.drop-wrap'))$('export-menu').classList.add('hidden')});
  let configWarnings = [];
  // Configuration warnings belong next to the analysis status, which is written asynchronously.
  function renderFooterWarning() {
    const label = $('ai-state');
    const base = label.textContent.replace(/\s*·\s*⚠.*$/s, '');
    label.textContent = configWarnings.length ? `${base} · ⚠ ${configWarnings.join(' ')}` : base;
    if (configWarnings.length) label.title = configWarnings.join('\n');
    renderEmptyWarnings();
  }
  // An empty feed must say *why* it is empty next to the empty state, not only in the
  // footer: «RADAR_POLL_SOURCES пуст» is the difference between a broken build and a setting.
  function renderEmptyWarnings() {
    const box = $('empty-warnings');
    if (!box) return;
    box.innerHTML = configWarnings.length
      ? `<p class="crm-muted">⚠ ${configWarnings.map(warning => escapeHtml(warning)).join('<br>⚠ ')}</p>` : '';
  }
  function showAIStatus(s) {
    const label=$('ai-state');
    label.textContent=s.enabled ? `Ключ ${s.provider} указан` : 'Локальный анализ';
    if(s.enabled) label.title=`Анализ · ${s.model}\nКонсультация · ${s.consult_model}`;
    renderFooterWarning();
  }
  let schedulerRunning = false;
  const fmtMoment = value => {
    if (!value) return '';
    const date = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(value) ? value : value.replace(' ', 'T') + 'Z');
    return Number.isNaN(date.getTime()) ? '' : date.toLocaleString('ru-RU', {day:'2-digit', month:'2-digit', hour:'2-digit', minute:'2-digit'});
  };
  function schedulerStats(summary) {
    if (!summary) return '';
    const queue = summary.queue || {};
    const parts = [
      `новых ${summary.added ?? 0}`,
      `Jev ${summary.jev_calls ?? 0}`,
      `DeepSeek ${summary.deep_calls ?? 0}`,
      `досье ${summary.dossiers ?? 0}`,
      `ошибок ${summary.errors_count ?? 0}`,
      `токенов ${summary.tokens ?? 0}`
    ];
    // Queue results are reported even when another worker did the work: a summary that
    // says «0 ошибок» next to failed jobs is worse than no summary (QA D3).
    if (queue.processed != null || queue.failed != null) {
      parts.push(`обработано ${queue.processed ?? 0}`, `отложено ${queue.deferred ?? 0}`,
                 `упало ${queue.failed ?? 0}`);
    }
    if (queue.still_running) parts.push(`в работе ${queue.still_running}`);
    // Cost is shown only when a measurement exists: «нет данных» instead of a fake zero (M3).
    if (summary.cost != null) parts.push(`${summary.cost} ₽`);
    else parts.push('стоимость: нет данных');
    if (summary.stop) parts.push(`остановка: ${summary.stop}`);
    return `Последний прогон · ${parts.join(' · ')}`;
  }
  async function refreshScheduler() {
    try {
      const s = await getJson('/api/v1/scheduler');
      runtime.scheduler = s;
      const enabled = s.enabled === true;
      const dot = $('scheduler-dot');
      dot.dataset.state = s.running ? 'running' : enabled ? (s.in_window ? 'on' : 'night') : 'off';
      $('scheduler-state').textContent = s.running ? 'Автообновление: выполняется…'
        : enabled ? (s.in_window ? 'Автообновление включено' : 'Автообновление: ночной режим')
        : 'Автообновление выключено';
      $('scheduler-window').textContent = enabled
        ? `Окно ${s.window} · ${s.timezone}`
        : `Задайте источники в RADAR_POLL_SOURCES · ${s.timezone}`;
      $('scheduler-last').textContent = s.last_run
        ? `Последний: ${fmtMoment(s.last_run.finished_at || s.last_run.started_at) || '—'} · ${s.last_run.status}`
        : 'Запусков ещё не было';
      $('scheduler-next').textContent = s.next_run_local ? `Следующий: ${s.next_run_local}` : '';
      $('scheduler-stats').textContent = schedulerStats(s.last_run?.summary);
      $('scheduler-run').disabled = s.running === true;
      $('scheduler-run').textContent = s.running ? 'Выполняется…' : 'Обновить сейчас';
      if (schedulerRunning && !s.running) {
        toast('Автообновление завершено');
        await refresh();
      }
      schedulerRunning = s.running === true;
    } catch (error) {
      $('scheduler-state').textContent = 'Состояние автообновления недоступно';
      $('scheduler-dot').dataset.state = 'off';
    }
  }
  $('scheduler-run').addEventListener('click', async () => {
    const button = $('scheduler-run');
    button.disabled = true;
    try {
      const result = await postJson('/api/v1/scheduler/run');
      toast(result.created ? 'Обновление запущено' : 'Обновление уже выполняется');
      schedulerRunning = true;
      await refreshScheduler();
    } catch (error) {
      toast(error.message, true);
      button.disabled = false;
    }
  });
  getJson('/api/v1/runtime').then(data=>{
    runtime=data;
    document.body.classList.toggle('preview-read-only', data.read_only === true);
    $('route-filter').classList.toggle('hidden',!runtime.mvp || runtime.read_only);
    if(runtime.read_only) $('ai-state').textContent='Тестовый режим · только просмотр';
    else getJson('/api/ai/status').then(showAIStatus).catch(()=>{$('ai-state').textContent='Режим анализа не определён';});
    // Configuration warnings: a working build can look empty because of .env, not because of code.
    configWarnings = Array.isArray(data.warnings) ? data.warnings : [];
    renderFooterWarning();
    if(runtime.mvp) refresh();
    if(runtime.mvp) loadRanking();
    if(!runtime.read_only) refreshScheduler();
  }).catch(()=>{});
  refresh();
  const initialLead = new URLSearchParams(location.search).get('lead');
  if (/^\d{1,15}$/.test(initialLead || '')) openLead(Number(initialLead));
  setInterval(async()=>{
    if (document.hidden || state.tab === 'chat' || !$('overlay').classList.contains('hidden')) return;
    const request = refreshId;
    try {
      const stats = await getJson('/api/stats');
      if (request === refreshId && state.tab !== 'chat') {
        $('queue-count').textContent = `Очередь: ${stats.queued_jobs ?? 0}`;
        if ((stats.classified !== classifiedCount || stats.revision !== pipelineRevision) && state.items.length <= pageSize) await refresh();
      }
      refreshScheduler();
    } catch { /* The next refresh will retry when the server is available. */ }
  }, 6000);
})();
