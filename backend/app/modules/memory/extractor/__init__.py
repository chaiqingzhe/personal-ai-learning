"""记忆抽取层（阶段 3B）：确定性规则抽取，只产出待用户确认的候选。"""

from __future__ import annotations

from .rules import ExtractedCandidate, RuleBasedExtractor

__all__ = ["ExtractedCandidate", "RuleBasedExtractor"]
