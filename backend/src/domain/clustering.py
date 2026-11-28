"""同型异常批合查：用拟合组四分位距缩放五项读数，按欧氏距离连通成簇。"""
from dataclasses import dataclass

import numpy as np

from .inputs import FEATURES
from .revisit import BATH_FEATURES, STRIP_FEATURES


# 与既有证据口径一致：槽温、电导的尺度下限沿用回查单，三项检片读数补对应下限。
SCALE_FLOORS = {
    'temp_c': 0.01,
    'conductivity_us_cm': 0.1,
    'base_fog_od': 0.001,
    'mid_density_od': 0.001,
    'density_spread_od': 0.001,
}
CLUSTER_DISTANCE_SETTING = {
    'key': 'cluster_distance',
    'label': '同型批合查欧氏距离阈值',
    'default': 2.0,
    'min': 0.5,
    'max': 8.0,
    'step': 0.1,
}


@dataclass(frozen=True)
class ClusterEdge:
    left_change: str
    right_change: str
    distance: float


@dataclass(frozen=True)
class ClusterGroup:
    cluster_no: int
    change_ids: tuple[str, ...]
    owner: str
    primary_change: str
    primary_strip: str


def cluster_setting(settings):
    key = CLUSTER_DISTANCE_SETTING['key']
    value = settings.get(key, CLUSTER_DISTANCE_SETTING['default'])
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{CLUSTER_DISTANCE_SETTING['label']}须为有限数字")
    value = float(value)
    if not np.isfinite(value) or not CLUSTER_DISTANCE_SETTING['min'] <= value <= CLUSTER_DISTANCE_SETTING['max']:
        raise ValueError(
            f"{CLUSTER_DISTANCE_SETTING['label']}须为 {CLUSTER_DISTANCE_SETTING['min']:g} 至 "
            f"{CLUSTER_DISTANCE_SETTING['max']:g}"
        )
    return value


def fit_scales(reference):
    """拟合组五项读数的四分位距，低于口径下限时取下限。"""
    matrix = np.asarray([[row[key] for key in FEATURES] for row in reference], dtype=float)
    q25, q75 = np.quantile(matrix, [0.25, 0.75], axis=0)
    floors = np.asarray([SCALE_FLOORS[key] for key in FEATURES], dtype=float)
    return np.maximum(q75 - q25, floors)


def scaled_distance(left, right, scales):
    delta = np.asarray([left[key] - right[key] for key in FEATURES], dtype=float) / scales
    return float(np.sqrt(np.sum(delta ** 2)))


def build_clusters(primaries, distance_limit, scales=None, reference=None):
    """以越线批主条为节点，缩放后欧氏距离不超过阈值就连边，连通批归一簇。

    primaries 取回查单主条（批内最高分控制条），按回查顺序传入；
    同型以接单工位为准，只在同一 owner 的批次之间连边。
    """
    if not primaries:
        return [], []
    if scales is None:
        scales = fit_scales(reference)
    edges = []
    for index, left in enumerate(primaries):
        for right in primaries[index + 1:]:
            if left['owner'] != right['owner']:
                continue
            distance = scaled_distance(left, right, scales)
            if distance <= distance_limit + 1e-12:
                edges.append(ClusterEdge(left['change_id'], right['change_id'], distance))

    parent = {row['change_id']: row['change_id'] for row in primaries}

    def find(node):
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(a, b):
        root_a, root_b = find(a), find(b)
        if root_a != root_b:
            parent[root_b] = root_a

    for edge in edges:
        union(edge.left_change, edge.right_change)

    members = {}
    for row in primaries:
        members.setdefault(find(row['change_id']), []).append(row)

    groups = []
    for cluster_no, rows in enumerate(sorted(members.values(), key=lambda items: items[0]['queue_rank']), start=1):
        change_ids = tuple(row['change_id'] for row in rows)
        groups.append(ClusterGroup(
            cluster_no=cluster_no,
            change_ids=change_ids,
            owner=rows[0]['owner'],
            primary_change=rows[0]['change_id'],
            primary_strip=rows[0]['strip_id'],
        ))
    edge_rows = [
        {
            'left_change': edge.left_change,
            'right_change': edge.right_change,
            'distance': round(edge.distance, 6),
            'within_limit': edge.distance <= distance_limit + 1e-12,
        }
        for edge in edges
    ]
    return groups, edge_rows


def cluster_snapshot(reference, scored_rows, revisit_rows, settings):
    """运行计算时冻结的同型合查视图，供后续补撤与回执按同一版归簇。

    scored_rows 为当班带分控制条，按 strip_id 取回主条五项读数。
    """
    distance_limit = cluster_setting(settings)
    scales = fit_scales(reference)
    by_strip = {row['id']: row for row in scored_rows}
    primaries = []
    for row in revisit_rows:
        source = by_strip[row['strip_id']]
        primaries.append({
            'queue_rank': row['queue_rank'],
            'change_id': row['change_id'],
            'strip_id': row['strip_id'],
            'tank_id': row['tank_id'],
            'sampled_at': row['sampled_at'],
            'owner': row['owner'],
            'route': row['route'],
            'priority': row['priority'],
            **{key: source[key] for key in FEATURES},
        })
    groups, edges = build_clusters(primaries, distance_limit, scales=scales)
    return {
        'distance_limit': distance_limit,
        # 冻结全精度尺度，保证补撤重算与运行时归簇严格同版；展示层另行取位。
        'scales': {key: float(value) for key, value in zip(FEATURES, scales)},
        'scales_display': {key: round(float(value), 6) for key, value in zip(FEATURES, scales)},
        'scale_floors': dict(SCALE_FLOORS),
        'features': list(FEATURES),
        'bath_features': list(BATH_FEATURES),
        'strip_features': list(STRIP_FEATURES),
        'primaries': [
            {key: row[key] for key in (
                'queue_rank', 'change_id', 'strip_id', 'tank_id', 'sampled_at', 'owner', 'route', 'priority',
                *FEATURES,
            )}
            for row in primaries
        ],
        'edges': edges,
        'clusters': [
            {
                'cluster_no': group.cluster_no,
                'change_ids': list(group.change_ids),
                'owner': group.owner,
                'primary_change': group.primary_change,
                'primary_strip': group.primary_strip,
            }
            for group in groups
        ],
    }
