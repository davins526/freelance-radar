# Жизненный цикл лида: актуальность, архив, устаревание, безопасная очистка

Дата: 22.11.2026 · репозиторий `<repo>` · задача `t_f8367f99`
Ранжирование: `ranking/2+r5:2100e0c4ce` — **не менялось** (precision 0.944, recall 1.0,
false_gate 0.0, мусор openradar 0.069 — те же числа, что до задачи).

## 1. Что появилось

| Файл | Что внутри |
|---|---|
| `radar/lifecycle.py` (новый) | схема, политика, очередь проверки ссылок, архивация, восстановление, очистка, отчёт прогона |
| `radar/storage.py` | аддитивная миграция, фильтр `route=archive`, блок `archive` в карточке, возврат в ленту при повторной публикации, счётчики |
| `main.py` | `PATCH /archive`, `/restore`, `/keep-active`, `DELETE /leads/{id}`, `?route=archive&reason=…`, `GET /api/v1/lifecycle`, `--lifecycle-once [--dry-run] [--purge]`, новые колонки экспорта |
| `radar/quality.py` | архив и очередь проверки ссылок в `/api/v1/quality` и `--quality-report` |
| `radar/schedule.py` | ежедневная часть цикла внутри прогона планировщика |
| `static/app.js`, `index.html`, `styles.css` | вкладка «Архив», фильтр причины, действия в карточке, метки в ленте |
| `tests/test_lifecycle.py` (новый) | 43 теста: 12 сценариев задания + очередь, идемпотентность, миграция, API |
| `.env.example`, `docs/OPERATIONS.md`, `tools/check_db.py` | настройки, инструкция, счётчик архива в проверке базы |

## 2. Схема и миграция

Добавлено в `leads` (только `ALTER TABLE … ADD COLUMN`, ни одна строка не переписана):

| Поле | Значение по умолчанию | Смысл |
|---|---|---|
| `source_status` | `unknown` | судьба объявления на площадке: `active` / `closed` / `expired` / `unknown` / `unavailable` |
| `last_checked_at` | `''` | когда последний раз проверяли ссылку |
| `closed_at` | `''` | когда достоверно подтверждено закрытие |
| `archived_at` | `''` | когда лид ушёл в архив (единственный признак «в архиве») |
| `archive_reason` | `''` | `closed` / `expired` / `stale` / `rejected` / `duplicate` / `manual` / `other` |
| `keep_active` | `0` | «Закрепить в ленте»: единственный флаг, защищающий от политики 7 дней (У1) |

Новые таблицы: `lead_fingerprints` (компактная запись после физического удаления) и
`lifecycle_runs` (журнал прогонов, хранится 200 последних).

CRM-`status` и `source_status` не смешиваются: первый — наша работа с лидом, второй — судьба
объявления. Проверка ссылок не пишет `status`, архивация не пишет `source_status`, кроме
достоверного закрытия.

**Проверено на копии прод-БД** (`data/radar-mvp-test.sqlite3` → копия через `sqlite3.backup`,
прод не открывался на запись):

```
BEFORE    {"leads": 337, "feed": 144, "audit": 193, "events": 697}
MIGRATED  {"leads": 337, "feed": 144, "audit": 193, "archived": 0, "events": 697,
           "interactions": 0, "versions": 363, "jobs": 171, "identity": 337, "quick": "ok"}
REOPEN    те же числа (повторное открытие ничего не меняет)
```

`PRAGMA quick_check` = `ok`, `integrity_check` = `ok`, `foreign_key_check` пуст, ни одна
строка не потеряна.
Тест `MigrationTests` дополнительно собирает базу старой схемы (v0.2) с одной строкой:
после открытия появляются все шесть колонок со значениями по умолчанию, строка остаётся,
таблицы созданы, повторное открытие идемпотентно.

## 3. Политика: пороги и настройки

