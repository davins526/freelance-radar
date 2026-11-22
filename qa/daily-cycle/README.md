# Проверка исправлений утреннего цикла (t_00924c7e)

Скрипты воспроизводят числа из `reports/daily-cycle-fixes-20261122.md`. Работают только с
копией базы: `verify_daily.py` сам копирует `data/radar-mvp-test.sqlite3` в `qa_tmp/` и
ничего не пишет в прод-БД.

```bash
python qa/daily-cycle/verify_daily.py   # миграция статусов, deferred, политика архива
python qa/daily-cycle/eval_fixtures.py  # precision на замороженном наборе и ложные ворота
```

`verify_daily.py` моделирует старый дефект: 112 заданий с `pipeline_state='failed'` из-за
дневного лимита. Ожидаемый вывод: 109 `deferred` + 3 настоящие ошибки, затем 109 заданий
возвращаются в очередь, 337 лидов на месте.
