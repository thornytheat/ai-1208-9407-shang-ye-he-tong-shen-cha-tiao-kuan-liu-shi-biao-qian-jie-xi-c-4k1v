"""Streaming commercial contract clause markup parser and liability clash isolator."""

from .runtime import ContractReviewPipeline, PipelineConfig

__version__ = "0.1.0"

__all__ = [
    "ContractReviewPipeline",
    "PipelineConfig",
    "__version__",
]
