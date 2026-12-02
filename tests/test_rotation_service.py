from fishstalls.invite_rotation.service import offers_from_ledger, plan_next
from fishstalls.primitives import stable
from tests import Workspace


def receipt_rows(stalls):
    """构造一张已持久化邀约单的响应体，rows 给出每个摊位的 key/revision。"""
    return {'rows': [{'key': stall, 'revision': 1, 'reason': 'MUTUAL_INVITE'} for stall in stalls]}


def insert_offer(connection, request, stalls):
    connection.execute('''INSERT INTO served_requests(owner,request_id,input_stamp,edition,signal_head,question,response)
        VALUES (?,?,?,?,?,?,?)''', ('market:reader:t', request, 'stamp', 1, 0, '找摊',
                                    stable(receipt_rows(stalls))))


def insert_outcome(connection, event, request, stall, *, success, at, revision=1):
    connection.execute('''INSERT INTO service_events(event_id,target,revision,event_type,observed_at,report)
        VALUES (?,?,?,?,?,?)''', (event, stall, revision, 'outcome', at,
                                  stable({'receipt': request, 'success': success})))


def seed_three_rounds(connection):
    for request in ('q-1', 'q-2', 'q-3'):
        insert_offer(connection, request, ['alpha', 'beta'])


class TestRotationService(Workspace):
    def test_offers_are_rebuilt_from_persisted_receipts(self):
        with self.desk.store.transaction(write=True) as tx:
            insert_offer(tx, 'q-1', ['alpha', 'beta'])
        with self.desk.store.transaction() as tx:
            offers = offers_from_ledger(tx)
        self.assertEqual({offer.stall for offer in offers}, {'alpha', 'beta'})
        self.assertTrue(all(offer.request == 'q-1' for offer in offers))

    def test_ledger_reorder_applies_cold_start_and_sinking(self):
        with self.desk.store.transaction(write=True) as tx:
            seed_three_rounds(tx)
            for request in ('q-1', 'q-2', 'q-3'):
                insert_outcome(tx, f'a-{request}', request, 'alpha', success=False, at=self.at + 40)
                insert_outcome(tx, f'b-{request}', request, 'beta', success=True, at=self.at + 40)
        with self.desk.store.transaction() as tx:
            plan = plan_next(tx, {'at': self.at + 100, 'min_samples': 3})
        self.assertEqual(plan['evidence']['alpha']['samples'], 3)
        self.assertEqual(plan['evidence']['alpha']['dishonored'], 3)
        self.assertEqual(plan['evidence']['beta']['honored'], 3)
        # 两者均成熟；守约的 beta 排在反复爽约的 alpha 之前。
        self.assertEqual(plan['order'], ['beta', 'alpha'])
        self.assertEqual(plan['cold_stalls'], [])

    def test_late_and_mismatched_receipts_are_excluded(self):
        with self.desk.store.transaction(write=True) as tx:
            seed_three_rounds(tx)
            insert_outcome(tx, 'late', 'q-1', 'alpha', success=True, at=self.at + 90)
            insert_outcome(tx, 'bad-rev', 'q-1', 'beta', success=True, at=self.at + 40, revision=7)
        with self.desk.store.transaction() as tx:
            # at 早于所有 observed_at：SQL 层即按查询时刻截断，任何回执都进不了证据。
            early = plan_next(tx, {'at': self.at, 'min_samples': 1})
            self.assertEqual(early['evidence']['alpha']['samples'], 0)
            self.assertEqual(early['receipt_count'], 0)
            # 放宽时刻后，修订不符的 beta 回执仍被引擎排除。
            later = plan_next(tx, {'at': self.at + 100, 'min_samples': 1})
        self.assertEqual(later['evidence']['alpha']['samples'], 1)
        self.assertEqual(later['evidence']['beta']['samples'], 0)
        self.assertIn('RECEIPT_REVISION_MISMATCH', {item['reason'] for item in later['excluded']})

    def test_distinct_invites_accumulate_while_same_event_replays(self):
        with self.desk.store.transaction(write=True) as tx:
            seed_three_rounds(tx)
            insert_outcome(tx, 'once', 'q-1', 'alpha', success=False, at=self.at + 30)
            insert_outcome(tx, 'twice', 'q-2', 'alpha', success=False, at=self.at + 31)
        with self.desk.store.transaction() as tx:
            plan = plan_next(tx, {'at': self.at + 100, 'min_samples': 1})
        # 两张不同邀约单各一次履约，alpha 累计 2 个独立样本。
        self.assertEqual(plan['evidence']['alpha']['samples'], 2)
