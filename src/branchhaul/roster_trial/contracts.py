"""试跑预约与判定的数据形状。

预约对象与 ``POST /api/haul`` 的查询同形（``request_id`` 即预约编号），额外接受
``appointment_id`` / ``id`` 作为别名。试跑只复用检索与裁决流水线，不写回执，
因此不会与正式查询的回执幂等表互相干扰。
"""

from ..storage import Problem, as_object, key, number, whole


QUERY_FIELDS = ('text', 'scope', 'district', 'category')


class Appointment:
    """一个待收运预约及其规范化查询。"""

    def __init__(self, appointment_id, actor, query):
        self.appointment_id = appointment_id
        self.actor = actor
        self.query = query

    @classmethod
    def read(cls, raw, default_at, now, default_actor, settings):
        document = as_object(raw, 'appointment')
        appointment_id = key(document.get('request_id') or document.get('appointment_id') or document.get('id'),
                             'appointment_id')
        query = {'request_id': appointment_id}
        for field in QUERY_FIELDS:
            if field in document and document[field] is not None:
                bound = 420 if field == 'text' else 120
                query[field] = key(document[field], field, bound)
        if not query.get('text'):
            raise Problem('invalid_text', f'appointment {appointment_id} needs the original query text')
        query['subject'] = key(document.get('subject', appointment_id), 'subject')
        query['limit'] = whole(document.get('limit', 4), 'limit', 1, settings['display_limit'])
        query['amount'] = whole(document.get('amount', 1), 'amount', 1, settings['max_request'])
        if document.get('branch_cm') is not None:
            query['branch_cm'] = number(document['branch_cm'], 'branch_cm')
        at = document.get('at', default_at)
        query['at'] = whole(at, 'at', high=now)
        actor = key(document.get('actor', default_actor), 'actor')
        return cls(appointment_id, actor, query)

    def to_record(self):
        return {'appointment_id': self.appointment_id, 'actor': self.actor, 'query': self.query}

    @classmethod
    def from_record(cls, record):
        return cls(record['appointment_id'], record['actor'], dict(record['query']))


def slot_view(line):
    """把一条装车建议压缩成可对账的纯数据。"""
    described = line.describe()
    return {
        'identifier': described['identifier'],
        'title': described['title'],
        'district': described['district'],
        'category': described['category'],
        'source': described['source'],
        'capacity': described['capacity'],
        'branch_cm': described['branch_cm'],
        'quantity': described['quantity'],
        'reason': described['reason'],
    }


def side_view(evaluation):
    """一个目录版本（线上或草稿）下，单条预约的召回裁决快照。"""
    decision = evaluation['decision']
    slots = [slot_view(line) for line in decision.lines]
    details = decision.details or {}
    return {
        'servable': bool(decision.lines),
        'outcome': decision.status,
        'slots': slots,
        'slot_ids': [item['identifier'] for item in slots],
        'quantities': {item['identifier']: item['quantity'] for item in slots},
        'eligible_count': len(evaluation['eligible'].accepted),
        'rejected': evaluation['eligible'].reasons,
        'recall_fallback': evaluation['combined'].reason,
        'scheduled_kg': details.get('scheduled_kg'),
        'unassigned_kg': details.get('unassigned_kg'),
    }


def classify(online, draft):
    """比较同一预约在两个版本上的可派车状态。

    ``regression_lost`` 是签发红线：线上原本有车，换版后无车可派。
    """
    if online['servable'] and not draft['servable']:
        return 'regression_lost'
    if not online['servable'] and draft['servable']:
        return 'new_coverage'
    if online['slot_ids'] == draft['slot_ids']:
        if online['quantities'] == draft['quantities']:
            return 'unchanged'
        return 'quantity_adjusted'
    return 'rerouted'


def build_verdict(appointment, online, draft):
    classification = classify(online, draft)
    return {
        'appointment_id': appointment.appointment_id,
        'subject': appointment.query['subject'],
        'actor': appointment.actor,
        'at': appointment.query['at'],
        'text': appointment.query['text'],
        'filters': {
            'district': appointment.query.get('district'),
            'category': appointment.query.get('category'),
            'amount': appointment.query['amount'],
            'branch_cm': appointment.query.get('branch_cm'),
        },
        'online': online,
        'draft': draft,
        'classification': classification,
        'regression': classification == 'regression_lost',
        'slot_set_changed': online['slot_ids'] != draft['slot_ids'],
    }