| Переменная | По умолчанию | Что делает |
|---|---|---|
| `RADAR_LIFECYCLE_ENABLED` | `1` | ежедневная часть цикла внутри прогона планировщика |
| `RADAR_ARCHIVE_AFTER_DAYS` | `7` | необработанный лид старше N дней уходит в архив (1…365) |
| `RADAR_LINK_CHECK_HOURS` | `24` | не чаще одной проверки ссылки на лид (1…720) |
| `RADAR_LINK_CHECK_BATCH` | `30` | не больше N ссылок за прогон (0…200) |
| `RADAR_LINK_CHECK_PAUSE` | `2` | пауза между запросами, секунды (0…60) |
| `RADAR_LINK_CHECK_TIMEOUT` | `8` | таймаут одного запроса (2…60) |
| `RADAR_LINK_CHECK_MAX_SECONDS` | `120` | потолок времени на весь батч (10…3600) |
| `RADAR_LINK_CHECK_STARVE_DAYS` | `14` | антиголодание: не проверяли дольше — в начало очереди |
| `RADAR_PURGE_AFTER_DAYS` | `90` | физическая очистка архивных записей старше N дней (30…3650) |
| `RADAR_PURGE_ENABLED` | `0` | разрешить очистку в планировщике (по умолчанию только вручную) |

Возраст считается от `published_at`; если площадка даты не дала — от `first_seen`.

**Защищены от автоматической архивации** (и от закрытия, и от возраста):
CRM-статусы `contacted`, `client`, `considering`, `applied`, `ready`, `favorite=1`,
`keep_active=1`. Лиды с `rank_gate <> ''` (аудит отбора) **не трогаются вообще**:
ни архивация, ни очистка, ни ручная архивация через API (`400`).

**Разрешено архивировать** завершённые отрицательные исходы `rejected`, `no_response`,
`failed_interview` — с причиной «Отклонено» и полной историей (У2). Любой CRM-исход, кроме
`new`/`ready`, навсегда блокирует физическое удаление.

## 4. Как работает проверка ссылок

1. Очередь строится из лидов ленты: не демо, не аудит, не в архиве, есть `url`, и
   `last_checked_at` пуст или старше `RADAR_LINK_CHECK_HOURS`.
2. Порядок (У3): сначала «голодающие» (не проверялись дольше
   `RADAR_LINK_CHECK_STARVE_DAYS`), затем ни разу не проверенные, затем самые просроченные;
   внутри группы — по старшинству `last_checked_at`, при равенстве — по `id`. Порядок
   детерминирован и воспроизводится (тест `QueueTests`).
3. Один запрос GET с паузой `RADAR_LINK_CHECK_PAUSE`, таймаутом и потолком времени на батч.
   Никакого обхода блокировок: 403/429 не повторяются, `Retry-After` не игнорируется паузой.
4. Классификация ответа:

| Ответ площадки | `source_status` | Закрытие? |
|---|---|---|
| 404 / 410 на карточке | `closed` | да |
| 200 + явный признак («заказ закрыт/снят», «вакансия закрыта», «страница не найдена»…) | `closed` | да |
| 200 без признаков | `active` | нет |
| 403, 429, 5xx, таймаут, DNS, обрыв, CAPTCHA/заглушка | `unavailable` | **нет** |
| прочие коды (400, 401, 451…) | `unknown` | нет |

   Признаки ищутся в заголовке и начале страницы (первые ~2500 символов): ссылка «другие
   закрытые заказы» в подвале живой заказ не закрывает (есть отдельный тест).
5. Каждая проверка — событие `lead_events`: `link_checked` (результат, HTTP, причина) плюс
   `closed` или `unavailable`. Отсутствие объявления в очередной порции сбора закрытием не
   считается — сбор этого поля вообще не пишет.

Живая проверка на копии прод-БД (3 ссылки fl.ru, пауза 2 с, таймаут 8 с): все три ответили
таймаутом → `unavailable`, `closed_at` пуст, в архив никто не ушёл, `archive_reason='closed'`
= 0. Это ровно то поведение, которого требует критерий 4.

## 5. Архив, восстановление и «закрепить»

* `archived_at` — единственный признак: лид исчезает из ленты, счётчиков ленты, чата и
  `--top`, но остаётся в `route=archive` с причиной и полной историей.
* Восстановление — одно действие (`PATCH /restore` или кнопка): `archived_at` и
  `archive_reason` очищаются, `closed_at` сбрасывается, `source_status` из `closed`
  становится `unknown` (следующая проверка решит заново). В истории — событие `restored`.
* **У1:** `gate_override` («Вернуть в ленту» из аудита) возвращает лид в ленту, но политику
  7 дней не отменяет — он архивируется как обычный. Защищает только `keep_active`
  («Закрепить в ленте»), CRM-статус или избранное. Оба действия пишут разные события
  (`gate_override_restored` / `keep_active_set`). Тест
  `test_keep_active_protects_but_gate_override_does_not`.
