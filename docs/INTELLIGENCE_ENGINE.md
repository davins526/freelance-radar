# Intelligence Engine — Jev 1.14 + DeepSeek V4.1 Flash 1017

Движок коммерческой разведки Radar: два разных модельных этапа, детерминированная
проверка и прозрачный рейтинг. Реализация — `radar/classification.py`, `radar/dossier.py`,
`radar/validation.py`, `radar/ranking.py`, `radar/pipeline.py`, `radar/storage.py`.

## 1. Архитектура

```
SOURCE
 → PYTHON NORMALIZATION      radar/core.py, radar/sources.py (без изменений)
 → PYTHON FILTERS            radar/intake.py, radar/qualification.rule_rejection
 → DEDUPLICATION             radar/dedup.py (без изменений)
 → JEV CLASSIFICATION        radar/classification.py  (typesafe/jev-1.14, prompt jev-commercial/1)
 → DEEPSEEK TECHNICAL        radar/dossier.py         (deepseek-v4.1-flash-1017, prompt deep-radar/4)
 → VALIDATION                radar/validation.py      (детерминированно, Python)
 → COMMERCIAL RANKING        radar/ranking.py         (ranking/1, веса настраиваются)
 → WORK KIND RESOLUTION      radar/taskkind.py        (досье → Jev → сохранённый тип → правило)
 → RADAR UI                  static/app.js, /api/v1/leads/{id}
```

Этапы выполняются заданиями очереди `processing_jobs` (`qualify`, `deep`) в
`radar/pipeline.py`. Ни один этап не вызывает сеть внутри импортёра.

Если этап `qualify` не может выполниться по конфигурации (Jev выключен, источник не
разрешён, нет ключа модели), задание получает терминальный статус `skipped`, а не
`completed`: заглушка не считается вердиктом и не блокирует повторную обработку после
смены настроек. Подробности — в §7 и §8.

### Ответственности

| Компонент | Что делает | Чего не делает |
| --- | --- | --- |
| Jev 1.14 | природа публикации, виды работ, коммерческая релевантность, маршрут | не пишет досье, не считает прибыль |
| DeepSeek 1017 | технический разбор, требования, риски, вопросы, досье | не классифицирует коммерческую природу, не придумывает бюджет |
| Python | нормализация, дедупликация, валидация, финансовые расчёты, хранение, рейтинг | не подменяет семантику модели списками правил |
| Radar UI | представление, ручные решения, аудит | не меняет автоматические решения скрытно |

## 2. Jev — коммерческая классификация

### Контракт провайдера

