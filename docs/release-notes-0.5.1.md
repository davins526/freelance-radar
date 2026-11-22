# Radar 0.5.1 — quality and automation

**Date:** 2026-11-21. **Base revision:** `0e712f0` plus the 0.5.0/0.5.1 working-tree changes. **Status:** PRE-RELEASE ready with the limitations listed in §12. No Git tag or publication was made. The 0.5.0 archive is preserved unchanged in `release/PRE-RELEASE-0.5.0.zip`.

## 1. Audit map

| Stage | Input → output | Logic | Where data was lost or distorted |
| --- | --- | --- | --- |
| Source → collector | API/RSS → raw records | `sources.py`, `hh.py`, `fl.py`, `marketplaces.py` | OpenRadar intermittently timed out at the TLS handshake |
| Primary filter | text → intake decision | `intake.py`: 1C/ecosystem, scope, action, offer, housing | Generic verbs (“доработка”, “интеграция”) made non-1C work a candidate |
| Queue | lead → job | `storage._queue_pipeline`, version keys | No duplicate jobs, but new candidates were not prioritised over old deep jobs |
| Jev | redacted text → KEEP/REVIEW/REJECT | `qualification.py`, versioned prompt | 1 false KEEP on a salaried vacancy (aggregator marks every row as a project) |
| DeepSeek | redacted text → dossier | `dossier.py`, versioned prompt | Weak structure, no quote validation, no prompt comparison |
| Dossier → DEV/CONS | dossier → work mode | `storage.TASK_KIND`, `effective_task_type` | “Настройка с обменом” was classified as consultation |
| Ranking | dossier + Jev → rank | `dossier.commercial`, `rank_tier` | Freshness no longer contributes to the score (fixed in 0.5.0) |
| Interface | REST → Chrome | `app.js`, `index.html` | Demo buttons in the working UI, no scheduler panel |
| Scheduler | timer → full cycle | `background.py` | Only per-source polling, no 08–23 window, hourly cycle, stats or manual run |

## 2. Fixed defects

| Priority | Defect | Evidence | Fix |
| --- | --- | --- | --- |
| BLOCKER (cost/precision) | Any “development/integration” verb without a 1C signal became a candidate. | First live cycle: 10 Freelancehunt non-1C posts consumed 10 Jev calls and all were REJECT. | `intake.signals()` requires an explicit 1C signal, related accounting scope, a specialised source, or the `1С-Битрикс` brand. Plain “Битрикс” and OpenCart are retained but not queued. |
| HIGH | DeepSeek B1 turned clear tasks into `unclear` when the brief lacked detail. | A/B: ids 8, 31, 42 lost category. | Prompt separates category (nature of work) from confidence (amount of detail) and adds examples. |
| HIGH | “Настройка с обменом” went to CONS. | Live dossiers 24 and 38 were `consultation`. | Prompt states that exchange/integration/API/customisation is development even when called “настройка”. Targeted check: 6/6 correct. |
| HIGH | No automatic hourly cycle, working-hours window, manual run or statistics. | Requirement §7. | New `radar/schedule.py`, integrated into `Background`; API `GET /api/v1/scheduler`, `POST /api/v1/scheduler/run`; UI panel. |
| MEDIUM | Demo buttons in the working UI. | Screenshot; `#demo-seed`, `#demo-clear`. | Buttons and the “Демо” source filter removed; `/api/demo/*` returns 404 in MVP; `--demo` remains for the test contour. |
| MEDIUM | New candidates waited behind old deep jobs. | `process_queue` used id order. | Two phases: `qualify` first, then `deep`, each within its own cap. |
| MEDIUM | OpenRadar TLS handshake failures lost the whole source. | Probe: DNS/TCP/TLS OK, API handshake timed out at 15 s. | Longer budget for OpenRadar (12/25 s) plus one retry with backoff in `read_json`. Collector returns 51 records again. |
| MEDIUM | Dossier had no verifiable budget/deadline and no confidence. | 0.5.0 dossiers. | New schema fields with quote validation; budget/deadline accepted only with a verbatim quote. |

## 3. DeepSeek before and after

