"""Жизненный цикл лида: проверка ссылок, устаревание, архив и безопасная очистка.

Тесты идут без сети: проверка ссылок принимает поддельную ``fetch``, поэтому ни одна
площадка не опрашивается. Каждый сценарий из задания закреплён отдельным тестом, плюс
справедливость очереди, идемпотентность прогона и аддитивная миграция старой базы.
"""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from radar import lifecycle
from radar.core import normalize_vacancy
from radar.storage import Store


def days_ago(days, hours=0):
    return (datetime.now(timezone.utc) - timedelta(days=days, hours=hours)).isoformat(timespec='seconds')


def make_lead(ext, title='Доработка 1С: отчёт', published=None, source='fl', url=None):
    return normalize_vacancy({
        'id': str(ext), 'name': title,
        'description': 'Нужен специалист 1С: доработка отчётов, интеграция с банком.',
        'alternate_url': url or f'https://fl.ru/projects/{ext}',
        'published_at': published or datetime.now(timezone.utc).isoformat(timespec='seconds'),
    }, source=source)


def answer(status=200, body=''):
    return {'status': status, 'body': body, 'error': ''}


def fetch_ok(url, timeout=None):
    return answer(200, '<html><title>Заказ 1С</title><body>Нужен специалист 1С</body></html>')


def fetch_not_found(url, timeout=None):
    return answer(404, '<html><title>Страница не найдена</title></html>')


def fetch_closed_marker(url, timeout=None):
    return answer(200, '<html><title>Заказ закрыт</title><body>Заказчик снял заказ</body></html>')


def fetch_forbidden(url, timeout=None):
    return answer(403, '<html><body>Доступ ограничен</body></html>')


def fetch_rate_limited(url, timeout=None):
    return answer(429, '')


def fetch_captcha(url, timeout=None):
    return answer(200, '<html><title>Проверка</title><body>Подтвердите, что вы не робот</body></html>')


def fetch_timeout(url, timeout=None):
    raise TimeoutError('timed out')


def fetch_server_error(url, timeout=None):
    return answer(503, '')


class LifecycleBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'leads.sqlite3')

    def feed(self):
        return self.store.list(route='feed', limit=None)

    def archive(self):
        return self.store.list(route='archive', limit=None)

    def events(self, lead_id, kind=None):
        rows = self.store.history(lead_id)
        return [row for row in rows if kind is None or row['type'] == kind]

    def age_archived(self, lead_id, days):
        with self.store.connect() as con:
            con.execute("UPDATE leads SET archived_at=datetime('now', ?) WHERE id=?",
                        (f'-{days} days', lead_id))

    def gate(self, lead_id, code='not_1c'):
        with self.store.connect() as con:
            con.execute('UPDATE leads SET rank_gate=? WHERE id=?', (code, lead_id))


class FeedMembershipTests(LifecycleBase):
    """Сценарий 1: новый заказ остаётся в ленте."""

    def test_new_lead_stays_in_feed(self):
        lead_id = self.store.save(make_lead('new-1'))
        result = lifecycle.archive_stale(self.store)
        self.assertEqual(result['archived'], 0)
        self.assertIn(lead_id, [row['id'] for row in self.feed()])
        self.assertEqual(self.store.get(lead_id)['archive']['archived'], False)

    def test_archive_is_a_separate_list(self):
        lead_id = self.store.save(make_lead('new-2'))
        self.store.archive_lead(lead_id, 'manual')
        self.assertNotIn(lead_id, [row['id'] for row in self.feed()])
        self.assertIn(lead_id, [row['id'] for row in self.archive()])
        self.assertEqual(self.store.stats()['archived'], 1)
        self.assertEqual(self.store.stats()['feed'], 0)


