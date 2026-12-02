from .contracts import FulfillmentReceipt, Offer, RotationPlan, StallEvidence
from ..primitives import Problem


def offer_index(offers):
    """以 (邀约单, 摊位) 为键登记原邀约的修订号；同一键的修订号必须一致。"""
    index = {}
    for offer in offers:
        token = (offer.request, offer.stall)
        prior = index.get(token)
        if prior is not None and prior != offer.revision:
            # 同一张邀约单里同一摊位出现两个修订号，本身就是脏数据。
            raise Problem('OFFER_REVISION_CONFLICT', 'offer', 409)
        index[token] = offer.revision
    return index


def admit(receipt, offers, as_of):
    """判定一张回执能否计入排序证据，返回 (是否采纳, 原因)。"""
    if receipt.observed_at > as_of:
        # 晚于查询时刻上报的回执不能改写这次排位。
        return False, 'RECEIPT_AFTER_QUERY_TIME'
    expected_revision = offers.get((receipt.request, receipt.stall))
    if expected_revision is None:
        # 回执对不上原邀约单里的摊位。
        return False, 'RECEIPT_UNKNOWN_OFFER'
    if expected_revision != receipt.revision:
        # 回执对不上原邀约单里的修订。
        return False, 'RECEIPT_REVISION_MISMATCH'
    return True, None


def collect(offers, receipts, as_of):
    """只采纳有效且未越界的回执；同一邀约同一摊位的履约补报/重试不重复计数。

    幂等单位是 (邀约单, 摊位)：一张邀约单对某个摊位只有一次履约结果，
    对该结果的任何补报、重试（含更换事件键）都只计一次；相同事件键直接短路。
    同一摊位在不同邀约单（不同轮次）里的履约是各自独立的证据，分别累计，
    这样反复爽约才会跨多轮累积降位。
    """
    ledger = offer_index(offers)
    evidence = {}
    excluded = []
    counted = set()
    seen_events = set()
    ordered = sorted(receipts, key=lambda item: (item.observed_at, item.event))
    for receipt in ordered:
        valid, reason = admit(receipt, ledger, as_of)
        if not valid:
            excluded.append({'event': receipt.event, 'request': receipt.request,
                             'stall': receipt.stall, 'reason': reason})
            continue
        if receipt.event in seen_events:
            # 同一事件键的重投：整条忽略。
            continue
        token = (receipt.request, receipt.stall)
        if token in counted:
            # 同一邀约同一摊位的履约已计入，后续补报/重试不重复计数。
            excluded.append({'event': receipt.event, 'request': receipt.request,
                             'stall': receipt.stall, 'reason': 'RECEIPT_DUPLICATE_OFFER_STALL'})
            continue
        seen_events.add(receipt.event)
        counted.add(token)
        bucket = evidence.setdefault(receipt.stall, StallEvidence(receipt.stall))
        bucket.samples += 1
        bucket.honored += int(receipt.honored)
        bucket.dishonored += int(not receipt.honored)
        bucket.revisions.add(receipt.revision)
    return evidence, excluded


def reorder(offers, receipts, *, as_of, min_samples=3, stall_pool=None):
    """按履约证据重排下一张邀约单的摊位。

    冷启动保护：样本不足的摊位不因爽约降位，统一排在成熟摊位之前，给冷门摊攒样本的机会。
    成熟摊位按 Beta 后验可信率排序，反复爽约者自然沉底；所有平局用摊位键保证确定性。
    """
    if min_samples < 1:
        raise Problem('INVALID_MIN_SAMPLES', 'min_samples')
    parsed_offers = tuple(item if isinstance(item, Offer) else Offer.read(item) for item in offers)
    parsed_receipts = tuple(item if isinstance(item, FulfillmentReceipt) else FulfillmentReceipt.read(item)
                            for item in receipts)
    evidence, excluded = collect(parsed_offers, parsed_receipts, as_of)

    pool = list(stall_pool if stall_pool is not None else
                dict.fromkeys((offer.stall for offer in parsed_offers)))
    for stall in evidence:
        if stall not in pool:
            pool.append(stall)

    cold, mature = [], []
    for stall in pool:
        bucket = evidence.get(stall, StallEvidence(stall))
        bucket.cold = bucket.samples < min_samples
        (cold if bucket.cold else mature).append(stall)

    # 冷门摊：尚未攒齐样本，按曝光（样本）从少到多优先，平局按键名，避免饥饿。
    cold.sort(key=lambda stall: (evidence[stall].samples if stall in evidence else 0, stall))
    # 成熟摊：可信率高者在前；反复爽约（honor_rate 低）沉底，平局按键名。
    mature.sort(key=lambda stall: (-evidence[stall].honor_rate, stall))

    order = tuple(cold + mature)
    return RotationPlan(
        as_of=as_of,
        min_samples=min_samples,
        order=order,
        evidence={stall: _export(evidence.get(stall, StallEvidence(stall)), min_samples) for stall in pool},
        cold_stalls=tuple(cold),
        excluded=tuple(excluded),
    )


def _export(bucket, min_samples):
    return {'stall': bucket.stall, 'samples': bucket.samples, 'honored': bucket.honored,
            'dishonored': bucket.dishonored, 'honor_rate': round(bucket.honor_rate, 6),
            'revisions': sorted(bucket.revisions), 'cold': bucket.samples < min_samples}