Thirteen real publications, same state, independent labels, 0.1 temperature, JSON mode. Full data: `docs/deepseek-experiment-20261121.json`, `docs/deepseek-experiment-20261121-b2.json`, `docs/deepseek-experiment-0.5.1.md`.

| Metric | 0.5.0 prompt | First draft | Final prompt |
| --- | ---: | ---: | ---: |
| Category accuracy | 84.6% | 76.9% | **100%** |
| Work-kind accuracy | 84.6% | 76.9% | **100%** |
| Requirement coverage | 92.3% | 97.5% | **100%** |
| Verbatim fact quotes | 86.2% | **100%** | **100%** |
| External-system quote validity | 42.9% | 88.2% | 84.2% |
| Dossier completeness | 80% | **100%** | **100%** |
| Budget / deadline hallucinations | 0 / 0 | 0 / 0 | **0 / 0** |
| Tokens (prompt + completion) | 17 023 | 21 899 | 24 732 |

Targeted DEV/CONS boundary check on six live leads: **6/6 category and 6/6 work kind**; ids 24 and 38 moved from `consultation` to `development`. Report: `docs/deepseek-boundary-0.5.1.json`.

## 4. Three consecutive live cycles

Real OpenRadar and Freelancehunt, real Jev and DeepSeek, disposable database `data/live-051-final.sqlite3`. Per run: limit 30 per source, Jev cap 15, DeepSeek cap 8, wall-clock cap 420 s. Report: `docs/live-cycles-0.5.1.json`.

| Cycle | Added | Jev calls | DeepSeek calls | Dossiers | Errors | Duplicate jobs | REST = DB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | 101 | 15 | 8 | 8 | 0 | 0 | yes |
| 2 | 1 | 12 | 8 | 8 | 0 | 0 | yes |
| 3 | 0 | 0 | 8 | 8 | 0 | 0 | yes |
| Final prompt check | 1 | 0 | 3 | 3 | 0 | 0 | yes |

Cycle 1 collected 51 OpenRadar records (30 queued, 21 over the per-source quota) and 50 Freelancehunt records (all without a 1C signal after the intake fix). Cycle 2 received one genuinely new Freelancehunt publication. Cycle 3 had no new publications and finished the remaining deep jobs. No run created a second job for an unchanged version.

**Totals after all cycles:** 103 publications stored, 27 dossiers, 54 model calls, 104 432 tokens, 0 provider errors, 0 duplicate job groups, `PRAGMA quick_check` = `ok`, `foreign_key_check` = 0 rows. Chrome showed the same 51 feed cards as REST in the same order; DEV 19 and CONS 7 matched the counters.

## 5. Dossier quality on real outputs

Deterministic checks over 27 real dossiers (`docs/live-quality-0.5.1.json`):

| Check | Result |
| --- | --- |
| Fact quotes found verbatim in the publication | **100%** |
| External systems / API found verbatim | **100%** |
| Budget claims | 0 (none of the postings stated a budget) |
| Deadline claims | 0 |
| Hour estimates | 0 (briefs were incomplete) |
| Dossiers without an expected result | 0 |
| Hallucination violations | **0** |

Example, id 42 «доработать расширение 1с срочно сейчас»: `development / customization`, problem and expected result follow the source, 3 verbatim facts, 5 unknowns, no invented hours or budget.

## 6. DEV/CONS

Classification now comes from the DeepSeek dossier. `development` maps to DEV, `consultation` to CONS, `other` and `unclear` stay outside both modes. On the live database: 19 DEV, 7 CONS. REST and Chrome counters and filtered rows match. When a mode has no classified leads, the UI explains why instead of showing an empty page.

### 6.1 Work-kind resolver (`radar/taskkind.py`)

The work kind is now resolved in one place and reported with its origin, so the interface never presents a guess as a model answer:

| Step | Source | `task_kind_source` |
| --- | --- | --- |
| 1 | `dossier.task_category` (DeepSeek) | `dossier` |
| 2 | `qualification.value.work_types` (Jev v2, `jev-commercial/1`) | `classification` |
| 3 | `qualification.value.category` (legacy Jev contract) | `legacy` |
| 4 | stored `leads.task_type` (from `classify`/`deep`) | `stored` |
| 5 | local text rule, no model call | `rule` |

