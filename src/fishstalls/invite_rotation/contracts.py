from dataclasses import dataclass, field

from ..primitives import Problem, integer, key, record


@dataclass(frozen=True)
class Offer:
    """一张已出具的候补邀约单里的某个摊位。"""

    request: str
    stall: str
    revision: int

    @classmethod
    def read(cls, raw):
        entry = record(raw, 'offer')
        return cls(key(entry.get('request'), 'request'),
                   key(entry.get('stall'), 'stall'),
                   integer(entry.get('revision'), 'revision', 1))


@dataclass(frozen=True)
class FulfillmentReceipt:
    """场务员补报的履约回执，绑定在原邀约单的摊位与修订上。"""

    event: str
    request: str
    stall: str
    revision: int
    honored: bool
    observed_at: int

    @classmethod
    def read(cls, raw):
        entry = record(raw, 'receipt')
        honored = entry.get('honored')
        if type(honored) is not bool:
            raise Problem('BOOLEAN_REQUIRED', 'honored')
        return cls(key(entry.get('event'), 'event'),
                   key(entry.get('request'), 'request'),
                   key(entry.get('stall'), 'stall'),
                   integer(entry.get('revision'), 'revision', 1),
                   honored,
                   integer(entry.get('observed_at'), 'observed_at'))


@dataclass
class StallEvidence:
    """单个摊位累计的可对账排序证据。"""

    stall: str
    samples: int = 0
    honored: int = 0
    dishonored: int = 0
    revisions: set = field(default_factory=set)
    cold: bool = True

    @property
    def honor_rate(self):
        # Beta(1+honored, 1+dishonored) 的后验均值，含单位先验，零样本时为 0.5。
        return (1 + self.honored) / (2 + self.samples)


@dataclass(frozen=True)
class RotationPlan:
    """一次重排的可对账结果。"""

    as_of: int
    min_samples: int
    order: tuple
    evidence: dict
    cold_stalls: tuple
    excluded: tuple