* Повторная публикация: если площадка изменила объявление (изменился `content_hash` или
  дата публикации), архивный лид сам возвращается в ленту (`restored`, `trigger=republication`).
  Повторный сбор того же текста лид не возвращает — иначе он «прыгал» бы из архива в ленту
  на каждом прогоне.

## 6. Физическая очистка

Удаляются только архивные записи старше `RADAR_PURGE_AFTER_DAYS` **и** при одновременном
выполнении всех условий:

* `status IN ('new','ready')` (любой CRM-исход — история, остаётся навсегда);
* нет `interactions`, `commercial_events`, неслужебных `lead_events`, `processing_jobs`,
  `analysis_history`, `ranking_exposures`, `notices`, `model_results`, `intelligence_runs`;
* нет связей `lead_identity` с другой карточкой и чужих `publication_aliases`;
* не больше одной версии публикации (первый снимок заменяется отпечатком, вторая версия —
  это уже история изменений);
* `keep_active=0`, лид не из аудита, не демо.

Перед удалением **обязательна резервная копия**: `purge()` без `backup` бросает `ValueError`
и ничего не удаляет; `--lifecycle-once --purge` сам создаёт
`data/backups/radar-before-purge-<дата>.sqlite3` и печатает путь. Вместо строки остаётся
компактный отпечаток в `lead_fingerprints` (`source`, `external_id`, `content_hash`,
каноническая ссылка, заголовок, даты, агрегированные исходы). Повторный сбор такой
публикации распознаётся (`fingerprint_matched`) и не создаёт «новый» лид вслепую.

**Измерение на копии прод-БД** (архивным записям условно проставлено 120 дней):

```
кандидатов 96 · можно удалить 19 · заблокировано 77
причины блокировки: processing_jobs 76, other_events 77, analysis_history/model_results/
intelligence_runs 15, ranking_exposures 6, версии публикации 4, publication_aliases 4,
keep_active 1
```

То есть очистка реально работает, но не трогает ничего, где есть следы работы. Это
намеренно консервативно: «при сомнении — не удалять».

## 7. Ручное управление

API:

| Метод | Путь | Ответ |
|---|---|---|
| `PATCH` | `/api/v1/leads/{id}/archive` `{"reason": "…"}` | `200` + карточка; `400` на неизвестную причину или лид аудита; `404` если нет |
| `PATCH` | `/api/v1/leads/{id}/restore` `{}` | `200` + карточка |
| `PATCH` | `/api/v1/leads/{id}/keep-active` `{"value": true|false}` | `200` + карточка |
| `DELETE` | `/api/v1/leads/{id}` | `200` + отпечаток; `409` со списком `blockers`; `404` если нет |
| `GET` | `/api/v1/leads?route=archive&reason=…` | архив с причиной; `400` на неизвестную причину или `reason` без `route=archive` |
| `GET` | `/api/v1/lifecycle` | очередь проверки ссылок и последний прогон |

Интерфейс (проверено в браузере на копии прод-БД, скриншоты `reports/archive-list.png`,
`reports/archive-card.png`):

* вкладка **«Архив»** со счётчиком (96) и фильтром причины; в строке — метка причины
  («Устарел», «Вручную», «Снято заказчиком»…);
* в карточке — строка «Актуальность объявления: … · проверено … · в архиве с … · причина …»;
* кнопки **«В архив»** (с выбором причины), **«Вернуть в ленту»**, **«Закрепить в ленте» /
  «Снять закрепление»**, **«Удалить окончательно»** (два подтверждения);
* метки в ленте: «закрыт на площадке», «источник недоступен» (не закрытие), «закреплён»;
* все действия попали в историю: `archived`, `restored`, `keep_active_set`,
  `link_checked`, `closed`, `unavailable`.

Проверенные в браузере сценарии: возврат из архива (счётчик 96 → 95, лид в ленте),
закрепление (метка «закреплён»), ручная архивация (причина «Вручную», фильтр архива по
причине показывает ровно эту запись), отказ в удалении с историей
(`409`: «закреплён в ленте (keep_active); processing_jobs: 1; other_events: 2»),
успешное удаление записи без истории (`200`, карточка закрылась, `GET` → `404`).

## 8. Фоновые процессы

* Планировщик: после сбора и очереди выполняет `lifecycle.run()` (проверка ссылок →
  архивация по закрытию/возрасту → очистка только при `RADAR_PURGE_ENABLED=1`), результат
  пишется в `summary.lifecycle` прогона. Ошибка жизненного цикла не валит сбор.