class AgeingTests(LifecycleBase):
    """Сценарий 2: заказ старше 7 дней без обработки уходит в архив с причиной stale."""

    def test_old_lead_is_archived_as_stale(self):
        fresh = self.store.save(make_lead('fresh'))
        old = self.store.save(make_lead('old', published=days_ago(10)))
        result = lifecycle.archive_stale(self.store)
        self.assertEqual((result['archived'], result['skipped_protected']), (1, 0))
        saved = self.store.get(old)
        self.assertTrue(saved['archive']['archived'])
        self.assertEqual(saved['archive']['reason'], 'stale')
        self.assertTrue(saved['archived_at'])
        self.assertIn(fresh, [row['id'] for row in self.feed()])
        self.assertEqual([row['type'] for row in self.events(old)][:1], ['archived'])

    def test_age_falls_back_to_first_seen_when_no_published_date(self):
        lead = make_lead('undated')
        lead['published_at'] = ''
        lead_id = self.store.save(lead)
        with self.store.connect() as con:
            con.execute("UPDATE leads SET first_seen=datetime('now','-9 days') WHERE id=?", (lead_id,))
        self.assertEqual(lifecycle.archive_stale(self.store)['archived'], 1)
        self.assertEqual(self.store.get(lead_id)['archive']['reason'], 'stale')

    def test_threshold_is_configurable(self):
        lead_id = self.store.save(make_lead('three-days', published=days_ago(3)))
        with patch.dict(os.environ, {'RADAR_ARCHIVE_AFTER_DAYS': '30'}):
            self.assertEqual(lifecycle.archive_stale(self.store)['archived'], 0)
        with patch.dict(os.environ, {'RADAR_ARCHIVE_AFTER_DAYS': '2'}):
            self.assertEqual(lifecycle.archive_stale(self.store)['archived'], 1)
        self.assertEqual(self.store.get(lead_id)['archive']['reason'], 'stale')

    def test_negative_crm_outcome_is_archived_as_finished_history(self):
        for status in ('rejected', 'no_response', 'failed_interview'):
            lead_id = self.store.save(make_lead(f'neg-{status}', published=days_ago(9)))
            self.store.modify(lead_id, 'status', status)
        result = lifecycle.archive_stale(self.store)
        self.assertEqual(result['archived'], 3)
        self.assertEqual(result['reasons'], {'rejected': 3})
        for row in self.archive():
            self.assertEqual(row['archive']['reason'], 'rejected')
            self.assertIn(row['status'], ('rejected', 'no_response', 'failed_interview'))


