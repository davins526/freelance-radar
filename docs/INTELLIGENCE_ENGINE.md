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
 → RADAR UI                  static/app.js, /api/v1/leads/{id}
```

Этапы выполняются заданиями очереди `processing_jobs` (`qualify`, `deep`) в
`radar/pipeline.py`. Ни один этап не вызывает сеть внутри импортёра.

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


## 7. База данных и совместимость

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

## 8. Тесты

| Файл | Покрытие |
| --- | --- |
| `tests/test_intelligence.py` | классификация, мультикатегории, маршрутизация, доказательства, валидация, досье, рейтинг, сквозной конвейер, независимость лидов, кэш, ошибки моделей, аудит REJECT |
| `tests/test_mvp.py`, `tests/test_rc2.py` | прежний контракт Jev 1.13/1.14 (`RADAR_INTELLIGENCE_V2=0`) — регрессия сохранена |
| `tests/reference_dataset.py` | сборка размеченного набора из реальных публикаций |
| `tests/evaluate_intelligence.py` | оценка A/B/C/D на размеченном наборе (offline и live) |

Команда: `python -m unittest discover -s tests -p 'test_*.py'`.
Результат до изменений: 132 теста, OK. После: **154 теста, OK**
(единственный нестабильный тест `test_jev_http.test_redirect_not_followed` изредка падает
на локальном сокете при полном прогоне и проходит изолированно; к движку не относится).

## 9. Живая проверка (21 ноября 2026)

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

## 10. Разметка и оценка (A/B/C/D)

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

## 11. Известные ограничения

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

## 12. Воспроизведение

```powershell
python -m unittest discover -s tests -p 'test_*.py'
python -m tests.reference_dataset data/acceptance-20261121.sqlite3
python -m tests.evaluate_intelligence --db data/intelligence-live-20261121-b.sqlite3
python -m tests.evaluate_intelligence --live --limit 3 --db-out data/live-check.sqlite3
```

Живой режим использует `PLUSVIBE_API_KEY` из локального `.env`, не печатает ключ и
ограничивает число вызовов (`RADAR_DAILY_MODEL_CALLS`). Для UI: `python main.py`, затем
карточка лида → «Разбор».

