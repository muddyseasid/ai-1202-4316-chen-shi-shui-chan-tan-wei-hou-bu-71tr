from unittest import TestCase

from fishstalls.invite_rotation.contracts import FulfillmentReceipt, Offer
from fishstalls.invite_rotation.rotation import admit, collect, offer_index, reorder
from fishstalls.primitives import Problem


def offer(request, stall, revision=1):
    return {'request': request, 'stall': stall, 'revision': revision}


def receipt(event, request, stall, *, honored, at, revision=1):
    return {'event': event, 'request': request, 'stall': stall,
            'revision': revision, 'honored': honored, 'observed_at': at}


class TestRotation(TestCase):
    def setUp(self):
        self.at = 1000
        # 三个摊位各出现在邀约单 q-1 中，修订号均为 1。
        self.offers = [offer('q-1', 'cold-a'), offer('q-1', 'cold-b'), offer('q-1', 'hot-c')]

    def three_round_offers(self):
        # 三轮邀约单，每个摊位在每轮各出现一次，可承载独立的逐轮履约证据。
        rounds = list(self.offers)
        for request in ('q-2', 'q-3'):
            rounds.extend(offer(request, stall) for stall in ('cold-a', 'cold-b', 'hot-c'))
        return rounds

    def plan(self, receipts, **kwargs):
        return reorder(self.offers, receipts, as_of=self.at, min_samples=3, **kwargs)

    def test_cold_stalls_protected_from_noshow_demotion(self):
        # cold-a 在两轮里都爽约（2 样本、未攒齐），但冷启动保护下不得被降位；
        # hot-c 三轮全守约（3 样本、成熟）。零样本 cold-b 与 2 样本 cold-a 都应排在 hot-c 之前。
        offers = self.three_round_offers()
        receipts = [
            receipt('a1', 'q-1', 'cold-a', honored=False, at=self.at - 30),
            receipt('a2', 'q-2', 'cold-a', honored=False, at=self.at - 20),
            receipt('c1', 'q-1', 'hot-c', honored=True, at=self.at - 30),
            receipt('c2', 'q-2', 'hot-c', honored=True, at=self.at - 20),
            receipt('c3', 'q-3', 'hot-c', honored=True, at=self.at - 10),
        ]
        plan = reorder(offers, receipts, as_of=self.at, min_samples=3)
        self.assertEqual(set(plan.cold_stalls), {'cold-b', 'cold-a'})
        # 冷摊按曝光少者优先：cold-b(0) 在 cold-a(2) 前；成熟的 hot-c 沉到最后。
        self.assertEqual(plan.order, ('cold-b', 'cold-a', 'hot-c'))
        self.assertTrue(plan.evidence['cold-a']['cold'])
        self.assertFalse(plan.evidence['hot-c']['cold'])

    def test_repeated_noshow_sinks_after_samples_accumulate(self):
        # 三轮邀约单，cold-a 反复爽约、cold-b 反复守约；攒齐样本后爽约摊必须沉底。
        offers = [*self.offers,
                  offer('q-2', 'cold-a'), offer('q-2', 'cold-b'), offer('q-2', 'hot-c'),
                  offer('q-3', 'cold-a'), offer('q-3', 'cold-b'), offer('q-3', 'hot-c')]
        receipts = [
            *(receipt(f'a{i}', f'q-{i+1}', 'cold-a', honored=False, at=self.at - 40 + i) for i in range(3)),
            *(receipt(f'b{i}', f'q-{i+1}', 'cold-b', honored=True, at=self.at - 40 + i) for i in range(3)),
        ]
        plan = reorder(offers, receipts, as_of=self.at, min_samples=3)
        # cold-a、cold-b 都攒齐 3 单成为成熟摊；零样本的 hot-c 仍是受保护冷摊并排在最前。
        self.assertEqual(plan.cold_stalls, ('hot-c',))
        # 成熟摊内部，反复爽约的 cold-a 必须沉到守约的 cold-b 之后。
        self.assertEqual(plan.order, ('hot-c', 'cold-b', 'cold-a'))
        self.assertEqual(plan.evidence['cold-a']['dishonored'], 3)
        self.assertLess(plan.evidence['cold-a']['honor_rate'], plan.evidence['cold-b']['honor_rate'])

    def test_receipt_for_unknown_stall_is_excluded(self):
        receipts = [receipt('e1', 'q-1', 'ghost-stall', honored=True, at=self.at - 5)]
        plan = self.plan(receipts)
        self.assertEqual(plan.excluded[0]['reason'], 'RECEIPT_UNKNOWN_OFFER')
        self.assertNotIn('ghost-stall', plan.evidence)
        # 对不上原邀约的回执不计入证据，摊位池仍只来自原邀约单。
        self.assertEqual(plan.order, ('cold-a', 'cold-b', 'hot-c'))

    def test_receipt_with_wrong_revision_is_excluded(self):
        receipts = [receipt('e1', 'q-1', 'hot-c', honored=True, at=self.at - 5, revision=9)]
        plan = self.plan(receipts)
        self.assertEqual(plan.excluded[0]['reason'], 'RECEIPT_REVISION_MISMATCH')
        self.assertEqual(plan.evidence['hot-c']['samples'], 0)

    def test_late_receipt_cannot_rewrite_the_ranking(self):
        before = self.plan([receipt('e1', 'q-1', 'hot-c', honored=True, at=self.at - 5)])
        # 同一证据在更晚的时刻重查，晚于查询时刻的爽约回执不得改写排位。
        receipts = [
            receipt('e1', 'q-1', 'hot-c', honored=True, at=self.at - 5),
            *(receipt(f'late{i}', 'q-1', 'hot-c', honored=False, at=self.at + 1 + i) for i in range(3)),
        ]
        after = reorder(self.offers, receipts, as_of=self.at, min_samples=3)
        self.assertTrue(all(item['reason'] == 'RECEIPT_AFTER_QUERY_TIME' for item in after.excluded))
        self.assertEqual(after.evidence['hot-c'], before.evidence['hot-c'])
        self.assertEqual(after.order, before.order)

    def test_retry_and_backfill_do_not_double_count(self):
        original = receipt('e1', 'q-1', 'cold-a', honored=False, at=self.at - 10)
        # 同事件键重投、以及换事件键的补报，针对的都是同一邀约同一摊位的同一次履约。
        receipts = [
            original,
            {**original, 'observed_at': self.at - 9},
            {**original, 'event': 'e1-retry', 'observed_at': self.at - 8},
        ]
        plan = self.plan(receipts)
        self.assertEqual(plan.evidence['cold-a']['samples'], 1)
        self.assertEqual(plan.evidence['cold-a']['dishonored'], 1)
        self.assertEqual([item['reason'] for item in plan.excluded], ['RECEIPT_DUPLICATE_OFFER_STALL'])

    def test_distinct_fulfillments_across_invites_each_count(self):
        # 同一摊位在不同邀约单（不同轮次）里的履约是独立证据，跨轮累计才形成反复爽约。
        offers = [*self.offers, offer('q-2', 'cold-a'), offer('q-3', 'cold-a')]
        receipts = [
            receipt('e1', 'q-1', 'cold-a', honored=False, at=self.at - 30),
            receipt('e2', 'q-2', 'cold-a', honored=False, at=self.at - 20),
            receipt('e3', 'q-3', 'cold-a', honored=True, at=self.at - 10),
        ]
        plan = reorder(offers, receipts, as_of=self.at, min_samples=3)
        self.assertEqual(plan.evidence['cold-a']['samples'], 3)
        self.assertEqual(plan.evidence['cold-a']['dishonored'], 2)
        self.assertEqual(plan.evidence['cold-a']['honored'], 1)

    def test_different_invite_for_same_stall_counts_separately(self):
        # 不同邀约单里的同一摊位是不同证据，应各自计数。
        offers = [*self.offers, offer('q-2', 'cold-a')]
        receipts = [
            receipt('e1', 'q-1', 'cold-a', honored=False, at=self.at - 20),
            receipt('e2', 'q-2', 'cold-a', honored=False, at=self.at - 10),
        ]
        plan = reorder(offers, receipts, as_of=self.at, min_samples=2)
        self.assertEqual(plan.evidence['cold-a']['samples'], 2)

    def test_admit_helper_matches_offer_and_revision(self):
        index = offer_index(tuple(Offer.read(item) for item in self.offers))
        good = FulfillmentReceipt.read(receipt('e1', 'q-1', 'cold-a', honored=True, at=self.at))
        self.assertEqual(admit(good, index, self.at), (True, None))
        stale = FulfillmentReceipt.read({**receipt('e2', 'q-1', 'cold-a', honored=True, at=self.at), 'revision': 7})
        self.assertEqual(admit(stale, index, self.at)[1], 'RECEIPT_REVISION_MISMATCH')
        future = FulfillmentReceipt.read(receipt('e3', 'q-1', 'cold-a', honored=True, at=self.at + 1))
        self.assertEqual(admit(future, index, self.at)[1], 'RECEIPT_AFTER_QUERY_TIME')

    def test_conflicting_offer_revision_rejected(self):
        bad = [offer('q-1', 'cold-a', 1), offer('q-1', 'cold-a', 2)]
        with self.assertRaisesRegex(Problem, 'OFFER_REVISION_CONFLICT'):
            collect(tuple(Offer.read(item) for item in bad), (), self.at)

    def test_ties_are_deterministic_by_stall_key(self):
        # 两个零样本冷摊与两个同分成熟摊，顺序必须稳定、按键名确定。
        receipts = [
            *(receipt(f'x{i}', 'q-1', 'hot-c', honored=True, at=self.at - 10 + i) for i in range(3)),
            *(receipt(f'y{i}', 'q-1', 'cold-b', honored=True, at=self.at - 10 + i) for i in range(3)),
        ]
        first = self.plan(receipts).order
        second = self.plan(list(reversed(receipts))).order
        self.assertEqual(first, second)
        self.assertEqual(first, ('cold-a', 'cold-b', 'hot-c'))

    def test_invalid_min_samples_rejected(self):
        with self.assertRaisesRegex(Problem, 'INVALID_MIN_SAMPLES'):
            reorder(self.offers, [], as_of=self.at, min_samples=0)

    def test_honored_flag_must_be_boolean(self):
        with self.assertRaisesRegex(Problem, 'BOOLEAN_REQUIRED'):
            FulfillmentReceipt.read({**receipt('e1', 'q-1', 'cold-a', honored=True, at=self.at), 'honored': 'yes'})