class LinkCheckTests(LifecycleBase):
    """Сценарии 3 и 4: закрытие подтверждается, недоступность — нет."""

    def test_missing_card_closes_the_lead_and_archives_it(self):
        lead_id = self.store.save(make_lead('closed-404'))
        report = lifecycle.check_links(self.store, fetch=fetch_not_found, pause=0)
        self.assertEqual((report['checked'], report['closed']), (1, 1))
        saved = self.store.get(lead_id)
        self.assertEqual(saved['archive']['source_status'], 'closed')
        self.assertTrue(saved['archive']['closed_at'])
        self.assertFalse(saved['archive']['archived'])
        self.assertEqual(lifecycle.archive_closed(self.store)['archived'], 1)
        saved = self.store.get(lead_id)
        self.assertEqual(saved['archive']['reason'], 'closed')
        self.assertTrue(saved['closed_at'])
        # История: событие закрытия и сама проверка, затем архивация.
        kinds = [row['type'] for row in self.events(lead_id)]
        self.assertEqual(kinds[0], 'archived')
        self.assertEqual(kinds[1:3], ['closed', 'link_checked'])

    def test_explicit_marker_on_the_page_closes_the_lead(self):
        lead_id = self.store.save(make_lead('closed-marker'))
        lifecycle.check_links(self.store, fetch=fetch_closed_marker, pause=0)
        saved = self.store.get(lead_id)
        self.assertEqual(saved['archive']['source_status'], 'closed')
        detail = self.events(lead_id, 'closed')[0]['details']
        self.assertIn('площадка сообщает', detail['reason'])
        self.assertIn('закрыт', detail['reason'])

    def test_temporary_refusal_is_never_a_closure(self):
        for name, fake in (('403', fetch_forbidden), ('429', fetch_rate_limited),
                           ('timeout', fetch_timeout), ('503', fetch_server_error),
                           ('captcha', fetch_captcha)):
            lead_id = self.store.save(make_lead(f'unavailable-{name}'))
            report = lifecycle.check_links(self.store, fetch=fake, pause=0)
            self.assertEqual(report['closed'], 0, name)
            saved = self.store.get(lead_id)
            self.assertEqual(saved['archive']['source_status'], 'unavailable', name)
            self.assertFalse(saved['archive']['closed_at'], name)
            self.assertFalse(saved['archive']['archived'], name)
            self.assertIn(lead_id, [row['id'] for row in self.feed()], name)
            self.assertTrue(self.events(lead_id, 'unavailable'), name)

    def test_unavailable_lead_is_archived_only_by_age_and_never_as_closed(self):
        lead_id = self.store.save(make_lead('unavailable-old', published=days_ago(9)))
        lifecycle.check_links(self.store, fetch=fetch_forbidden, pause=0)
        lifecycle.archive_closed(self.store)
        saved = self.store.get(lead_id)
        self.assertFalse(saved['archive']['archived'])
        lifecycle.archive_stale(self.store)
        saved = self.store.get(lead_id)
        self.assertEqual(saved['archive']['reason'], 'stale')
        self.assertNotEqual(saved['archive']['reason'], 'closed')
        self.assertFalse(saved['archive']['closed_at'])

    def test_active_page_keeps_the_lead_and_records_the_check(self):
        lead_id = self.store.save(make_lead('alive'))
        lifecycle.check_links(self.store, fetch=fetch_ok, pause=0)
        saved = self.store.get(lead_id)
        self.assertEqual(saved['archive']['source_status'], 'active')
        self.assertTrue(saved['archive']['last_checked_at'])
        self.assertIn(lead_id, [row['id'] for row in self.feed()])

    def test_check_respects_the_interval_and_the_batch_limit(self):
        for index in range(3):
            self.store.save(make_lead(f'interval-{index}'))
        with patch.dict(os.environ, {'RADAR_LINK_CHECK_HOURS': '24', 'RADAR_LINK_CHECK_BATCH': '2'}):
            first = lifecycle.check_links(self.store, fetch=fetch_ok, pause=0)
            second = lifecycle.check_links(self.store, fetch=fetch_ok, pause=0)
        self.assertEqual(first['checked'], 2)
        self.assertEqual(second['checked'], 1)
        third = lifecycle.check_links(self.store, fetch=fetch_ok, pause=0)
        self.assertEqual(third['checked'], 0)

    def test_classify_reads_only_the_head_of_the_page(self):
        # «другие закрытые заказы» в подвале не должны закрывать живой заказ.
        body = '<html><title>Заказ</title><body>' + ('Нужен 1С. ' * 300) + \
               '<a>другие закрытые заказы</a></body></html>'
        outcome = lifecycle.check_url('https://fl.ru/x', fetch=lambda url: answer(200, body))
        self.assertEqual(outcome['result'], 'active')

    def test_network_error_object_is_unavailable(self):
        outcome = lifecycle.check_url('https://fl.ru/x', fetch=lambda url: {'status': 0, 'body': '',
                                                                            'error': 'не удалось найти сетевой адрес'})
        self.assertEqual(outcome['result'], 'unavailable')

    def test_batch_stops_at_the_time_budget(self):
        for index in range(5):
            self.store.save(make_lead(f'budget-{index}'))
        ticks = iter([0, 0, 1000, 1000, 1000, 1000, 1000, 1000])
        with patch.dict(os.environ, {'RADAR_LINK_CHECK_MAX_SECONDS': '10'}), \
                patch('radar.lifecycle.time.monotonic', side_effect=lambda: next(ticks)):
            report = lifecycle.check_links(self.store, fetch=fetch_ok, pause=0)
        self.assertEqual(report['stopped'], 'time_budget')
        self.assertLess(report['checked'], 5)
        # Непроверенные остаются в очереди, а не теряются.
        self.assertGreater(len(lifecycle.check_queue(self.store, limit=10)), 0)


class ProtectionTests(LifecycleBase):
    """Сценарий 5: лид в работе автоматически не архивируется."""

    def test_work_in_progress_is_never_archived(self):
        statuses = ('contacted', 'client', 'considering', 'applied', 'ready')
        for status in statuses:
            lead_id = self.store.save(make_lead(f'work-{status}', published=days_ago(30)))
            self.store.modify(lead_id, 'status', status)
        favorite = self.store.save(make_lead('favorite', published=days_ago(30)))
        self.store.modify(favorite, 'favorite', 1)
        pinned = self.store.save(make_lead('pinned', published=days_ago(30)))
        self.store.set_keep_active(pinned, True)
        result = lifecycle.archive_stale(self.store)
        self.assertEqual(result['archived'], 0)
        self.assertEqual(result['skipped_protected'], 7)
        self.assertEqual(len(self.feed()), 7)

    def test_keep_active_protects_but_gate_override_does_not(self):
        overridden = self.store.save(make_lead('override', published=days_ago(30)))
        self.gate(overridden)
        self.store.set_gate_override(overridden, True)
        self.assertIn(overridden, [row['id'] for row in self.feed()])
        # У1: возврат из аудита не закрепляет лид — политика 7 дней продолжает действовать.
        lifecycle.archive_stale(self.store)
        self.assertTrue(self.store.get(overridden)['archive']['archived'])

    def test_closed_but_in_work_stays_in_feed(self):
        lead_id = self.store.save(make_lead('closed-work'))
        self.store.modify(lead_id, 'status', 'client')
        lifecycle.check_links(self.store, fetch=fetch_not_found, pause=0)
        result = lifecycle.archive_closed(self.store)
        self.assertEqual((result['archived'], result['skipped_protected']), (0, 1))
        saved = self.store.get(lead_id)
        self.assertEqual(saved['archive']['source_status'], 'closed')
        self.assertIn(lead_id, [row['id'] for row in self.feed()])