The rule only fires on explicit 1C development and consultation verbs; equal evidence returns `unclear` instead of picking a side, demo rows are never labelled by text, and a stored model verdict is never overwritten. The same function is registered as the SQLite function `task_kind(...)` on every connection, so the SQL filter and the Python payload cannot disagree (verified: 0 disagreements across all 222 stored leads).

`GET /api/v1/leads` returns `effective_task_type` and `task_kind_source`; the UI marks rule-based types with **≈** and the tooltip “Тип работы определён по тексту, без ИИ — предварительно”. `counts.modes_preliminary` reports how many of `modes` came from the rule. The `task_type=pending` view (“Без оценки ИИ”) selects by the model-only resolver and reports no rule-derived type, so a filter that promises no AI verdict no longer shows AI-looking chips. The CSV export carries `effective_task_type` and `task_kind_source` next to `task_type`.

### 6.2 Stages skipped by configuration

A `qualify` stage that cannot run (Jev disabled, source not allowed for cloud analysis, no model key) is no longer stored as a *completed* job. It ends as **`skipped`**: terminal for the version, but explicitly not a result. Consequences:

- `_queue_pipeline()` ignores `skipped` rows when looking for existing work and re-queues the same job — no `force`, no manual SQL — as soon as `RADAR_CLOUD_SOURCES`, `RADAR_JEV_ENABLED` and the model key allow the stage. While the configuration is unchanged the poll returns `created: false`, so the queue is not flooded.
- `POST /api/v1/jobs/{id}/retry` answers with an explanation instead of retrying; a skipped stage needs no retry.
- `POST /api/v1/pipeline/requeue-skipped` re-queues every lead whose latest `qualify` job is `skipped` and answers `{skipped, queued}`, plus a `warning` naming the variable to change when the configuration still blocks the stage. The “Очередь задач” dialog shows “Перезапустить пропущенные”.
- Stubs written by earlier builds as `completed` are converted on database open (`crm.normalize_skipped_jobs`, idempotent, only rows whose lead still carries the stub reason). The 41 stubbed leads in the working database therefore no longer block reprocessing without `force`.
- The UI shows `skipped` as “Пропущено по настройке”, never as an error, and explains that no retry is needed.

## 7. Runtime contract and validation

- `GET /api/v1/runtime` returns `mvp`, `async_search`, `db_path` (the absolute path of the database actually open), `cloud_sources` (parsed `RADAR_CLOUD_SOURCES`) and `warnings` — the configuration reasons an empty feed can look like a defect (no scraped source allowed, empty `RADAR_POLL_SOURCES`, empty database). The footer and the empty state show the same warnings.
- `PATCH /api/v1/organizations/{id}` checks existence before the body: an unknown id answers 404 even with an empty or invalid payload; 400 is reserved for an existing organisation with a bad field.
- Unknown `route`, `status`, `task_type`, `work_mode` and `sort` values answer 400 instead of silently returning the unfiltered feed or falling back to the score order. Known values behave as before.
- `main.py --backup <existing path>` prints the reason and exits with status 1 instead of a traceback.

## 8. Interface

- Demo buttons `+ Демо` and `Убрать демо` and the “Демо” source filter are gone. Demo API is disabled in MVP; `--demo` remains for the test contour.
- DEV/CONS work from every tab, show an active state, update counts and persist the choice in the browser. Covered by the browser test.
- New scheduler bar: status dot, window, timezone, last and next run, last-run statistics and **«Обновить сейчас»**. The button disables while a run is active and shows an error on failure.
- The review panel now shows problem, expected result, budget/deadline with quotes, scope, confidence, API/protocols and system constraints.

## 9. Scheduler behaviour

