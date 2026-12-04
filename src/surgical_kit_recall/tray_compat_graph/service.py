"""M3 器械托盘兼容组件图谱召回服务：DAG 环检测与版本/配置摘要自动缓存失效。"""

from __future__ import annotations

from collections import deque
from typing import Any, Iterable, Mapping, Sequence

from surgical_kit_recall.license_ban_enforcer import LicenseBanEnforcer, LicenseBanSnapshot
from surgical_kit_recall.surgery_order_intake import SurgicalOrder
from surgical_kit_recall.tray_compat_graph.schemas import (
    CompatGraphCacheView,
    CompatRecallCandidate,
    CompatRecallResponse,
)
from surgical_kit_recall.vault_storage import canonical_sha256

CODE_REV_TAG = "compat-graph-v1"


def validate_stage_dag(stage_deps: Mapping[str, Iterable[str]]) -> list[str]:
    """采用 Kahn 入度剥离算法校验多阶段图谱构建流水线无环，存在环依赖立即报错。"""
    nodes = set(stage_deps.keys())
    for deps in stage_deps.values():
        nodes.update(deps)

    indegree: dict[str, int] = {node: 0 for node in nodes}
    downstream: dict[str, list[str]] = {node: [] for node in nodes}

    for stage, deps in stage_deps.items():
        for dep in deps:
            downstream[dep].append(stage)
            indegree[stage] += 1

    ready = deque(sorted(node for node, deg in indegree.items() if deg == 0))
    topo_order: list[str] = []
    while ready:
        current = ready.popleft()
        topo_order.append(current)
        for nxt in sorted(downstream[current]):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                ready.append(nxt)

    if len(topo_order) != len(nodes):
        stuck = sorted(node for node, deg in indegree.items() if deg > 0)
        raise ValueError(f"STAGE_DAG_CYCLE_DETECTED:{','.join(stuck)}")
    return topo_order


def compute_graph_cache_key(
    catalog_digest: str,
    ban_snapshot_hash: str,
    surgery_date: str,
    graph_cfg: Mapping[str, Any],
) -> tuple[str, str]:
    """基于代码版本、目录摘要、停售快照哈希、手术日与图谱超参生成缓存失效键。"""
    relevant_cfg = {
        "compat_max_hops": int(graph_cfg.get("compat_max_hops", 2)),
        "compat_hop_decay": float(graph_cfg.get("compat_hop_decay", 0.72)),
        "same_tray_bonus": float(graph_cfg.get("same_tray_bonus", 0.15)),
    }
    cfg_digest = canonical_sha256(relevant_cfg)[:16]
    cache_key = (
        f"{CODE_REV_TAG}|cat:{catalog_digest}|ban:{ban_snapshot_hash}"
        f"|dt:{surgery_date}|cfg:{cfg_digest}"
    )
    return cache_key, cfg_digest