class HistoryTests(LifecycleBase):
    """Сценарий 6: история сохраняется при архивации."""

    def test_outreach_history_survives_archiving(self):
        lead_id = self.store.save(make_lead('with-history'))
        self.store.add_interaction(lead_id, 'proposal', 'Отправил отклик с расчётом')
        self.store.mark_outreach(lead_id, 'manual')
        self.store.modify(lead_id, 'status', 'contacted')
        self.store.archive_lead(lead_id, 'closed')
        with self.store.connect() as con:
            interactions = con.execute('SELECT COUNT(*) FROM interactions WHERE lead_id=?',
                                       (lead_id,)).fetchone()[0]
        self.assertEqual(interactions, 1)
        kinds = {row['type'] for row in self.events(lead_id)}
        self.assertTrue({'created', 'interaction_added', 'outreach_marked', 'status_changed',
                         'archived'} <= kinds)
        self.assertEqual(self.store.get(lead_id)['status'], 'contacted')
        # Такая запись никогда не удаляется автоматически.
        self.age_archived(lead_id, 200)
        preview = lifecycle.purge(self.store, apply=False)
        self.assertEqual(preview['eligible'], 0)
        self.assertTrue(preview['blocked'])

    def test_restore_brings_the_lead_back(self):
        lead_id = self.store.save(make_lead('restore-me', published=days_ago(20)))
        lifecycle.archive_stale(self.store)
        self.assertNotIn(lead_id, [row['id'] for row in self.feed()])
        result = self.store.restore_lead(lead_id)
        self.assertTrue(result['changed'])
        self.assertIn(lead_id, [row['id'] for row in self.feed()])
        saved = self.store.get(lead_id)
        self.assertFalse(saved['archive']['archived'])
        self.assertEqual(saved['archive']['reason'], '')
        self.assertIn('restored', {row['type'] for row in self.events(lead_id)})
        # Повторное восстановление ничего не меняет и не пишет лишних событий.
        before = len(self.events(lead_id))
        self.assertFalse(self.store.restore_lead(lead_id)['changed'])
        self.assertEqual(len(self.events(lead_id)), before)

    def test_restore_of_closed_lead_returns_unknown_state(self):
        lead_id = self.store.save(make_lead('restore-closed'))
        lifecycle.check_links(self.store, fetch=fetch_not_found, pause=0)
        lifecycle.archive_closed(self.store)
        self.assertEqual(self.store.get(lead_id)['archive']['source_status'], 'closed')
        self.store.restore_lead(lead_id)
        saved = self.store.get(lead_id)
        self.assertEqual(saved['archive']['source_status'], 'unknown')
        self.assertFalse(saved['archive']['closed_at'])


