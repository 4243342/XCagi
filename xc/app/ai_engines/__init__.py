"""
AI 引擎层

提供各种 AI 模型的推理服务，包括：
- BERT 意图分类
- DeepSeek 意图识别
- RASA NLU
- 蒸馏模型
- 模型训练器
"""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.ai_engines.bert import BertIntentClassifier

__all__ = [
    "BertIntentClassifier",
]


def __getattr__(name: str) -> Any:
    # Importing another engine in a tool worker must not initialize the tensor runtime.
    if name == "BertIntentClassifier":
        from app.ai_engines.bert import BertIntentClassifier

        return BertIntentClassifier
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
