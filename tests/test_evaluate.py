import unittest

from radar.evaluate import evaluate


class EvaluateTests(unittest.TestCase):
    def test_review_and_loss_before_classification_are_reported_separately(self):
        def record(pk, relevance, routes):
            return {'id':pk, 'relevant':relevance, 'segment':'housing', 'variants':{
                variant:{'route':route, 'cost_rub':.01, 'duration_ms':100} for variant,route in zip('ABC', routes)}}

        results = evaluate([record(1, True, ['NOT_COLLECTED','REJECT','REVIEW']),
                            record(2, False, ['REVIEW','KEEP','REJECT'])])
        self.assertEqual(results['C']['f1'], 1)
        self.assertEqual(results['C']['estimated_rub_per_1000'], 10)
        self.assertEqual(results['A']['segments']['housing']['not_collected'], 1)
        self.assertEqual(results['B']['segments']['housing']['false_reject'], 1)