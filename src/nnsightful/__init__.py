"""nnsightful: a higher-level extension of NNsight for mechanistic interpretability."""

from nnsightful.tools._base import Tool
from nnsightful.tools._utils import IndexSpec, resolve_indices
from nnsightful.tools.activation_patching import activation_patching
from nnsightful.tools.execution import (
    AsyncToolBackend,
    ExecMode,
    NonBlockingToolBackend,
)
from nnsightful.tools.generate import generate
from nnsightful.tools.j_lens import j_lens
from nnsightful.tools.logit_lens import logit_lens
from nnsightful.tools.looped import LoopedTransformer
from nnsightful.types import (
    ActivationPatchingData,
    GenerationData,
    JLensData,
    JLensMeta,
    LogitLensData,
    LogitLensMeta,
    ToolChoice,
    ToolData,
    ToolOption,
)
from nnsightful.viz import (
    display_activation_patching,
    display_heatmap_table,
    display_j_lens,
    display_line_plot,
    display_logit_lens,
)

from nnsight import ndif

ndif.register('nnsightful')

__all__ = [
    "activation_patching",
    "generate",
    "j_lens",
    "logit_lens",
    "LoopedTransformer",
    "Tool",
    "ExecMode",
    "NonBlockingToolBackend",
    "AsyncToolBackend",
    "ToolData",
    "ToolOption",
    "ToolChoice",
    "IndexSpec",
    "resolve_indices",
    "ActivationPatchingData",
    "GenerationData",
    "JLensData",
    "JLensMeta",
    "LogitLensData",
    "LogitLensMeta",
    "display_activation_patching",
    "display_heatmap_table",
    "display_j_lens",
    "display_line_plot",
    "display_logit_lens",
]