- Default: every 60 minutes inside 08:00–23:00, timezone from `RADAR_SCHEDULE_TZ` or the host, displayed in the UI.
- Night hours are skipped; the next run is scheduled at the window start.
- One durable run at a time (partial unique index), a second click or tick returns the active run.
- A run interrupted by a restart is marked `interrupted`; queue jobs are recovered by the existing mechanism.
- Source failures are recorded per source and do not stop the cycle; HTTP 429 sets a cooldown; transient errors use exponential backoff.
- The cycle processes new candidates first, then deep review, each within its own cap and the wall-clock budget.
- Automatic start requires `RADAR_MVP_ENABLED=1` and a non-empty `RADAR_POLL_SOURCES`; no hidden network calls.

## 10. Tests

- **190 Python tests — OK** on the final 0.5.1 tree (154 at the intelligence-engine stage, plus recovery, skipped-stage, feed-contract and validation regressions), including 15 scheduler tests (window, overnight wrap, interval, single-flight, recovery, source failure, exception release, queue priority) and dossier quote-validation tests.
- **4 Chrome scenarios — OK**: `browser_smoke.py`, `browser_mvp.py` (intake audit, no demo buttons, scheduler bar), `browser_modes_preview.py`, `browser_scheduler.py` (manual run, scheduler stats, DEV/CONS filtering, demo absence).

## 11. Model usage and cost

| Activity | Calls | Tokens |
| --- | ---: | ---: |
| Prompt A/B (A + B1 + B2) | 39 | 63 654 |
| DEV/CONS boundary check | 6 | 12 599 |
| Three live cycles | 51 | 97 135 |
| Final-prompt cycle | 3 | 7 297 |
| **Total acceptance** | **99** | **180 685** |

Plus a diagnostic first cycle aborted after the intake defect was found: 10 calls, 24 967 tokens. Plus 6 real OpenRadar/collector probe requests. Plus the 0.5.0 acceptance run.

PlusVibe does not return a `cost` field, so the monetary amount is **unknown** and is shown as “—” in the UI rather than 0 ₽. The provider dashboard must be used for the invoice.

## 12. Files changed

Added: `radar/schedule.py`, `radar/privacy.py` (0.5.0), `radar/taskkind.py`, `tests/test_schedule.py`, `tests/browser_scheduler.py`, `tests/deepseek_experiment.py`, `tests/deepseek_boundary.py`, `tests/live_cycles.py`, `tests/live_quality.py`, `tests/live_dossiers.py`, `tests/live_inspect.py`, `tests/test_recovery.py`, `tests/test_skipped_jobs.py`, `tests/test_remaining_defects.py`, `docs/release-notes-0.5.1.md`, experiment and live reports.

Modified: `radar/dossier.py` (prompt v3, schema, quote validation), `radar/qualification.py`, `radar/pipeline.py` (skipped stages), `radar/storage.py` (work-kind resolver, `skipped` requeue, bulk re-run, `modes_preliminary`), `radar/crm.py` (call ledger, stub migration), `radar/settings.py` (`database_path`, `selected`), `radar/hh.py`, `radar/background.py` (scheduler, queue priority), `radar/sources.py` (retries, OpenRadar timeouts), `radar/transport.py`, `radar/intake.py` (generic-verb fix), `main.py` (scheduler API, runtime contract, filter validation, CSV columns, backup message, demo gating, version), `static/index.html`, `static/app.js`, `static/styles.css`, `README.md`, `.env.example`, `VERSION.txt`, `tests/browser_mvp.py`, `tests/test_mvp.py`, `tests/test_rc2.py`.

## 13. Remaining limitations

1. **One false KEEP** on a salaried vacancy: OpenRadar marks every row as a freelance project, which biases the employment estimate. Requires a source-aware normalisation decision.
2. **Telegram-linked OpenRadar posts** (2 relevant 1C tasks) are not sent to models because Telegram is independently excluded by policy.
3. **Per-source quota**: 21 OpenRadar records per cycle stay stored but are not auto-queued. They remain available for manual queueing.
4. **Only OpenRadar and Freelancehunt** are validated live; HH, FL.ru, 1CLancer, SuperJob, Weblancer, Freelance.ru and YellowHub are not.
5. **Cross-platform deduplication** on real overlapping publications is still unverified (no overlap appeared in the sample).
6. **Monetary cost** is not reported by the provider; tokens are measured, money is not.
7. OpenRadar remains slow (tens of seconds) when its TLS handshake is unstable; the retry budget makes it reliable but not fast.

