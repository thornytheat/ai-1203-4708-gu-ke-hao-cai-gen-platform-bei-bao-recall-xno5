"""M3 器械托盘兼容图谱召回的数据契约定义。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CompatGraphCacheView:
    """绑定停售快照哈希与图谱配置摘要的兼容邻接表视图。"""

    cache_key: str
    ban_snapshot_hash: str
    graph_config_digest: str
    active_node_count: int
    pruned_banned_skus: tuple[str, ...]
    adjacency: dict[str, tuple[tuple[str, float], ...]]
    from_cache: bool

    def to_summary(self) -> dict[str, Any]:
        return {
            "cache_key": self.cache_key,
            "ban_snapshot_hash": self.ban_snapshot_hash,
            "graph_config_digest": self.graph_config_digest,
            "active_node_count": self.active_node_count,
            "pruned_banned_skus": list(self.pruned_banned_skus),
            "from_cache": self.from_cache,
        }


@dataclass(frozen=True)
class CompatRecallCandidate:
    """沿器械托盘兼容图扩散召回的配套组件条目。"""

    sku_code: str
    license_no: str
    tray_group: str
    hop_distance: int
    affinity_score: float
    compat_path: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_code": self.sku_code,
            "license_no": self.license_no,
            "tray_group": self.tray_group,
            "hop_distance": self.hop_distance,
            "affinity_score": round(self.affinity_score, 6),
            "compat_path": list(self.compat_path),
        }


@dataclass(frozen=True)
class CompatRecallResponse:
    """单条手术申请单的托盘图谱兼容召回响应。"""

    order_id: str
    status: str
    empty_reason: str
    cache_key: str
    from_cache: bool
    pruned_banned_skus: tuple[str, ...]
    candidates: tuple[CompatRecallCandidate, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "status": self.status,
            "empty_reason": self.empty_reason,
            "cache_key": self.cache_key,
            "from_cache": self.from_cache,
            "pruned_banned_skus": list(self.pruned_banned_skus),
            "hit_count": len(self.candidates),
            "candidates": [item.to_dict() for item in self.candidates],
        }
