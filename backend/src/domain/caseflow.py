"""同型合查单的领域状态机：补录桥接、接单派活、撤桥、回执与结案。

只对普通字典做纯计算，持久化与并发控制在 services 层完成。
归簇始终以运行结果冻结的 cluster_snapshot 为同一版依据。
"""
import numpy as np

from .clustering import build_clusters


CASE_OPEN = '待接单'
CASE_ACTIVE = '复测中'
CASE_CLOSED = '已结案'

BRIDGE_ACTIVE = 'active'
BRIDGE_WITHDRAWN = 'withdrawn'

# 原始批次回执：主单与批内其余已领复测两条线
RECEIPT_KIND_PRIMARY = 'primary'
RECEIPT_KIND_RETEST = 'retest'


def initial_state():
    return {
        'bridges': {},          # change_id -> 桥接批档案
        'acceptances': [],      # [{cluster_nos, by, at}] 记录接单时刻覆盖的原始簇号
        'receipts': [],         # [{receipt_id, change_id, kind, by, at, note}]
        'sequence': 0,
    }


def validate_bridge(snapshot, state, change_id, readings, owner):
    if not change_id or not isinstance(change_id, str):
        raise ValueError('桥接批编号不能为空')
    existing = state['bridges'].get(change_id)
    if existing is not None and existing['status'] == BRIDGE_ACTIVE:
        raise ValueError(f'桥接批 {change_id} 已补录，请勿重复派活')
    if any(row['change_id'] == change_id for row in snapshot['primaries']):
        raise ValueError(f'{change_id} 是当前档越线批，不能作为桥接批补录')
    features = snapshot['features']
    if set(readings.keys()) != set(features):
        raise ValueError(f'桥接批须提供五项读数：{", ".join(features)}')
    cleaned = {}
    for key in features:
        value = readings[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not np.isfinite(value):
            raise ValueError(f'{key} 须为有限数字')
        cleaned[key] = float(value)
    if owner not in {row['owner'] for row in snapshot['primaries']}:
        raise ValueError('桥接批的接单工位须与回查单工位一致')
    return cleaned


def add_bridge(snapshot, state, change_id, readings, owner, strip_id, actor, at):
    cleaned = validate_bridge(snapshot, state, change_id, readings, owner)
    rank = max((row['queue_rank'] for row in snapshot['primaries']), default=0) + len(state['bridges']) + 1
    record = {
        'queue_rank': rank,
        'change_id': change_id,
        'strip_id': strip_id or change_id,
        'tank_id': snapshot['primaries'][0]['tank_id'],
        'sampled_at': at,
        'owner': owner,
        'route': '补录桥接',
        'priority': '当班复查',
        **cleaned,
    }
    state['bridges'][change_id] = {
        'record': record,
        'status': BRIDGE_ACTIVE,
        'created_at': at,
        'created_by': actor,
        'withdrawn_at': None,
        'withdrawn_by': None,
    }
    return record


def active_primaries(snapshot, state):
    rows = [dict(row) for row in snapshot['primaries']]
    for item in state['bridges'].values():
        if item['status'] == BRIDGE_ACTIVE:
            rows.append(dict(item['record']))
    return rows


def current_clusters(snapshot, state):
    """用同一版尺度与阈值，在原始越线批加生效桥接批上重算连通簇。"""
    rows = active_primaries(snapshot, state)
    scales = np.asarray([snapshot['scales'][key] for key in snapshot['features']], dtype=float)
    groups, edges = build_clusters(rows, snapshot['distance_limit'], scales=scales)
    return groups, edges, rows


def base_cluster_map(snapshot):
    """无桥接时的归簇：change_id -> 簇号。"""
    groups, _ = build_clusters(
        list(snapshot['primaries']),
        snapshot['distance_limit'],
        scales=np.asarray([snapshot['scales'][key] for key in snapshot['features']], dtype=float),
    )
    mapping = {}
    for group in groups:
        for change_id in group.change_ids:
            mapping[change_id] = group.cluster_no
    return mapping


def record_acceptance(snapshot, state, actor, at):
    groups, _, _ = current_clusters(snapshot, state)
    base_map = base_cluster_map(snapshot)
    accepted_cluster_nos = {no for item in state['acceptances'] for no in item['cluster_nos']}
    new = []
    for group in groups:
        base_nos = sorted({base_map[cid] for cid in group.change_ids if cid in base_map})
        if base_nos and not (set(base_nos) & accepted_cluster_nos):
            entry = {'cluster_nos': base_nos, 'by': actor, 'at': at}
            state['acceptances'].append(entry)
            new.extend(base_nos)
    return new


def earliest_acceptance(state, base_cluster_nos):
    accepted = [item for item in state['acceptances'] if set(item['cluster_nos']) & base_cluster_nos]
    return min(accepted, key=lambda item: item['at']) if accepted else None


def withdraw_bridge(snapshot, state, change_id, actor, at):
    bridge = state['bridges'].get(change_id)
    if bridge is None:
        raise LookupError(f'找不到桥接批 {change_id}')
    if bridge['status'] != BRIDGE_ACTIVE:
        raise ValueError(f'桥接批 {change_id} 已撤掉，不能重复撤桥')
    # 先在桥接仍生效时取相邻原始批，撤桥后回执跟原批走。
    _, edges, _ = current_clusters(snapshot, state)
    neighbors = {
        edge['right_change'] if edge['left_change'] == change_id else edge['left_change']
        for edge in edges if change_id in (edge['left_change'], edge['right_change'])
    }
    original_neighbors = [cid for cid in neighbors if cid in base_cluster_map(snapshot)]
    target = min(original_neighbors, default=None)
    bridge['status'] = BRIDGE_WITHDRAWN
    bridge['withdrawn_at'] = at
    bridge['withdrawn_by'] = actor
    moved = []
    if target is not None:
        for receipt in state['receipts']:
            if receipt['change_id'] == change_id:
                receipt['change_id'] = target
                receipt['migrated_from'] = change_id
                moved.append(receipt['receipt_id'])
    return target, moved


def _case_of_change(snapshot, state, change_id):
    cases, _ = derive_cases(snapshot, state)
    for case in cases:
        if change_id in case['change_ids']:
            return case
    return None


def add_receipt(snapshot, state, change_id, kind, actor, at, note):
    base_map = base_cluster_map(snapshot)
    is_bridge = change_id in state['bridges']
    if change_id not in base_map and not is_bridge:
        raise LookupError(f'批次 {change_id} 不在本运行的合查范围内')
    if kind not in (RECEIPT_KIND_PRIMARY, RECEIPT_KIND_RETEST):
        raise ValueError('回执类型须为 primary 或 retest')
    case = _case_of_change(snapshot, state, change_id)
    if case is None or case['accepted_by'] is None:
        raise ValueError('所在合查簇尚未接单，不能提交回执')
    if is_bridge:
        # 补录连起已接单簇后，桥接批属于新活，只有最早接单者能派。
        if state['bridges'][change_id]['status'] != BRIDGE_ACTIVE:
            raise ValueError('桥接批已撤掉，回执随原批走，不再对桥接批收执')
        if case['accepted_by'] != actor:
            raise PermissionError('只有最早接单者能对桥接批派新活')
    # 两张原单已领的复测照做：原始批回执不限制提交人，同批同类型不重复收执。
    if any(item['change_id'] == change_id and item['kind'] == kind for item in state['receipts']):
        raise ValueError(f'{change_id} 的 {kind} 回执已收齐，请勿重复派活')
    state['sequence'] += 1
    receipt = {
        'receipt_id': state['sequence'],
        'change_id': change_id,
        'kind': kind,
        'by': actor,
        'at': at,
        'note': note or '',
    }
    state['receipts'].append(receipt)
    return receipt


def derive_cases(snapshot, state):
    """推导当前合查单：簇、接单者、待收回执与结案状态。"""
    groups, edges, rows = current_clusters(snapshot, state)
    base_map = base_cluster_map(snapshot)
    receipts = {}
    for receipt in state['receipts']:
        receipts.setdefault(receipt['change_id'], []).append(receipt)

    cases = []
    for group in groups:
        base_members = [cid for cid in group.change_ids if cid in base_map]
        bridge_members = [
            cid for cid in group.change_ids
            if cid in state['bridges'] and state['bridges'][cid]['status'] == BRIDGE_ACTIVE
        ]
        base_nos = {base_map[cid] for cid in base_members}
        acceptance = earliest_acceptance(state, base_nos)
        # 结案口径：各原始批次收齐主单与已领复测两类回执；桥接批撤桥后随原批走。
        pending = []
        for cid in base_members:
            kinds = {item['kind'] for item in receipts.get(cid, [])}
            for required_kind, label in ((RECEIPT_KIND_PRIMARY, '主单回执'), (RECEIPT_KIND_RETEST, '原单复测回执')):
                if required_kind not in kinds:
                    pending.append(f'{cid}:{label}')
        closed = bool(base_members) and not pending and acceptance is not None
        status = CASE_CLOSED if closed else (CASE_ACTIVE if acceptance else CASE_OPEN)
        cases.append({
            'cluster_no': group.cluster_no,
            'change_ids': list(group.change_ids),
            'base_change_ids': base_members,
            'bridge_change_ids': bridge_members,
            'owner': group.owner,
            'primary_change': group.primary_change,
            'primary_strip': group.primary_strip,
            'accepted_by': acceptance['by'] if acceptance else None,
            'accepted_at': acceptance['at'] if acceptance else None,
            'case_status': status,
            'pending_receipts': pending,
            'receipts': [item for cid in group.change_ids for item in receipts.get(cid, [])],
        })
    return cases, edges