class DedupTests(LifecycleBase):
    """Сценарии 8 и 9: повторный сбор и повторная публикация."""

    def test_repeat_collection_does_not_duplicate_an_archived_lead(self):
        lead = make_lead('archived-1')
        lead_id = self.store.save(lead)
        lifecycle.archive_stale(self.store, days=0)
        again_id, outcome = self.store.upsert(lead)
        self.assertEqual(again_id, lead_id)
        self.assertEqual(outcome, 'existing')
        self.assertEqual(self.store.count(), 1)
        self.assertTrue(self.store.get(lead_id)['archive']['archived'])

    def test_same_publication_does_not_bounce_back_into_the_feed(self):
        lead = make_lead('bounce')
        lead_id = self.store.save(lead)
        lifecycle.archive_stale(self.store, days=0)
        for _ in range(3):
            self.store.upsert(lead)
        saved = self.store.get(lead_id)
        self.assertTrue(saved['archive']['archived'])
        self.assertNotIn(lead_id, [row['id'] for row in self.feed()])

    def test_republished_order_is_recognised_and_returns_to_the_feed(self):
        lead = make_lead('repost')
        lead_id = self.store.save(lead)
        lifecycle.archive_stale(self.store, days=0)
        republished = {**lead, 'description': lead['description'] + ' Бюджет увеличен, срок сдвинут.',
                       'published_at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
        again_id, outcome = self.store.upsert(republished)
        self.assertEqual((again_id, outcome), (lead_id, 'updated'))
        self.assertEqual(self.store.count(), 1)
        saved = self.store.get(lead_id)
        self.assertFalse(saved['archive']['archived'])
        self.assertIn(lead_id, [row['id'] for row in self.feed()])
        restored = [row for row in self.events(lead_id, 'restored')]
        self.assertEqual(restored[0]['details']['trigger'], 'republication')

    def test_canonical_link_still_groups_a_republication(self):
        original = make_lead('canon', source='fl', url='https://fl.ru/projects/900/?utm_source=x')
        self.store.save(original)
        mirror = make_lead('canon-mirror', source='openradar', url='https://fl.ru/projects/900/')
        mirror_id, _ = self.store.upsert(mirror)
        self.assertEqual(self.store.count(), 1)
        self.assertEqual(self.store.get(mirror_id)['source'], 'fl')


class PurgeTests(LifecycleBase):
    """Сценарии 10, 11 и 12: очистка не ломает данные, требует бэкап, аудит не трогает."""

    def prepare(self, ext='purge-me', days=120):
        lead_id = self.store.save(make_lead(ext, published=days_ago(200)))
        self.store.archive_lead(lead_id, 'stale')
        self.age_archived(lead_id, days)
        return lead_id

    def test_purge_needs_a_backup(self):
        lead_id = self.prepare()
        with self.assertRaises(ValueError):
            lifecycle.purge(self.store, backup=None)
        self.assertEqual(self.store.count(), 1, 'без бэкапа ничего не удаляется')
        self.assertTrue(self.store.get(lead_id))

    def test_purge_keeps_fingerprint_and_restores_from_backup(self):
        keep = self.store.save(make_lead('keep-history'))
        self.store.add_interaction(keep, 'note', 'Позвонил заказчику')
        lead_id = self.prepare()
        backup = Path(self.tmp.name) / 'before-purge.sqlite3'
        report = lifecycle.purge(self.store, backup=backup)
        self.assertEqual(report['purged'], 1)
        self.assertTrue(backup.exists())
        self.assertIsNone(self.store.get(lead_id))
        # CRM, история и статистика другого лида не тронуты.
        self.assertTrue(self.store.get(keep))
        with self.store.connect() as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM interactions WHERE lead_id=?',
                                         (keep,)).fetchone()[0], 1)
        self.assertEqual(self.store.stats()['total'], 1)
        record = lifecycle.fingerprint(self.store, source='fl', external_id='purge-me')
        self.assertIsNotNone(record)
        self.assertEqual(record['archive_reason'], 'stale')
        # Из бэкапа лид восстанавливается полностью.
        restored = sqlite3.connect(str(backup))
        try:
            row = restored.execute('SELECT source,external_id,title,archived_at FROM leads WHERE id=?',
                                   (lead_id,)).fetchone()
        finally:
            restored.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[1], 'purge-me')

    def test_purged_publication_is_recognised_on_the_next_collection(self):
        lead_id = self.prepare('reappear', days=120)
        lifecycle.purge(self.store, backup=Path(self.tmp.name) / 'b1.sqlite3')
        again_id, outcome = self.store.upsert(make_lead('reappear'))
        self.assertEqual(outcome, 'added')
        self.assertNotEqual(again_id, lead_id)
        self.assertEqual(self.store.count(), 1)
        self.assertIn('fingerprint_matched', {row['type'] for row in self.events(again_id)})

    def test_rows_with_history_are_never_purged(self):
        blocked = []
        # 1. отклик и взаимодействие
        with_history = self.store.save(make_lead('h1', published=days_ago(200)))
        self.store.add_interaction(with_history, 'call', 'Созвонились')
        self.store.archive_lead(with_history, 'manual')
        blocked.append(with_history)
        # 2. задача обработки (модель уже работала)
        queued = self.store.save(make_lead('h2', published=days_ago(200)))
        self.store.queue_pipeline(queued)
        self.store.archive_lead(queued, 'manual')
        blocked.append(queued)
        # 3. отрицательный CRM-исход
        rejected = self.store.save(make_lead('h3', published=days_ago(200)))
        self.store.modify(rejected, 'status', 'rejected')
        self.store.archive_lead(rejected, 'rejected')
        blocked.append(rejected)
        # 4. закреплён в ленте
        pinned = self.store.save(make_lead('h4', published=days_ago(200)))
        self.store.set_keep_active(pinned, True)
        self.store.archive_lead(pinned, 'manual')
        blocked.append(pinned)
        for lead_id in blocked:
            self.age_archived(lead_id, 200)
        preview = lifecycle.purge(self.store, apply=False)
        self.assertEqual(preview['eligible'], 0)
        self.assertEqual(len(preview['blocked']), len(blocked))
        self.assertEqual(self.store.count(), len(blocked))

    def test_audit_lead_is_never_archived_nor_purged(self):
        lead_id = self.store.save(make_lead('audit-1', published=days_ago(400)))
        self.gate(lead_id)
        self.assertEqual(lifecycle.archive_stale(self.store)['candidates'], 0)
        with self.assertRaises(ValueError):
            self.store.archive_lead(lead_id, 'manual')
        with self.store.connect() as con:
            con.execute("UPDATE leads SET archived_at=datetime('now','-400 days'), archive_reason='stale' WHERE id=?",
                        (lead_id,))
        preview = lifecycle.purge(self.store, apply=False)
        self.assertEqual(preview['eligible'], 0)
        self.assertIn('лид из аудита отбора', preview['blocked'][0]['blockers'])
        self.assertTrue(self.store.get(lead_id))

    def test_demo_lead_is_not_purged(self):
        lead = make_lead('demo-1', published=days_ago(200))
        lead['demo'] = 1
        lead_id = self.store.save(lead)
        with self.store.connect() as con:
            con.execute("UPDATE leads SET archived_at=datetime('now','-200 days'), archive_reason='stale' WHERE id=?",
                        (lead_id,))
        preview = lifecycle.purge(self.store, apply=False)
        self.assertEqual(preview['candidates'], 0)


