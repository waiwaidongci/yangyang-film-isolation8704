import sys
sys.path.insert(0, '/workspace/backend')

from src.domain.project import analyze
from src.domain.inputs import normalize_rows
from src.domain.fixtures import demo_rows
from src.domain import caseflow
from src.domain.clustering import scaled_distance, fit_scales
import numpy as np

rows = normalize_rows(demo_rows())
result = analyze(rows, {})
snap = result['cluster_snapshot']
prim = {p['change_id']: p for p in snap['primaries']}

# 基线：4 簇，其中 2 与 4 都是冲洗班长
base = caseflow.base_cluster_map(snap)
print('base clusters:', {c: sorted([k for k, v in base.items() if v == c]) for c in set(base.values())})

state = caseflow.initial_state()

# 构造一个桥接批：读数取 02 与 03 主条中点，应同时与两者距离 <= 阈值
p2, p3 = prim['DH02-261125-02'], prim['DH02-261125-03']
scales = np.asarray([snap['scales'][k] for k in snap['features']])
mid = {k: (p2[k] + p3[k]) / 2 for k in snap['features']}
d2 = scaled_distance({**p2}, {**mid, 'owner': p2['owner']}, scales)
d3 = scaled_distance({**p3}, {**mid, 'owner': p3['owner']}, scales)
print('bridge distances to 02 / 03:', round(d2, 4), round(d3, 4))
assert d2 <= snap['distance_limit'] and d3 <= snap['distance_limit']

caseflow.add_bridge(snap, state, 'DH02-261125-B1', mid, '冲洗班长', 'B1-A', 'viewer@demo.local', '2026-11-25T14:00:00+00:00')
cases, edges = caseflow.derive_cases(snap, state)
merged = [c for c in cases if set(c['change_ids']) >= {'DH02-261125-02', 'DH02-261125-03'}]
print('after bridge, clusters:', [c['change_ids'] for c in cases])
assert merged and 'DH02-261125-B1' in merged[0]['change_ids']

# 接单：两个原始簇（2、4）都未接单 -> 一次接单记账；重复接单不产生新记账
n1 = caseflow.record_acceptance(snap, state, 'viewer@demo.local', '2026-11-25T14:05:00+00:00')
n2 = caseflow.record_acceptance(snap, state, 'viewer@demo.local', '2026-11-25T14:06:00+00:00')
print('accept new clusters on 1st/2nd:', n1, n2)
assert len(n1) >= 2 and n2 == []

cases, _ = caseflow.derive_cases(snap, state)
mc = next(c for c in cases if 'DH02-261125-B1' in c['change_ids'])
print('merged case accepted_by:', mc['accepted_by'], 'status:', mc['case_status'])
assert mc['accepted_by'] == 'viewer@demo.local' and mc['case_status'] == caseflow.CASE_ACTIVE

# 桥接批新活：非最早接单者不能派活（PermissionError）
try:
    caseflow.add_receipt(snap, state, 'DH02-261125-B1', 'primary', 'someone@x', 't1', '')
    raise AssertionError('应拒绝非最早接单者')
except PermissionError:
    print('non-earliest actor blocked: OK')

# 最早接单者可对桥接批派活/收执
r_b1 = caseflow.add_receipt(snap, state, 'DH02-261125-B1', 'primary', 'viewer@demo.local', '2026-11-25T14:10:00+00:00', '桥接复测')
# 重复同类型回执被拒
try:
    caseflow.add_receipt(snap, state, 'DH02-261125-B1', 'primary', 'viewer@demo.local', 't2', '')
    raise AssertionError('应拒绝重复回执')
except ValueError:
    print('duplicate receipt blocked: OK')

# 两张原单已领的复测照做：原始批任何人可提交 primary/retest
for cid in ('DH02-261125-02', 'DH02-261125-03', 'DH02-261125-04', 'DH02-261125-01'):
    caseflow.add_receipt(snap, state, cid, 'primary', 'station@x', f'{cid}-p', '')
    caseflow.add_receipt(snap, state, cid, 'retest', 'station@x', f'{cid}-r', '')

cases, _ = caseflow.derive_cases(snap, state)
mc = next(c for c in cases if 'DH02-261125-B1' in c['change_ids'])
print('merged pending before withdraw:', mc['pending_receipts'], 'status:', mc['case_status'])
assert mc['case_status'] == caseflow.CASE_CLOSED

# 撤桥：B1 回执迁移到相邻原始批；桥接批移出簇
target, moved = caseflow.withdraw_bridge(snap, state, 'DH02-261125-B1', 'analyst@demo.local', '2026-11-25T15:00:00+00:00')
print('withdraw target:', target, 'moved receipts:', moved)
assert target in base and moved == [r_b1['receipt_id']]
migrated = [r for r in state['receipts'] if r['receipt_id'] == r_b1['receipt_id']][0]
assert migrated['change_id'] == target and migrated.get('migrated_from') == 'DH02-261125-B1'

cases, _ = caseflow.derive_cases(snap, state)
print('after withdraw clusters:', [c['change_ids'] for c in cases])
assert all('DH02-261125-B1' not in c['change_ids'] for c in cases)
# 簇恢复原始形态
assert {tuple(c['base_change_ids']) for c in cases}
# 撤桥恢复原始簇：含 01/03/04 的簇回执齐全仍结案；02 独立为复测中但无待收；09 待接单
by_first = {c['change_ids'][0]: c for c in cases}
c2 = next(c for c in cases if c['change_ids'] == ['DH02-261125-03','DH02-261125-04','DH02-261125-01'])
assert c2['case_status'] == caseflow.CASE_CLOSED and not c2['pending_receipts']
c4 = next(c for c in cases if c['change_ids'] == ['DH02-261125-02'])
assert c4['case_status'] == caseflow.CASE_CLOSED and not c4['pending_receipts'] and c4['accepted_by']
case09 = next(c for c in cases if c['change_ids'] == ['DH02-261125-09'])
assert case09['case_status'] == caseflow.CASE_ACTIVE and case09['pending_receipts']
print('split restores clusters; closed clusters stay closed, untouched receipts stay pending: OK')

# 重复撤桥被拒
try:
    caseflow.withdraw_bridge(snap, state, 'DH02-261125-B1', 'analyst@demo.local', 't')
    raise AssertionError('应拒绝重复撤桥')
except ValueError:
    print('double withdraw blocked: OK')

# 未接单簇提交回执被拒（用全新状态，避免受前面全局接单影响）
fresh = caseflow.initial_state()
try:
    caseflow.add_receipt(snap, fresh, 'DH02-261125-09', 'primary', 'x', 't', '')
    raise AssertionError('应拒绝未接单回执')
except ValueError:
    print('receipt before accept blocked: OK')

# 校验：越线批不能当桥接批；五项读数必须齐全
try:
    caseflow.add_bridge(snap, caseflow.initial_state(), 'DH02-261125-02', mid, '冲洗班长', None, 'a', 't')
    raise AssertionError('应拒绝越线批作桥接')
except ValueError:
    print('primary batch as bridge blocked: OK')

print('ALL DOMAIN TESTS PASSED')
