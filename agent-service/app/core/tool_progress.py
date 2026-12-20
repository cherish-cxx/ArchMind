"""一批规划只判定一次进展，避免同批多个重复调用耗尽全部调整机会。"""
from dataclasses import dataclass, field

from app.models.context import ToolCall


@dataclass
class BatchProgress:
    consecutive: int = 0
    stalled_batches: int = 0
    stop_candidates: int = 0
    resumed_after_candidate: int = 0
    _advanced: bool = False
    _corrections: set[tuple[str, str]] = field(default_factory=set)

    def observe(self, kind: str, call: ToolCall, content: str) -> None:
        # 新查询即使得到了否定答复也允许调整。相同失败再出现时策略会返回 suppressed。
        if kind in ("success", "business", "transport", "contract", "moved"):
            self._advanced = True
        elif kind == "invalid":
            correction = (call.name, content)
            if correction not in self._corrections:
                self._corrections.add(correction)
                self._advanced = True

    def finish_batch(self, *, terminal: bool = False) -> int:
        if self._advanced:
            # 观察模式下，越过拟收尾点后仍取得进展的批次值得复核。
            if self.consecutive >= 3:
                self.resumed_after_candidate += 1
            self.consecutive = 0
        elif not terminal:
            self.stalled_batches += 1
            self.consecutive += 1
            if self.consecutive == 3:
                self.stop_candidates += 1
        self._advanced = False
        return self.consecutive
