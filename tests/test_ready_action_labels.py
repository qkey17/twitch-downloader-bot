import unittest
from src.ui.ui_labels import ready_chat_label
import test_result_registry as registry

NORMAL='Получить готовый чат'
PARTIAL='Получить готовый неполный чат'


class SavedLabels(unittest.TestCase):
    def test_strict_saved_fact_and_legacy_malformed_fallback(self):
        for value in [None,{}, {'meta':{}},{'meta':{'is_live':True}},
                      {'meta_json':'bad'},{'meta_json':'[]'},{'meta_json':'null'},
                      {'meta':{'captured_during_live':'true'}},
                      {'meta':{'captured_during_live':1}},
                      {'meta':{'captured_during_live':False,'is_live':True}}]:
            with self.subTest(value=value):self.assertEqual(NORMAL,ready_chat_label(value))
        for value in [{'meta':{'captured_during_live':True,'is_live':False}},
                      {'meta_json':'{"captured_during_live":true}'}]:
            self.assertEqual(PARTIAL,ready_chat_label(value))


class GenerationLabels(unittest.TestCase):
    setUp=registry.ResultRegistryTestCase.setUp
    plan=registry.ResultRegistryTestCase.plan
    publish=registry.ResultRegistryTestCase.publish

    def test_label_belongs_to_the_selected_generation(self):
        from src.database.db_results import get_ready_result
        old=self.plan();old.meta['captured_during_live']=True
        self.publish(old);old.complete();old.close()
        saved=get_ready_result(old.vod_id)
        self.assertEqual(old.id,saved['id'])
        self.assertEqual(PARTIAL,ready_chat_label(saved))
        new=self.plan();new.meta['is_live']=True
        self.publish(new);new.complete();new.close()
        current=get_ready_result(new.vod_id)
        self.assertEqual(new.id,current['id'])
        self.assertEqual(NORMAL,ready_chat_label(current))
        self.assertEqual(PARTIAL,ready_chat_label(saved))
