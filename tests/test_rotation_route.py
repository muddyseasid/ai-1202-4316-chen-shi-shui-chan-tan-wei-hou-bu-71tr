from unittest.mock import patch

from fishstalls.http_api import dispatch, ROTATION
from fishstalls.primitives import Problem, stable
from tests import Workspace


def insert_offer(connection, request, stalls):
    connection.execute('''INSERT INTO served_requests(owner,request_id,input_stamp,edition,signal_head,question,response)
        VALUES (?,?,?,?,?,?,?)''', ('market:reader:t', request, 'stamp', 1, 0, '找摊',
                                    stable({'rows': [{'key': s, 'revision': 1, 'reason': 'MUTUAL_INVITE'}
                                                     for s in stalls]})))


def insert_outcome(connection, event, request, stall, *, success, at, revision=1):
    connection.execute('''INSERT INTO service_events(event_id,target,revision,event_type,observed_at,report)
        VALUES (?,?,?,?,?,?)''', (event, stall, revision, 'outcome', at,
                                  stable({'receipt': request, 'success': success})))


class TestRotationRoute(Workspace):
    def seed(self):
        with self.desk.store.transaction(write=True) as tx:
            for request in ('q-1', 'q-2', 'q-3'):
                insert_offer(tx, request, ['alpha', 'beta'])
            for request in ('q-1', 'q-2', 'q-3'):
                insert_outcome(tx, f'a-{request}', request, 'alpha', success=False, at=self.at + 40)
                insert_outcome(tx, f'b-{request}', request, 'beta', success=True, at=self.at + 40)

    def test_route_requires_operator_token(self):
        self.seed()
        # 匿名/读者不能调用运营重排。
        with self.assertRaisesRegex(Problem, 'OPERATOR_TOKEN_REQUIRED'):
            dispatch(self.desk, 'POST', ROTATION, {'at': self.at + 100})

    def test_route_returns_reordering_for_operator(self):
        self.seed()
        with patch.dict('os.environ', {'SERVICE_OPERATOR_TOKEN': 'operator-token'}):
            status, body = dispatch(self.desk, 'POST', ROTATION,
                                    {'at': self.at + 100, 'min_samples': 3},
                                    authorization='Bearer operator-token')
        self.assertEqual(status, 200)
        self.assertEqual(body['order'], ['beta', 'alpha'])
        self.assertEqual(body['evidence']['alpha']['dishonored'], 3)
        self.assertEqual(body['excluded'], [])

    def test_route_lists_under_routes(self):
        _, routes = dispatch(self.desk, 'GET', '/routes')
        self.assertIn('POST ' + ROTATION, routes['operator'])