class TrayCompatGraphService:
    """构建受停售快照裁剪的器械托盘兼容图谱，配置或停售版本变更时自动淘汰陈旧缓存。"""

    PIPELINE_STAGES: dict[str, tuple[str, ...]] = {
        "load_catalog_nodes": (),
        "apply_ban_pruning": ("load_catalog_nodes",),
        "build_compat_edges": ("apply_ban_pruning",),
        "materialize_graph_view": ("build_compat_edges",),
    }

    def __init__(
        self,
        catalog_items: Sequence[Mapping[str, Any]],
        ban_enforcer: LicenseBanEnforcer,
    ) -> None:
        self._catalog_list = [dict(item) for item in catalog_items]
        self._catalog_by_sku = {str(item["sku_code"]).strip(): dict(item) for item in catalog_items}
        self._catalog_digest = canonical_sha256(
            sorted(self._catalog_list, key=lambda rec: str(rec["sku_code"]))
        )[:16]
        self._ban_enforcer = ban_enforcer
        self._cache: dict[str, CompatGraphCacheView] = {}
        self._build_count = 0

    @property
    def build_count(self) -> int:
        """累计真实重建图谱缓存视图的次数。"""
        return self._build_count

    def invalidate_all(self) -> int:
        """手动清空全部图谱缓存。"""
        removed = len(self._cache)
        self._cache.clear()
        return removed

    def acquire_graph_view(
        self,
        ban_snapshot: LicenseBanSnapshot,
        surgery_date: str,
        graph_cfg: Mapping[str, Any],
    ) -> CompatGraphCacheView:
        """获取或重建当前停售快照与配置下的兼容图谱视图，上游变动自动失效旧缓存。"""
        validate_stage_dag(self.PIPELINE_STAGES)
        cache_key, cfg_digest = compute_graph_cache_key(
            catalog_digest=self._catalog_digest,
            ban_snapshot_hash=ban_snapshot.snapshot_hash,
            surgery_date=surgery_date,
            graph_cfg=graph_cfg,
        )
        cached = self._cache.get(cache_key)
        if cached is not None:
            return CompatGraphCacheView(
                cache_key=cached.cache_key,
                ban_snapshot_hash=cached.ban_snapshot_hash,
                graph_config_digest=cached.graph_config_digest,
                active_node_count=cached.active_node_count,
                pruned_banned_skus=cached.pruned_banned_skus,
                adjacency=cached.adjacency,
                from_cache=True,
            )

        # 仅保留当前有效配置对应的视图，主动淘汰同手术日的陈旧停售/超参缓存
        stale_keys = [key for key in self._cache if f"|dt:{surgery_date}|" in key and key != cache_key]
        for stale in stale_keys:
            self._cache.pop(stale, None)

        blocked = self._ban_enforcer.blocked_sku_set(ban_snapshot, self._catalog_list, surgery_date)
        same_tray_bonus = float(graph_cfg.get("same_tray_bonus", 0.15))
        adjacency: dict[str, tuple[tuple[str, float], ...]] = {}

        for sku_code, item in sorted(self._catalog_by_sku.items()):
            if sku_code in blocked:
                continue
            src_tray = str(item.get("tray_group") or "")
            edges: list[tuple[str, float]] = []
            for neighbor_raw in item.get("compat_skus", ()):
                neighbor = str(neighbor_raw).strip()
                if neighbor == sku_code or neighbor in blocked or neighbor not in self._catalog_by_sku:
                    continue
                dst_tray = str(self._catalog_by_sku[neighbor].get("tray_group") or "")
                weight = 0.85 + (same_tray_bonus if dst_tray and dst_tray == src_tray else 0.0)
                edges.append((neighbor, min(1.0, weight)))
            edges.sort(key=lambda pair: (-pair[1], pair[0]))
            adjacency[sku_code] = tuple(edges)

        built = CompatGraphCacheView(
            cache_key=cache_key,
            ban_snapshot_hash=ban_snapshot.snapshot_hash,
            graph_config_digest=cfg_digest,
            active_node_count=len(adjacency),
            pruned_banned_skus=tuple(sorted(blocked)),
            adjacency=adjacency,
            from_cache=False,
        )
        self._cache[cache_key] = built
        self._build_count += 1
        return built

    def recall_compatible(
        self,
        order: SurgicalOrder,
        ban_snapshot: LicenseBanSnapshot,
        graph_cfg: Mapping[str, Any],
        top_k: int = 12,
    ) -> CompatRecallResponse:
        """从申请单指定主件 SKU 出发，在已裁剪禁售节点的兼容图上执行有界跳数扩散召回。"""
        view = self.acquire_graph_view(ban_snapshot, order.surgery_date, graph_cfg)
        seed_sku = order.requested_sku

        if seed_sku in view.pruned_banned_skus:
            return CompatRecallResponse(
                order_id=order.order_id,
                status="EMPTY_RECALL",
                empty_reason=f"SEED_SKU_BLOCKED:{seed_sku}",
                cache_key=view.cache_key,
                from_cache=view.from_cache,
                pruned_banned_skus=view.pruned_banned_skus,
                candidates=(),
            )

        if seed_sku not in view.adjacency:
            return CompatRecallResponse(
                order_id=order.order_id,
                status="EMPTY_RECALL",
                empty_reason=f"SEED_SKU_NOT_IN_GRAPH:{seed_sku}",
                cache_key=view.cache_key,
                from_cache=view.from_cache,
                pruned_banned_skus=view.pruned_banned_skus,
                candidates=(),
            )

        max_hops = max(1, int(graph_cfg.get("compat_max_hops", 2)))
        decay = max(0.1, min(0.99, float(graph_cfg.get("compat_hop_decay", 0.72))))

        best_score: dict[str, tuple[float, int, tuple[str, ...]]] = {
            seed_sku: (1.0, 0, (seed_sku,))
        }
        frontier: deque[tuple[str, int, float, tuple[str, ...]]] = deque([(seed_sku, 0, 1.0, (seed_sku,))])

        while frontier:
            node, hops, score, path = frontier.popleft()
            if hops >= max_hops:
                continue
            for neighbor, edge_w in view.adjacency.get(node, ()):
                next_score = score * edge_w * decay
                next_hops = hops + 1
                prev = best_score.get(neighbor)
                if prev is None or next_score > prev[0]:
                    next_path = path + (neighbor,)
                    best_score[neighbor] = (next_score, next_hops, next_path)
                    frontier.append((neighbor, next_hops, next_score, next_path))

        results: list[CompatRecallCandidate] = []
        for sku_code, (affinity, hops, path) in best_score.items():
            meta = self._catalog_by_sku[sku_code]
            results.append(
                CompatRecallCandidate(
                    sku_code=sku_code,
                    license_no=str(meta["license_no"]),
                    tray_group=str(meta.get("tray_group") or ""),
                    hop_distance=hops,
                    affinity_score=affinity,
                    compat_path=path,
                )
            )

        results.sort(key=lambda item: (-item.affinity_score, item.hop_distance, item.sku_code))
        return CompatRecallResponse(
            order_id=order.order_id,
            status="OK",
            empty_reason="",
            cache_key=view.cache_key,
            from_cache=view.from_cache,
            pruned_banned_skus=view.pruned_banned_skus,
            candidates=tuple(results[: max(1, int(top_k))]),
        )
