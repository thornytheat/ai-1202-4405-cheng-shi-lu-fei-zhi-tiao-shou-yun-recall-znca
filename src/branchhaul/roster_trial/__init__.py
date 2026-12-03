"""绿废名册签发前的车次召回试跑。

同一个待收运预约批次会分别在「线上名册」与「待签草稿」两个目录版本上跑完整的
召回与装车裁决，产出逐预约判定；试跑按 ``trial_id`` 幂等持久化，并发重试不会
新增判定。名册回滚或换版后旧试跑绑定失效，签发环节拒绝沿用；变更批次由
:mod:`branchhaul.roster_trial.adjudication` 裁定可一起生效的相容子集。
"""

from .contracts import Appointment, slot_view, side_view, classify
from .adjudication import adjudicate_batch
from .service import RosterTrialService

__all__ = [
    'Appointment',
    'RosterTrialService',
    'adjudicate_batch',
    'slot_view',
    'side_view',
    'classify',
]