## 14. PRE-RELEASE decision

All acceptance criteria are met within the stated scope: DeepSeek quality measured and improved on real data, dossiers verifiable, DEV/CONS correct, ranking relevance-based, demo buttons removed, DEV/CONS and manual run functional, hourly scheduler with night mode and single-flight, no duplicate jobs, REST and Chrome consistent, three consecutive live cycles without critical errors.

The archive `PRE-RELEASE-0.5.1.zip` contains sources, templates without secrets, documentation and version information. It does not contain `.env`, databases, keys or customer data. No Git tag or publication was made.
## 15. Ranking v2 (change after this audit)

The audit row «Ranking» above describes the state this release shipped with: the feed was ordered by
the heuristic `score` from `radar/core.py`, and the four-dimension `ranking/1` only applied to leads
with a dossier (1 of 222 rows). A follow-up change replaces the feed order with an explainable score.

- `radar/scoring.py` (`ranking/2`): hard gates before scoring (resume, offer/rental, staff vacancy,
  expired, no source link, non-1C, other role), then six named factors — relevance 30, format 20,
  freshness 15, money 15, clarity 10, risk −20…0. An unknown factor never scores zero; its weight is
  redistributed, and every contribution is stored and shown.
- The gated leads are listed under «Аудит отбора» with the reason instead of being silently dropped.
- `ranking/1` is kept as the source of `commercial`/`priorities` and as the last tie-breaker.
- Weights are versioned (`ranking_weights`, `rank_version`/`rank_fingerprint` on every lead) and can be
  changed through `RADAR_FEED_WEIGHTS`; `tools/calibrate_ranking.py` searches the weight grid offline
  and, once 100 exposures have outcomes, fits a logistic calibration on the same factors.
- Measured on the hand-labelled ATLAS sample (60 leads, 34 relevant): precision@10 0.50 → 1.00,
  precision@20 0.35 → 1.00, NDCG@10 0.42 → 1.00. `tests/test_ranking_v2.py` asserts the thresholds and
  prints the metric without network or database access.

Details: `docs/RANKING_V2.md`, report: `docs/ranking-v2-report.md`.

## 16. Источники и точность отбора (изменение после аудита ranking/2)

Замер на рабочей базе показал, что три источника из семи давали 113 лидов и ноль заказов 1С, а
квота срезала лучший источник. Изменения:

- **дефолты источников**: по умолчанию отмечены только OpenRadar, FL.ru, 1CLancer и Weblancer.
  HeadHunter (без API-ключа), Freelancehunt и Freelance.ru сняты с выбора, причина с числами
  замера видна под названием площадки в окне поиска (`sources.source_status()`);
- **HH**: из RSS-запроса убран `employment_form` — фактический ответ показал, что параметр не
  фильтрует, а сбрасывает текстовое условие (в выдаче «Водитель-курьер», «Бариста»); формат теперь
  проверяется локально (`hh.project_only_lead`);
- **квоты**: профильные источники получают `RADAR_SCAN_QUOTA` (60 по умолчанию) вместо окна
  оператора — OpenRadar больше не отдаёт 19 лидов «сверх лимита»; `--scan-limit` задаёт окно
  прогона `--scan-sources-once`;
- **ворота**: `no_link` применяется ко всем источникам (кроме демо-строк), добавлены `equipment`
  (ККМ/Frontol, принтеры, RDP) и `study` (практическое/учебное задание); Weblancer убран из
  «источников 1С по определению», поэтому «1С-Битрикс» больше не считается платформой 1С;
- **метрика**: `radar/quality.py`, команда `python main.py --quality-report`, `GET /api/v1/quality`
  и поле `quality` в `/api/v1/runtime`; новая фикстура `tests/fixtures/source_audit.json`
  (по 15 свежих лидов на источник, размечено вручную). precision 0.944 / recall 1.0 на golden60 и
  0.917 / 1.0 на source_audit, шум в ленте по источникам ≤ 7.7%; все 37 лидов ленты имеют
  источник, ссылку, дату и описание.

