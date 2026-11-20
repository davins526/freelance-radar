import tempfile
import unittest
from pathlib import Path
from radar.core import normalize_vacancy
from radar.storage import Store
from radar.demo import seed


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.store=Store(Path(self.tmp.name)/'leads.db')
        self.data=normalize_vacancy({'id':'101','name':'1С РКБ', 'description':'Проектная работа'} )
    def tearDown(self):
        self.tmp.cleanup()
    def test_save_and_get(self):
        pk=self.store.save(self.data)
        self.assertEqual(self.store.get(pk)['title'],'1С РКБ')
        self.assertIsInstance(self.store.get(pk)['config_names'],list)
    def test_dedupe(self):
        a=self.store.save(self.data)
        b=self.store.save(self.data)
        self.assertEqual(a,b)
        self.assertEqual(self.store.count(),1)
    def test_status_survives_reimport(self):
        pk=self.store.save(self.data)
        self.store.modify(pk,'status','applied')
        self.store.save(self.data)
        self.assertEqual(self.store.get(pk)['status'],'applied')
    def test_favorite_survives_reimport(self):
        pk=self.store.save(self.data)
        self.store.modify(pk,'favorite',1)
        self.store.save(self.data)
        self.assertTrue(self.store.get(pk)['favorite'])
    def test_search_and_filter(self):
        self.store.save(self.data)
        self.assertEqual(len(self.store.list(search='РКБ')),1)
        self.assertEqual(len(self.store.list(search='Несуществующее')),0)
        self.assertEqual(len(self.store.list(config='РКБ / ЖКХ')),1)
        self.assertEqual(len(self.store.list(status='applied')),0)
    def test_sql_query_injection_no_effect(self):
        self.store.save(self.data)
        self.assertEqual(len(self.store.list(search="%' OR 1=1--")),0)
        self.assertEqual(self.store.count(),1)
    def test_stats(self):
        self.store.save(self.data)
        self.assertEqual(self.store.stats()['total'],1)
    def test_demo_clear_only_demo(self):
        self.store.save(self.data)
        seed(self.store)
        self.assertEqual(self.store.count(),7)
        self.assertEqual(self.store.delete_demo(),6)
        self.assertEqual(self.store.count(),1)
    def test_duplicate_demo_seed(self):
        seed(self.store)
        seed(self.store)
        self.assertEqual(self.store.count(),6)


if __name__=='__main__':unittest.main()