class QueueTests(LifecycleBase):
    """У3: справедливая очередь проверки ссылок."""

    def prepare_queue(self):
        ids = {}
        for index in range(10):
            ids[('never', index)] = self.store.save(make_lead(f'never-{index}'))
        for index in range(20):
            lead_id = self.store.save(make_lead(f'overdue-{index}'))
            ids[('overdue', index)] = lead_id
        for index in range(5):
            ids[('starved', index)] = self.store.save(make_lead(f'starved-{index}'))
        for index in range(65):
            ids[('fresh', index)] = self.store.save(make_lead(f'fresh-{index}'))
        with self.store.connect() as con:
            for index in range(20):
                con.execute("UPDATE leads SET last_checked_at=datetime('now', ?) WHERE id=?",
                            (f'-{30 + index} hours', ids[('overdue', index)]))
            for index in range(5):
                con.execute("UPDATE leads SET last_checked_at=datetime('now', ?) WHERE id=?",
                            (f'-{20 + index} days', ids[('starved', index)]))
            for index in range(65):
                con.execute("UPDATE leads SET last_checked_at=datetime('now','-1 hour') WHERE id=?",
                            (ids[('fresh', index)],))
        return ids

    def test_batch_takes_starving_and_never_checked_first(self):
        ids = self.prepare_queue()
        batch = lifecycle.check_queue(self.store, limit=10)
        self.assertEqual(len(batch), 10)
        starved = {ids[('starved', index)] for index in range(5)}
        self.assertEqual({row['id'] for row in batch[:5]}, starved)
        self.assertTrue(all(row['last_checked_at'] == '' for row in batch[5:]))

    def test_overdue_goes_before_fresh_and_order_is_reproducible(self):
        ids = self.prepare_queue()
        first = [row['id'] for row in lifecycle.check_queue(self.store, limit=30)]
        second = [row['id'] for row in lifecycle.check_queue(self.store, limit=30)]
        self.assertEqual(first, second)
        overdue = {ids[('overdue', index)] for index in range(20)}
        fresh = {ids[('fresh', index)] for index in range(65)}
        self.assertEqual(len(overdue & set(first)), 15)
        self.assertFalse(fresh & set(first))
        # Внутри группы — сначала самые просроченные: 49 часов назад раньше 30.
        self.assertEqual(first[15:], [ids[('overdue', index)] for index in range(19, 4, -1)])
        # Пять «голодающих» — в самом начале, самый старый первым.
        self.assertEqual(first[:5], [ids[('starved', index)] for index in range(4, -1, -1)])

    def test_archived_gated_and_demoless_rows_are_out_of_the_queue(self):
        archived = self.store.save(make_lead('q-archived'))
        self.store.archive_lead(archived, 'manual')
        gated = self.store.save(make_lead('q-gated'))
        self.gate(gated)
        without_url = make_lead('q-nourl')
        without_url['url'] = ''
        no_url = self.store.save(without_url)
        queued = {row['id'] for row in lifecycle.check_queue(self.store, limit=50)}
        self.assertFalse({archived, gated, no_url} & queued)

    def test_queue_statistics_are_reported(self):
        self.prepare_queue()
        stats = lifecycle.queue_stats(self.store)
        self.assertEqual(stats['waiting'], 100)
        self.assertEqual(stats['never_checked'], 10)
        self.assertEqual(stats['starved'], 5)
        self.assertGreaterEqual(stats['overdue'], 30)
        self.assertTrue(stats['sources'])
        self.assertEqual(stats['sources'][0]['source'], 'fl')