* CLI: `--lifecycle-once` (полный прогон), `--dry-run` (только отчёт, ничего не пишет),
  `--purge` (с автоматическим бэкапом).
* Идемпотентность: проверенная ссылка не проверяется 24 часа, архивный лид не архивируется
  повторно, очистка не находит, чего удалить. Тест `test_second_run_of_the_day_changes_nothing`:
  второй прогон — `checked 0`, `archived 0`, `revision` не изменился.
* Отчёт прогона: `checked`, `active`, `closed`, `unavailable`, `unknown`, `errors`,
  `archived` (+ `archived_closed`/`archived_stale`), `skipped_protected`, `purged`,
  `purge_blocked`, `check_stopped` (если сработал потолок времени), `stop`.

## 9. Доказательства по 12 сценариям

| № | Сценарий | Тест | Что доказано |
|---|---|---|---|
| 1 | новый заказ остаётся в ленте | `FeedMembershipTests.test_new_lead_stays_in_feed` | `archive_stale` архивирует 0, лид в ленте, `archived=False` |
| 2 | старше 7 дней без обработки → архив `stale` | `AgeingTests.test_old_lead_is_archived_as_stale`, `test_age_falls_back_to_first_seen_when_no_published_date`, `test_threshold_is_configurable` | причина `stale`, `archived_at` заполнен, событие `archived`; возраст от `published_at`, иначе от `first_seen`; порог из `RADAR_ARCHIVE_AFTER_DAYS` |
| 3 | закрытый на площадке → архив `closed`, `closed_at` | `LinkCheckTests.test_missing_card_closes_the_lead_and_archives_it`, `test_explicit_marker_on_the_page_closes_the_lead` | 404 и явный текст площадки → `closed`, `closed_at` заполнен, причина `closed` |
| 4 | 403/429/timeout/DNS → **не** закрытие | `test_temporary_refusal_is_never_a_closure`, `test_unavailable_lead_is_archived_only_by_age_and_never_as_closed`, `test_network_error_object_is_unavailable` | пять видов отказа → `unavailable`, `closed_at` пуст, лид в ленте; по возрасту — причина `stale`, не `closed` |
| 5 | лид в работе не архивируется | `ProtectionTests.test_work_in_progress_is_never_archived`, `test_closed_but_in_work_stays_in_feed`, `test_keep_active_protects_but_gate_override_does_not` | 5 статусов + избранное + `keep_active` = 7 защищённых; закрытие у лида в работе только помечается |
| 6 | отклик отправлен → история сохраняется | `HistoryTests.test_outreach_history_survives_archiving` | после архивации на месте `interactions`, `interaction_added`, `outreach_marked`, `status_changed`; такой лид не удаляется |
| 7 | восстановление из архива → снова в ленте | `HistoryTests.test_restore_brings_the_lead_back`, `test_restore_of_closed_lead_returns_unknown_state` | лид в ленте, `archived=False`, событие `restored`, повторный возврат ничего не меняет |
| 8 | повторный сбор не создаёт дубль архивного заказа | `DedupTests.test_repeat_collection_does_not_duplicate_an_archived_lead`, `test_same_publication_does_not_bounce_back_into_the_feed` | тот же `id`, `count=1`, лид остаётся в архиве |
| 9 | повторно опубликованный заказ распознаётся | `test_republished_order_is_recognised_and_returns_to_the_feed`, `test_canonical_link_still_groups_a_republication`, `PurgeTests.test_purged_publication_is_recognised_on_the_next_collection` | изменённая публикация → тот же `id`, возврат в ленту (`trigger=republication`); каноническая ссылка по-прежнему склеивает площадки; после удаления — `fingerprint_matched` |
| 10 | очистка не повреждает CRM, историю, статистику, дедупликацию | `PurgeTests.test_purge_keeps_fingerprint_and_restores_from_backup`, `test_rows_with_history_are_never_purged` | другой лид и его `interactions` целы, `stats.total` уменьшился ровно на 1, отпечаток записан; 4 вида истории блокируют удаление |
| 11 | бэкап и восстановление после очистки | `test_purge_needs_a_backup`, `test_purge_keeps_fingerprint_and_restores_from_backup` | без бэкапа — `ValueError` и запись на месте; с бэкапом файл создан, из него читается удалённая строка |
| 12 | лид аудита не архивируется и не чистится | `PurgeTests.test_audit_lead_is_never_archived_nor_purged` | `archive_stale` его не видит, ручная архивация — `ValueError`, очистка отвечает «лид из аудита отбора» |
| У3 | справедливая очередь | `QueueTests.test_batch_takes_starving_and_never_checked_first`, `test_overdue_goes_before_fresh_and_order_is_reproducible`, `test_archived_gated_and_demoless_rows_are_out_of_the_queue`, `test_queue_statistics_are_reported`, `LinkCheckTests.test_batch_stops_at_the_time_budget` | 100 лидов с разным `last_checked_at`: 5 «голодающих» → 10 ни разу не проверенных → самые просроченные, свежие не попадают, порядок воспроизводим, батч и потолок времени соблюдаются |
| API | ручное управление | `ApiTests` (4 теста) | `200/400/404/409`, `reason` только с `route=archive`, `DELETE` без истории, `/api/v1/lifecycle` |