Отчёт: `docs/source-quality-report.md`, методика: `docs/SOURCE_QUALITY.md`,
тесты: `tests/test_source_quality.py`.

## 14. Новые площадки: Инфостарт, Kwork, Хабр Карьера (2026-11-22)

- **Инфостарт** (`radar/infostart.py`) — биржа заказов 1С читается через публичный REST
  `/rest/v1/freelance/orders` (страница — SPA, в HTML заказов нет). Извлекаются заголовок,
  описание, бюджет (0 = «по договоренности»), конфигурации и платформа, число предложений, дата
  и ссылка `https://infostart.ru/project/#/orders/<id>`; не больше двух страниц за прогон с
  паузой 2 с, 403/429 — стоп без обхода. Источник профильный и включён по умолчанию.
- **Kwork** (`radar/kwork.py`) — проекты из `window.stateData`: вилка бюджета, число
  предложений, дедлайн, процент найма заказчика; отсев архива, украинских проектов и продажных
  заданий без 1С-задачи. Объём по 1С мал (5–6 проектов на запрос).
- **Хабр Карьера** (`radar/habr.py`) — вакансии помечаются «Вакансия (штат)» и уходят в аудит
  отбора; источник выключен по умолчанию. Getmatch проверен: контент рисует JavaScript,
  публичного JSON нет, не подключён.
- **Дедупликация**: `URL_MIRROR_SOURCES` (`openradar`, `infostart`, `kwork`) — совпадение
  канонической ссылки даёт алиас, а не новую карточку; канонический ключ Инфостарта учитывает
  hash-маршрут заказа.
- **Бюджет прогона**: `RADAR_SCAN_MAX_NEW` (60) — жёсткий потолок новых строк на весь прогон,
  лиды сверх него не сохраняются и возвращаются в следующий раз.

Прогон: 223 → 313 лидов (+86 Инфостарт, +4 Kwork), лента 37 → 116, дублей по URL нет, повторный
прогон добавляет 0. Отчёт: `docs/exchange-sources-report.md`, доступ к площадкам:
`docs/EXCHANGE_SOURCES.md`, тесты: `tests/test_exchange_sources.py` (24 теста на фикстурах).

## 15. Telegram: публичные каналы как индекс ссылок (2026-11-22)

- **Коллектор** (`radar/telegram.py`) читает публичное превью `https://t.me/s/<канал>` без
  авторизации, Bot API и MTProto. Каналы по умолчанию: `distantwork_ru` (заказы Инфостарта) и
  `freelance_1c_updates` (зеркало FL.ru и 1CLancer); настраиваются `RADAR_TELEGRAM_CHANNELS`.
- **Хранится индекс ссылок, а не контент**: канал, номер сообщения, ссылка на пост, дата,
  заголовок, ссылка на первоисточник и фрагмент ≤ 500 символов. Полный текст поста и вложения не
  сохраняются — условия Telegram о лицензировании контента запрещают скрапинг и агрегацию.
- **Дедупликация по канонической ссылке**: `telegram` добавлен в `URL_MIRROR_SOURCES`, поэтому
  пост со ссылкой на уже собранный заказ становится алиасом этого заказа, а не второй строкой.
- **Отсев**: реклама, «ищу исполнителя» без задачи, штатные вакансии, посты без ссылки и без
  признаков 1С, служебные сообщения.
- **Частота**: `RADAR_TELEGRAM_LIMIT` (20 постов на канал, максимум 40), не больше 2 страниц на
  канал, пауза `RADAR_TELEGRAM_MIN_INTERVAL` (1.5 с), 403/429 — стоп без обхода.
- **В облачную обработку не уходит**: `cloud_allowed` для Telegram всегда `False`.

Прогон: 313 → 337 лидов (+24 telegram: 10 из `distantwork_ru`, 14 из `freelance_1c_updates`),
лента 116 → 138, 16 постов распознаны как дубли существующих заказов, повторный прогон добавляет 0,
вызовы моделей 3 → 3. Отчёт: `docs/telegram-report.md`, описание: `docs/TELEGRAM.md`,
тесты: `tests/test_telegram.py` (24 теста на фикстурах, без сети).