class RunTests(LifecycleBase):
    """Сценарий 6 задания: идемпотентность повторного прогона и отчёт."""

    def test_second_run_of_the_day_changes_nothing(self):
        self.store.save(make_lead('run-fresh'))
        self.store.save(make_lead('run-old', published=days_ago(30)))
        self.store.save(make_lead('run-closed'))
        fetcher = lambda url: fetch_not_found(url) if url.endswith('run-closed') else fetch_ok(url)
        first = lifecycle.run(self.store, fetch=fetcher)
        self.assertEqual((first['checked'], first['closed'], first['archived']), (3, 1, 2))
        before = self.store.stats()['revision']
        second = lifecycle.run(self.store, fetch=fetcher)
        self.assertEqual((second['checked'], second['archived'], second['purged']), (0, 0, 0))
        self.assertEqual(self.store.stats()['revision'], before)
        self.assertEqual(self.store.count(), 3)

    def test_dry_run_changes_nothing(self):
        self.store.save(make_lead('dry-old', published=days_ago(30)))
        report = lifecycle.run(self.store, dry_run=True)
        self.assertTrue(report['dry_run'])
        self.assertEqual(report['would_archive_stale'], 1)
        self.assertEqual(self.store.stats()['archived'], 0)
        self.assertEqual(report['queue']['waiting'], 1)

    def test_report_counts_checked_archived_skipped_and_errors(self):
        self.store.save(make_lead('rep-ok'))
        self.store.save(make_lead('rep-old', published=days_ago(30)))
        protected = self.store.save(make_lead('rep-protected', published=days_ago(30)))
        self.store.modify(protected, 'status', 'contacted')

        def flaky(url):
            if url.endswith('rep-ok'):
                raise RuntimeError('boom')
            return fetch_ok(url)

        report = lifecycle.run(self.store, fetch=flaky)
        # Сетевой сбой — это `unavailable` (не закрытие и не внутренняя ошибка прогона).
        self.assertEqual(report['checked'], 3)
        self.assertEqual(report['unavailable'], 1)
        self.assertEqual(report['errors'], 0)
        self.assertEqual(report['archived'], 1)
        self.assertEqual(report['skipped_protected'], 1)
        self.assertEqual(report['stop'], 'ok')


class MigrationTests(unittest.TestCase):
    """Сценарий 7 задания: аддитивная миграция без потери строк."""

    LEGACY = '''CREATE TABLE leads (
        id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL,
        external_id TEXT NOT NULL, title TEXT NOT NULL, employer TEXT NOT NULL DEFAULT '',
        description TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '',
        published_at TEXT NOT NULL DEFAULT '', salary_from INTEGER, salary_to INTEGER,
        currency TEXT NOT NULL DEFAULT '', employment TEXT NOT NULL DEFAULT '',
        schedule TEXT NOT NULL DEFAULT '', config_names TEXT NOT NULL DEFAULT '[]',
        config_kind TEXT NOT NULL DEFAULT '', project_type TEXT NOT NULL DEFAULT '',
        complexity TEXT NOT NULL DEFAULT '', score INTEGER NOT NULL DEFAULT 0,
        reasons TEXT NOT NULL DEFAULT '[]', risks TEXT NOT NULL DEFAULT '[]',
        questions TEXT NOT NULL DEFAULT '[]', reply TEXT NOT NULL DEFAULT '',
        demo INTEGER NOT NULL DEFAULT 0, favorite INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'new',
        first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(source,external_id))'''

    def test_old_database_gains_the_columns_and_keeps_every_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'legacy.sqlite3'
            con = sqlite3.connect(str(path))
            con.execute(self.LEGACY)
            con.execute("INSERT INTO leads(source,external_id,title,description,status) "
                        "VALUES('fl','legacy-1','Старый заказ','Текст','new')")
            con.commit()
            con.close()
            store = Store(path)
            self.assertEqual(store.count(), 1)
            with store.connect() as con:
                columns = {row[1] for row in con.execute('PRAGMA table_info(leads)')}
                row = con.execute('SELECT source_status,last_checked_at,closed_at,archived_at,'
                                  'archive_reason,keep_active FROM leads').fetchone()
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue(set(lifecycle.LIFECYCLE_COLUMNS) <= columns)
            self.assertEqual(tuple(row), ('unknown', '', '', '', '', 0))
            self.assertTrue({'lead_fingerprints', 'lifecycle_runs'} <= tables)
            # Повторное открытие не меняет ни строк, ни значений.
            Store(path)
            with store.connect() as con:
                self.assertEqual(con.execute('SELECT COUNT(*) FROM leads').fetchone()[0], 1)
                self.assertEqual(con.execute('SELECT source_status FROM leads').fetchone()[0], 'unknown')