## 10. Числа на копии прод-БД

| Показатель | До | После политики |
|---|---|---|
| лидов в базе | 337 | 337 |
| в ленте | 144 | **48** |
| в архиве | 0 | **96** (все `stale`) |
| в аудите отбора | 193 | 193 (не тронут) |
| событий в истории | 697 | 793 (+96 `archived`) |
| очередь проверки ссылок | 144 ждут, медиана 314 ч, максимум 4860 ч | 48 ждут, медиана 80 ч, максимум 160 ч |

Архив по источникам: infostart 75, openradar 13, telegram 4, fl 3, weblancer 1.
Лента после политики: telegram 19, openradar 10, fl 8, infostart 8, 1clancer 2, kwork 1.
Защищённых и архивных среди них нет: `PROTECTED ARCHIVED = 0`, `AUDIT ARCHIVED = 0`.

Прод-БД не изменялась: 337 лидов, лента 144, аудит 193, 697 событий, колонок жизненного
цикла в ней пока нет — миграция применится при следующем обычном запуске приложения.

## 11. Тесты и метрики

```
python -m unittest discover -s tests
Ran 550 tests — OK        (было 507; +43 в tests/test_lifecycle.py)
```

Метрики качества не изменились (`--quality-report`):
`precision 0.944`, `recall 1.0`, `false_gate_rate 0.0`, `false_positive 0.0`,
`мусор в ленте openradar 0.069 / fl 0.077`, `ranking/2+r5:2100e0c4ce · итог: OK`.

## 12. Что осталось и ограничения

1. **Порог 7 дней на этих данных убирает две трети ленты** (144 → 48): 75 архивных записей —
   infostart с датой публикации мая–октября. Это следствие политики «возраст от
   `published_at`», а не ошибка; если для infostart дата публикации не отражает актуальность,
   владельцу стоит либо поднять `RADAR_ARCHIVE_AFTER_DAYS`, либо считать возраст от
   `first_seen` для этого источника (решение владельца, в коде не менял).
2. **Проверка ссылок в этом окружении не проходит**: fl.ru отвечает таймаутом (как и 4
   источника в `t_3ac3df25`). Механизм проверен на фикстурах и на живом отказе; успешное
   «активно/закрыто» с реальных площадок подтвердится на машине с доступом.
3. **`unavailable` не перепроверяется чаще 24 часов** — этого достаточно, но при длительной
   блокировке площадки лид живёт в ленте до 7 дней и уходит по возрасту.
4. **Очистка консервативна**: из 96 архивных записей удаляемыми были бы 19. Всё, где есть
   задача обработки или вторая версия публикации, остаётся. Если владелец хочет агрессивнее —
   это отдельное решение (сейчас «при сомнении — не удалять»).
5. **UI-автотеста нет** (как и в `t_218c0371`): интерфейс проверен вручную в браузере,
   скриншоты приложены.
6. **Версия и релизный архив не пересобирались** (`VERSION.txt` остаётся 0.5.2, revision
   прежний): сборку архива делает отдельная задача, иначе `VERSION.txt` врал бы о ревизии.

## 13. Откат

Миграция аддитивна: достаточно вернуть прежний код. Архивные записи при этом снова попадут
в ленту (старый код не знает `archived_at`), данные не потеряются. Если нужно вернуть все
записи в ленту на новом коде:

```sql
UPDATE leads SET archived_at='', archive_reason='', keep_active=0 WHERE archived_at<>'';
```

Перед этим — `python main.py --backup data/backups/before-rollback.sqlite3`.
