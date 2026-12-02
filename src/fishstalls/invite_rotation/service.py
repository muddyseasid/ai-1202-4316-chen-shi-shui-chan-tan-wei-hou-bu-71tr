from .contracts import FulfillmentReceipt, Offer
from .rotation import reorder
from ..primitives import Problem, decode, integer, key, record


def offers_from_ledger(connection, limit=500):
    """从已持久化的邀约回执里重建 (邀约单, 摊位, 修订号) 证据索引。

    served_requests.response 是一整张候补邀约单，rows 内每项是出具给某摊位的邀约，
    带 key（摊位）与 revision（对象修订号）。
    """
    rows = connection.execute('''SELECT request_id, response FROM served_requests
        ORDER BY rowid DESC LIMIT ?''', (limit,))
    offers = []
    for entry in rows:
        receipt = decode(entry['response'])
        for line in receipt.get('rows', ()):
            offers.append(Offer(entry['request_id'], line['key'], line['revision']))
    return offers


def fulfillment_events(connection, as_of):
    """读取 outcome 履约事件，按查询时刻截断；晚于 as_of 的事件不参与这次排位。"""
    timeline = connection.execute('''SELECT event_id,target,revision,observed_at,report FROM service_events
        WHERE event_type='outcome' AND observed_at<=? ORDER BY observed_at,sequence''', (as_of,))
    receipts = []
    for event in timeline:
        payload = decode(event['report'])
        # outcome 事件以 receipt 字段回指原邀约单，success 表示是否守约履约。
        receipts.append(FulfillmentReceipt(event['event_id'], key(payload['receipt'], 'receipt'),
                                           event['target'], event['revision'],
                                           bool(payload['success']), event['observed_at']))
    return receipts


def plan_next(connection, message):
    """场务员入口：给定查询时刻与样本阈值，重排下一张邀约单的摊位顺序。"""
    body = record(message, 'rotation')
    as_of = integer(body.get('at'), 'at')
    min_samples = integer(body.get('min_samples', 3), 'min_samples', 1, 1000)
    limit = integer(body.get('history', 500), 'history', 1, 5000)
    stall_pool = body.get('stall_pool')
    pool = None
    if stall_pool is not None:
        if not isinstance(stall_pool, list) or not stall_pool:
            raise Problem('INVALID_STALL_POOL', 'stall_pool')
        pool = [key(item, 'stall_pool') for item in stall_pool]
    offers = offers_from_ledger(connection, limit)
    receipts = fulfillment_events(connection, as_of)
    plan = reorder(offers, receipts, as_of=as_of, min_samples=min_samples, stall_pool=pool)
    return {
        'as_of': plan.as_of,
        'min_samples': plan.min_samples,
        'order': list(plan.order),
        'cold_stalls': list(plan.cold_stalls),
        'evidence': plan.evidence,
        'excluded': list(plan.excluded),
        'offer_count': len(offers),
        'receipt_count': len(receipts),
    }