class ApiTests(unittest.TestCase):
    """Сценарий 5 задания: ручное управление через API."""

    @classmethod
    def setUpClass(cls):
        from main import build_handler
        cls.temp = tempfile.TemporaryDirectory()
        cls.store = Store(Path(cls.temp.name) / 'api.sqlite3')
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), build_handler(cls.store))
        cls.url = 'http://127.0.0.1:' + str(cls.server.server_port)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown(); cls.server.server_close(); cls.thread.join(3)
        cls.temp.cleanup()

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        request = Request(self.url + path, data=data, method=method,
                          headers={'Content-Type': 'application/json'} if data else {})
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            try:
                return error.code, json.load(error)
            finally:
                error.close()

    def new_lead(self, ext):
        lead = make_lead(ext)
        lead_id = self.store.save(lead)
        return lead_id

    def test_archive_restore_and_keep_active(self):
        lead_id = self.new_lead('api-1')
        status, data = self.call('PATCH', f'/api/v1/leads/{lead_id}/archive', {'reason': 'closed'})
        self.assertEqual(status, 200)
        self.assertEqual(data['lead']['archive']['reason'], 'closed')
        self.assertTrue(data['lead']['archive']['archived'])
        status, data = self.call('GET', f'/api/leads?route=archive&reason=closed')
        self.assertEqual(status, 200)
        self.assertEqual([row['id'] for row in data['items']], [lead_id])
        status, data = self.call('GET', '/api/leads?route=feed')
        self.assertEqual([row['id'] for row in data['items']], [])
        status, data = self.call('PATCH', f'/api/v1/leads/{lead_id}/keep-active', {'value': True})
        self.assertEqual(status, 200)
        self.assertTrue(data['lead']['archive']['keep_active'])
        status, data = self.call('PATCH', f'/api/v1/leads/{lead_id}/restore', {})
        self.assertEqual(status, 200)
        self.assertFalse(data['lead']['archive']['archived'])
        status, data = self.call('GET', '/api/leads?route=feed')
        self.assertEqual([row['id'] for row in data['items']], [lead_id])
        history = {row['type'] for row in self.store.history(lead_id)}
        self.assertTrue({'archived', 'restored', 'keep_active_set'} <= history)

    def test_validation_answers_400(self):
        lead_id = self.new_lead('api-2')
        self.assertEqual(self.call('PATCH', f'/api/v1/leads/{lead_id}/archive', {'reason': 'nonsense'})[0], 400)
        self.assertEqual(self.call('PATCH', f'/api/v1/leads/{lead_id}/keep-active', {'value': 'yes'})[0], 400)
        self.assertEqual(self.call('GET', '/api/leads?route=archive&reason=nonsense')[0], 400)
        self.assertEqual(self.call('GET', '/api/leads?route=feed&reason=stale')[0], 400)
        self.assertEqual(self.call('PATCH', '/api/v1/leads/999999/archive', {'reason': 'manual'})[0], 404)

    def test_delete_requires_an_archived_row_without_history(self):
        lead_id = self.new_lead('api-3')
        status, data = self.call('DELETE', f'/api/v1/leads/{lead_id}')
        self.assertEqual(status, 409)
        self.assertTrue(data['blockers'])
        self.store.archive_lead(lead_id, 'manual')
        status, data = self.call('DELETE', f'/api/v1/leads/{lead_id}')
        self.assertEqual(status, 200)
        self.assertTrue(data['deleted'])
        self.assertIsNone(self.store.get(lead_id))
        self.assertEqual(self.call('DELETE', f'/api/v1/leads/{lead_id}')[0], 404)

    def test_lifecycle_endpoint_reports_the_queue(self):
        status, data = self.call('GET', '/api/v1/lifecycle')
        self.assertEqual(status, 200)
        self.assertIn('waiting', data)
        self.assertIn('sources', data)
        status, docs = self.call('GET', '/api/v1/docs')
        self.assertIn('/api/v1/leads/{id}/archive', docs['routes']['PATCH'])
        self.assertIn('/api/v1/leads/{id}', docs['routes']['DELETE'])


if __name__ == '__main__':
    unittest.main()