`POST https://plusvibeapi.ru/v1/decisions`, тело `{model, state, questions}`, ответ
`{object:"decisions", model, answers, usage}`. По [OpenAPI](https://plusvibeapi.ru/api/openapi)
поддерживаются четыре примитива вопроса: `noul`, `choice`, `score`, `box`.
Свободного текста в ответе нет, поэтому:

- мультикатегорийность выражена **отдельным `noul`-вопросом на каждую категорию**;
- «объяснение» и «цитаты-доказательства» формирует Python из ответов и исходного текста
  (`classification.explain`, `classification.evidence`), а не модель;
- исходные `answers`, `confidence` и распределения `probabilities` сохраняются как есть.

### Вопросы (`classification.QUESTIONS`, версия `jev-commercial/1`)

| Имя | Тип | Смысл |
| --- | --- | --- |
| `nature` | choice | `CLIENT_PROJECT`, `EMPLOYMENT_VACANCY`, `SERVICE_OFFER`, `ADVERTISEMENT`, `OTHER`, `UNKNOWN` |
| `work_project_development` | noul | новая разработка: проект, модуль, отчёт, обработка, печатная форма |
| `work_customization` | noul | доработка существующей конфигурации или расширения |
| `work_integration` | noul | обмен или интеграция с внешней системой/API |
| `work_configuration` | noul | настройка штатными средствами без кода |
| `work_consultation` | noul | консультация, обучение, методическая помощь |
| `work_support` | noul | сопровождение, инциденты, поддержка |
| `work_other` | noul | иная работа по 1С |
| `relevance` | score (3 уровня) | релевантность профилю команды, 0–100 после нормализации |
| `housing` | noul | ЖКХ, начисления, ЕПД, РКБ, лицевые счета |
| `one_c` | noul | платформа 1С:Предприятие (не только Битрикс) |
| `commercial` | noul | запрошена оплачиваемая работа; неизвестная цена ≠ бесплатно |
| `sufficient` | noul | достаточно данных, чтобы отличить работу и её связь с 1С |

`state` одного запроса: `title`, `description` (редактированные, до 7500 символов),
`description_excerpt`, `format`, `team` (из `RADAR_TEAM_PROFILE`) и
`specialization` — текстовый профиль специализации команды.
Каждая публикация анализируется отдельным запросом: история других лидов не передаётся.

### Нормализация

`classification.normalize` проверяет примитивы и типы, переводит `choice` в перечисление,
`score` — в 0–100, складывает `work_types` в словарь `{CATEGORY: probability}` и
дублирует `preliminary_score`/`housing`/`confidence` для существующей финансовой логики.
Структурная ошибка → `InvalidModelResponse` → ограниченный повтор задания.

### Маршрутизация

`classification.route(values, excerpt=...)`, пороги настраиваются:

| Переменная | По умолчанию | Роль |
| --- | --- | --- |
| `RADAR_KEEP_THRESHOLD` | 75 | минимальная релевантность для KEEP |
| `RADAR_REVIEW_THRESHOLD` | 45 | граница «нет данных» |
| `RADAR_JEV_CONFIDENCE_PERCENT` | 65 | минимальная уверенность для автоматического решения |

Правила: низкая уверенность или `sufficient < 0.70` → REVIEW; предложение услуг/реклама
с релевантностью ниже KEEP → REJECT; штатная вакансия без коммерческого запроса → REJECT;
отсутствие 1С и интеграций при релевантности ниже REVIEW → REJECT; KEEP требует
`CLIENT_PROJECT`, релевантность ≥ KEEP, `one_c ≥ .75` или `integration ≥ .80`,
`commercial ≥ .70`. Усечённое описание никогда не ведёт к REJECT.

REJECT не удаляет запись: публикация остаётся в БД, доступна в фильтре `route=REJECT`
и может быть разобрана повторно (`RADAR_REJECT_ANALYSIS=1`).


## 3. DeepSeek — технический аналитик

Модель `deepseek-v4.1-flash-1017`, промпт `deep-radar/4`, JSON-режим, `temperature=0.1`,
`max_tokens=2400`. В запрос входят: версионированные системные инструкции, профиль команды
(`team`), результаты Jev (`jev_classification`: природа, виды работ, релевантность,
уверенность), полный редактированный текст публикации и требуемая схема.

### Схема ответа (расширена в v4)

`summary`, `task_category`, `work_kind`, `configuration` (перечисление
`1C:ERP|1C:УТ|1C:БП|1C:ЗУП|1C:УНФ|1C:ЖКХ|OTHER_1C|NON_1C|UNKNOWN`), `configuration_quote`,
`platform_version`, `external_systems`, `api_protocols`, `integration_endpoints`,
`functional_requirements`, `technical_requirements`, `deliverables`, `dependencies`,
`constraints`, `required_skills`, `scope`, `complexity`, `estimated_hours`, `budget`,
`deadline`, `urgency`, `facts`, `assumptions`, `unknowns`, `questions`, `risks`,
`fit_reason`, `delegation_possible`, `repeatability`, `product_potential`,
`recommendation`, `confidence`.

### Доказательность

- `facts`, `external_systems`, `api_protocols` сохраняются только если фрагмент дословно
  присутствует в тексте (нормализация регистра, «ё», пробелов).
- `budget` и `deadline` принимаются только с дословной цитатой; иначе `null`.
- `configuration` принимается только при поддерживаемом значении **и** цитате,
  называющей конфигурацию. Иначе `UNKNOWN` — конфигурация не угадывается.
- `estimated_hours` снимается при `confidence < 0.5` или усечённом описании.
- Подтверждённое (`facts`), предположения (`assumptions`) и неизвестное (`unknowns`)
  разделены и не дублируются.

## 4. Валидация (`radar/validation.py`)

| Проверка | Поведение |
| --- | --- |
| JSON и обязательные поля | ошибка схемы → ограниченный повтор задания, затем REVIEW |
| Типы и диапазоны | вероятности 0–1, релевантность 0–100, конфигурация из перечня |
| Согласованность категорий | предложение услуг с высокой релевантностью, вакансия без проекта, интеграция против `work_kind` |
| Ссылки на доказательства | цитата вне текста не подтверждается и отделяется |
| Противоречия | расхождения Jev и досье фиксируются в `warnings`, не в REJECT |
| Полнота | `complete` = есть `summary` и хотя бы одна подтверждённая цитата |

`validation.safe_route`: невалидная классификация → REVIEW; `validation.apply_dossier`:
невалидное досье → REVIEW, валидное — маршрут не меняется. Модельная ошибка никогда не
превращается в коммерческий REJECT, исходные ответы сохраняются.

## 5. Контекст, кэш и происхождение

- Отдельный HTTP-запрос на каждый лид; межлидовый контекст не передаётся.
- Ключ кэша: `sha256([model, prompt_version, state])` — смена промпта или текста
  автоматически инвалидирует этап.
- При изменении публикации `upsert` сбрасывает `qualification`, `dossier`, `validation`,
  `commercial_classification`, `priorities`, `task_type`, `verified_configs` и ставит
  задачу `qualify` заново; неизменённые этапы не пересчитываются.
- `intelligence_runs` хранит по каждому ответу: `stage`, `model`, `prompt_version`,
  `source_hash`, `raw`, `structured`, `prompt_tokens`, `completion_tokens`, `cost`,
  `duration_ms`, `status`, `created_at`. Просмотр: `GET /api/v1/leads/{id}/intelligence`.
- `model_calls` и `model_cooldowns` продолжают ограничивать суточные расходы и повторы
  после 401/402/429.

## 6. Коммерческий рейтинг (`radar/ranking.py`)

| Измерение | Источник | Вес по умолчанию |
| --- | --- | --- |
| `TECHNICAL_FIT` | релевантность Jev, виды работ, конфигурация (ЖКХ — приоритет), сложность | 40 |
| `COMMERCIAL_VALUE` | бюджет из публикации, расчётная прибыль, повторяемость, тиражирование | 30 |
| `URGENCY` | срок из публикации или оценка досье | 10 |
| `INFORMATION_RELIABILITY` | уверенность Jev, покрытие факторов, число неизвестных | 20 |

`OVERALL_PRIORITY` — взвешенное среднее по доступным измерениям; технически нерелевантная
публикация ограничена 40; REJECT имеет приоритет 0. Финансовые метрики считает Python
(`dossier.commercial`), модель не поставляет прибыль. Неизвестный бюджет не равен нулю:
`COMMERCIAL_VALUE` остаётся `None`, вес не учитывается. Веса меняются через
`RADAR_PRIORITY_WEIGHT_*`; существующие `RADAR_RANK_WEIGHT_*` для `commercial.attractiveness`
сохранены. `commercial_rank` = `OVERALL_PRIORITY`, если он рассчитан.

**Порядок ленты считает не этот модуль.** Сортировка идёт по объяснимому скору `ranking/2`
(`radar/scoring.py`): жёсткие ворота отбора плюс шесть факторов, без досье и без ИИ, поэтому
оценка есть у каждого лида, а не только у прошедших платные этапы. `ranking/1` остаётся
источником `commercial`/`priorities` и последним tie-breaker (`commercial_rank`) при равных
оценках. Описание: `docs/RANKING_V2.md`, метрика и калибровка — `docs/ranking-v2-report.md`,
`tools/calibrate_ranking.py`. Веса `ranking/2` настраиваются отдельным префиксом
`RADAR_FEED_WEIGHTS` / `RADAR_FEED_WEIGHT_*`, чтобы не пересекаться с `RADAR_RANK_WEIGHT_*`
(общий фактор «clarity»).


## 7. Тип работы (DEV/CONS) и предварительная оценка

Один резолвер — `radar/taskkind.py` — используется и в Python-payload (`Store.unpack`), и в
SQL-фильтрах: функция `task_kind(dossier, qualification, task_type, title, description,
include_rule, demo)` регистрируется на каждом соединении, поэтому фильтр и карточка не
могут разойтись. Порядок доверия:

| Шаг | Источник | `task_kind_source` | Что это значит |
| --- | --- | --- | --- |
| 1 | `dossier.task_category` (DeepSeek) | `dossier` | технический разбор, самый надёжный |
| 2 | `qualification.value.work_types` (Jev v2, `jev-commercial/1`) | `classification` | мультикатегория с вероятностями |
| 3 | `qualification.value.category` (старый контракт Jev) | `legacy` | одиночная категория |
| 4 | сохранённый `leads.task_type` | `stored` | результат этапов `classify`/`deep` |
| 5 | локальное правило по тексту | `rule` | предварительно, без ИИ |
| — | сигнала нет | `''` | тип не определён |

Правило (`taskkind.from_text`) срабатывает только на явных глаголах разработки и
консультации (`доработ`, `отчёт`, `обработ`, `интеграц`, `обмен`, `консульт`, `обучен`, …).
При равном числе совпадений возвращается `unclear`, а не произвольная сторона. Демо-строки
правило не размечает (их текст синтетический), сохранённый модельный вердикт оно не
перекрывает.

`GET /api/v1/leads` возвращает `effective_task_type` и `task_kind_source`; UI помечает
`rule` знаком **≈** и подсказкой «Тип работы определён по тексту, без ИИ — предварительно».
`GET /api/v1/leads?counts=1` отдаёт:

- `modes` — число лидов с типом `development`/`consultation` при текущих фильтрах;
- `modes_preliminary` — из них те, чей тип определён только правилом (`task_kind_source='rule'`);
- `matched` — размер текущей выборки (при `work_mode=all` — сумма по всем типам).

Фильтр `task_type=pending` («Без оценки ИИ») означает «нет модельного вердикта»: строки
отбираются по `MODEL_TASK_KIND` (без правила), а payload в этой выборке отдаёт только
модельный тип (`task_kind_source` = `''` или `stored`). Иначе под фильтром появлялись бы
чипы «Разработка ≈», хотя выборка обещает отсутствие оценки ИИ. В остальных выборках тот
же лид сохраняет предварительный тип. CSV-экспорт содержит `effective_task_type` и
`task_kind_source` рядом с `task_type`, чтобы потребитель файла видел тот же тип, что и
пользователь интерфейса.

## 8. База данных и совместимость

Миграции аддитивные (`radar/crm.py`, `setup`), выполняются при открытии БД:

| Объект | Назначение |
| --- | --- |
| `leads.commercial_classification` | проверенная классификация Jev (значения, ответы, цитаты) |
| `leads.priorities` | измерения рейтинга и итоговый приоритет |
| `leads.validation` | результат проверки досье, предупреждения, подозрение на false negative |
| `intelligence_runs` | аудит каждого модельного ответа с версией промпта и хэшем текста |

Существующие поля (`qualification`, `dossier`, `route`, `manual_route`, `task_type`,
`commercial_rank`, `analysis_history`, `publication_versions`) сохранены. Автоматический
маршрут (`route`) и решение команды (`manual_route`) остаются раздельными. DEV/CONS
(`TASK_KIND`), консультант, писатель, история, фильтры, фоновые задания и REST-контракты
не изменены: новые поля только добавляются, `effective_task_type` считается как раньше.

`GET /api/v1/leads/{id}` возвращает новые поля вместе с остальной карточкой,
`GET /api/v1/leads/{id}/intelligence` — журнал модельных ответов. В карточке появились
блоки «Коммерческая классификация Jev», «Коммерческий приоритет» и «Проверка выводов модели».

### Статусы заданий очереди

| Статус | Значение | Повтор |
| --- | --- | --- |
| `queued` | ждёт исполнителя | — |
| `running` | выполняется | прерванные возвращаются в `queued` при старте |
| `completed` | этап выполнен, результат — вердикт модели | не пересоздаётся для той же версии |
| `skipped` | этап **не выполнялся** по конфигурации (Jev выключен, источник не разрешён, нет ключа) | не ошибка, повторы не нужны; после смены настроек ставится в очередь без `force` |
| `failed` | ошибка выполнения | `POST /api/v1/jobs/{id}/retry` |
| `skipped_stale` | объявление обновилось, результат устарел | новая версия ставится в очередь сама |

`skipped` — терминальный статус для текущей версии, но не результат. `_queue_pipeline`
игнорирует такие задания при поиске «уже обработано» и возвращает то же задание в очередь,
как только `cloud_allowed(lead)` **и** `RADAR_JEV_ENABLED` **и** ключ модели разрешают
этап (`storage.qualification_ready`). Пока конфигурация не изменилась, повторный опрос
возвращает `created: false` и не плодит события.

Массовый перезапуск — `POST /api/v1/pipeline/requeue-skipped`: ставит в очередь все лиды,
у которых последнее `qualify`-задание имеет статус `skipped`, и отвечает
`{skipped, queued}`; если конфигурация всё ещё блокирует работу, добавляется `warning` с
тем, какую переменную включить. Кнопка «Перезапустить пропущенные» в диалоге «Очередь
задач» вызывает этот маршрут. Старые заглушки, сохранённые прежними сборками как
`completed`, переводятся в `skipped` при открытии БД (`crm.normalize_skipped_jobs`,
идемпотентно, только при сохранённой причине заглушки).

`GET /api/v1/runtime` описывает фактическую конфигурацию, чтобы «пустая лента» не выглядела
дефектом: `mvp`, `async_search`, `db_path` (абсолютный путь к открытой БД),
`cloud_sources` (разобранный `RADAR_CLOUD_SOURCES`) и `warnings` — человекочитаемые
причины пустой выдачи (нет площадок в `RADAR_CLOUD_SOURCES`, пустой `RADAR_POLL_SOURCES`,
пустая база). Футер и пустое состояние интерфейса показывают те же предупреждения.

## 9. Тесты

| Файл | Покрытие |
| --- | --- |
| `tests/test_intelligence.py` | классификация, мультикатегории, маршрутизация, доказательства, валидация, досье, рейтинг, сквозной конвейер, независимость лидов, кэш, ошибки моделей, аудит REJECT |
| `tests/test_mvp.py`, `tests/test_rc2.py` | прежний контракт Jev 1.13/1.14 (`RADAR_INTELLIGENCE_V2=0`) — регрессия сохранена |
| `tests/test_recovery.py` | путь к БД от каталога проекта, `work_mode`, валидация фильтров, сохранённый режим, повторная обработка |
| `tests/test_skipped_jobs.py` | переходы `completed`→`skipped`, повтор без `force` после смены конфигурации, миграция старых заглушек, массовый перезапуск, `PATCH` организации, неизвестный `sort` |
| `tests/test_remaining_defects.py` | выборка «Без оценки ИИ», CSV с `effective_task_type`, `db_path`/`cloud_sources`/`warnings`, `--backup` на существующий путь |
| `tests/reference_dataset.py` | сборка размеченного набора из реальных публикаций |
| `tests/evaluate_intelligence.py` | оценка A/B/C/D на размеченном наборе (offline и live) |

Команда: `python -m unittest discover -s tests -p 'test_*.py'`.
Результат до изменений: 132 теста, OK. После правок 0.5.1: **190 тестов, OK**
(единственный нестабильный тест `test_jev_http.test_redirect_not_followed` изредка падает
на локальном сокете при полном прогоне и проходит изолированно; к движку не относится).

## 10. Живая проверка (21 ноября 2026)

`python -m tests.evaluate_intelligence --live --limit 12 --db-out data/intelligence-live-20261121-b.sqlite3`
— сбалансированная выборка (KEEP/REVIEW/REJECT) из `data/reference/labelled.json`,
реальный ключ PlusVibe из локального `.env`, лимит расходов `RADAR_DAILY_MODEL_CALLS=24`.

| Показатель | Значение |
| --- | --- |
| Публикаций / модельных вызовов | 12 / 24 (все задания `completed`) |
| Jev: токены вход/выход, средняя задержка | 16 031 / 3 388, 1 945 мс |
| DeepSeek: токены вход/выход | 18 778 / 11 819 |
| Precision (KEEP) A / C / D | 1.0 / 1.0 / 1.0 |
| Recall (KEEP) A / C / D | 0.5 / 0.5 / 0.5 |
| False REJECT rate | 0.0 |
| False KEEP rate | 0.0 |
| DeepSeek-alone recall | 0.0 (рекомендации `review`, коммерческую природу он не решает) |
| Точность видов работ | 0.48 |
| Точность конфигурации | 0.42 |
| Полнота досье | 0.927 |

Наблюдения: обе чистые интеграции (`1С:УТП ↔ Prom.ua`, `1С:УНФ`) получили KEEP;
короткие объявления с уверенностью Jev ниже порога ушли в REVIEW, а не в REJECT —
именно этого требует политика. Ни одна публикация с меткой KEEP не была отклонена.
Подробный отчёт: `docs/intelligence-evaluation-20261121.json`.

### Стоимость

Каталог PlusVibe отдаёт тарифы в ₽ за 1M токенов: `typesafe/jev-1.14` — 7.4 вход / 0 выход,
`deepseek-v4.1-flash-1017` — 2 вход / 8 выход (вариант по умолчанию). Для прогона:
Jev ≈ 0.12 ₽, DeepSeek ≈ 0.13 ₽, итого ≈ 0.25 ₽ за 12 публикаций (~0.02 ₽ за публикацию).
Если тариф каталога трактовать как цену за 1K токенов, тот же прогон стоит ≈ 250 ₽
(~21 ₽ за публикацию). Провайдер не вернул поле `cost`, поэтому фактическое списание
нужно сверять в биллинге; `intelligence_runs.cost` заполняется, когда провайдер его отдаёт.
Суммарно за прогон: 50 016 токенов, ~25 000 токенов на публикацию (Jev + DeepSeek).

## 11. Разметка и оценка (A/B/C/D)

Разметка: `data/reference/labelled.json` — 49 публикаций (47 реальных из
`data/acceptance-20261121.sqlite3`, 2 синтетические ЖКХ с пометкой `origin: synthetic`).
Поля: `id`, `source`, `title`, `description`, `label` (KEEP/REVIEW/REJECT),
`work_types`, `configuration`, `note`. Набор расширяется до 100–200 записей добавлением
строк в `tests/reference_dataset.py` и повторной сборкой.

Конфигурации сравнения: **A** — только Jev (`classification.route`), **B** — только
DeepSeek (`recommendation` → маршрут), **C** — Jev + DeepSeek (сохранённый `route`),
**D** — C + валидация. Метрики: precision/recall по KEEP, false REJECT rate, false KEEP rate,
точность видов работ и конфигурации, полнота досье, токены и задержка.

Ограничение: 12 живых публикаций — недостаточно для статистически калиброванных
вероятностей. Числа выше — измерение на выборке, а не гарантия качества.

## 12. Известные ограничения

1. `POST /v1/decisions` не возвращает свободный текст: объяснение и цитаты формирует Python.
   Это осознанное ограничение контракта, а не модели.
2. Категория `box` (изображения) не используется: публикации текстовые.
3. `configuration` остаётся `UNKNOWN`, если модель не привела дословную цитату —
   на коротких объявлениях это снижает точность конфигурации.
4. Уверенность Jev на коротких публикациях часто ниже порога 0.65, поэтому часть
   релевантных задач остаётся в REVIEW; порог настраивается.
5. Провайдер не возвращает стоимость вызова для этих моделей; `cost` в
   `intelligence_runs` остаётся `NULL`, оценка считается по каталогу.
6. `RADAR_REJECT_ANALYSIS` расходует платные вызовы на отклонённые публикации —
   включайте выборочно.
7. Разметка набора выполнялась одним ревьюером; для калибровки нужен второй независимый.

## 13. Воспроизведение

```powershell
python -m unittest discover -s tests -p 'test_*.py'
python -m tests.reference_dataset data/acceptance-20261121.sqlite3
python -m tests.evaluate_intelligence --db data/intelligence-live-20261121-b.sqlite3
python -m tests.evaluate_intelligence --live --limit 3 --db-out data/live-check.sqlite3
```

Живой режим использует `PLUSVIBE_API_KEY` из локального `.env`, не печатает ключ и
ограничивает число вызовов (`RADAR_DAILY_MODEL_CALLS`). Для UI: `python main.py`, затем
карточка лида → «Разбор».

Пилотный прогон на отобранных лидах идёт мимо общей очереди: `python tools/pilot_qualify.py --ids 1,2,3`
(не более 20 id) ставит в очередь только выбранные карточки и забирает задания через
`process_one(..., lead_ids=...)`, поэтому остальные строки очереди остаются нетронутыми и бюджет
не расходуется на них. Скрипт сначала проверяет остаток `RADAR_DAILY_MODEL_CALLS` и печатает план;
`--dry-run` показывает его без вызовов. Отчёт пилота 22.11.2026: `docs/pilot-cloud-20261122.md`.

