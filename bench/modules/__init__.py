"""
bench/modules — Registry of modular test units.

MODULE_REGISTRY maps module name → TestModule subclass.
The FastAPI app syncs this into the test_modules DB table on startup
and exposes GET /modules for the admin benchmark editor.

Usage:
    from bench.modules import MODULE_REGISTRY, get_module

    module_cls = get_module("perf_guidellm")
    params = module_cls.ParamsSchema(concurrency=8)
    result = module_cls().run(endpoint, params, output_dir="/tmp/out")
"""
from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Type

from bench.modules.bfcl_v4 import BFCLV4Module
from bench.modules.base import TestModule  # noqa: F401 (re-exported)
from bench.modules.perf_guidellm import PerfGuidellmModule
from bench.modules.perf_guidellm_sweep import PerfGuidellmSweepModule
from bench.modules.case_truncation import CaseTruncationModule
from bench.modules.opencompass import OpenCompassModule
from bench.modules.replay import ReplayModule
from bench.modules.agentic import AgenticModule
from bench.modules.hallucination import HallucinationModule
from bench.modules.tool_call_success import ToolCallSuccessModule
from bench.modules.functional_acceptance import FunctionalAcceptanceModule

from bench.modules import acceptance_metrics, agentic_metrics, probe_metrics, truncation_metrics
from bench.modules.opencompass_metrics import (
    OPENCOMPASS_DEFINITIONS, describe_opencompass, measure_opencompass,
)
from bench.modules.replay_metrics import REPLAY_DEFINITIONS, describe_replay, measure_replay

from bench.modules.scan_metrics import (
    GUIDE_DEFINITIONS, describe_guidellm, measure_guidellm, plan_bfcl, plan_sweep,
)
from bench.modules import bfcl_metrics

_BENCH = Path(__file__).resolve().parents[1]
_POINT_HELPERS = _BENCH / "modules/point_metrics.py"

AgenticModule.metric_provider = staticmethod(agentic_metrics.describe)
AgenticModule.metric_definitions = agentic_metrics.DEFINITIONS
AgenticModule.measurement_provider = staticmethod(agentic_metrics.measure)
AgenticModule.measurement_sources = (
    _POINT_HELPERS, _BENCH / "tests/d_agentic.py",
    *(_BENCH / "llm-perf-bench" / f for f in ("executor.py", "model_query.py", "llm_benchmark.py")),
)

CaseTruncationModule.metric_provider = staticmethod(truncation_metrics.describe)
CaseTruncationModule.metric_definitions = truncation_metrics.DEFINITIONS
CaseTruncationModule.measurement_provider = staticmethod(truncation_metrics.measure)
CaseTruncationModule.measurement_sources = (_POINT_HELPERS, _BENCH / "tests/functional/long_output.py")

for _module, _describe, _definitions, _measure in (
    (HallucinationModule, probe_metrics.describe_judge, probe_metrics.JUDGE_DEFINITIONS, probe_metrics.measure_judge),
    (ToolCallSuccessModule, probe_metrics.describe_tools, probe_metrics.TOOL_DEFINITIONS, probe_metrics.measure_tools),
):
    _module.metric_provider = staticmethod(_describe)
    _module.metric_definitions = _definitions
    _module.measurement_provider = staticmethod(_measure)
    _module.measurement_sources = (_POINT_HELPERS, _BENCH / "tests/functional/fixed_request_probe.py")

FunctionalAcceptanceModule.metric_provider = staticmethod(acceptance_metrics.describe)
FunctionalAcceptanceModule.metric_definitions = acceptance_metrics.DEFINITIONS
FunctionalAcceptanceModule.measurement_provider = staticmethod(acceptance_metrics.measure)
FunctionalAcceptanceModule.measurement_sources = (
    _POINT_HELPERS, _BENCH / "tests/functional/functional_acceptance.py",
)

OpenCompassModule.metric_provider = staticmethod(describe_opencompass)
OpenCompassModule.metric_definitions = OPENCOMPASS_DEFINITIONS
OpenCompassModule.measurement_provider = staticmethod(measure_opencompass)
OpenCompassModule.measurement_sources = (
    Path(__file__).resolve().parents[1] / "tests/functional/opencompass.py",
)
# The GPQA grading change also affects native runs with no measurement producer.
OpenCompassModule.legacy_execution_sources = staticmethod(
    lambda params: OpenCompassModule.measurement_sources
    if "gpqa_diamond" in params.get("selected_benchmarks", ()) else ()
)

for _module in (PerfGuidellmModule, PerfGuidellmSweepModule):
    _module.metric_namespace = "guidellm"
    _module.metric_provider = staticmethod(describe_guidellm)
    _module.metric_definitions = GUIDE_DEFINITIONS
    _module.measurement_provider = staticmethod(measure_guidellm)
    _module.measurement_sources = (
        _BENCH / "tests/b_realworld.py", _BENCH / "tests/base.py",
        _BENCH.parent / "utils/bench_config.py", _BENCH.parent / "utils/guidellm_args.py",
    )

# Sweep shares the fixed-load runner and executes auto probes in a child process.
PerfGuidellmSweepModule.measurement_sources += (
    _BENCH / "modules/perf_guidellm.py", _BENCH / "probe_runner.py",
)
PerfGuidellmSweepModule.point_plan = staticmethod(plan_sweep)
BFCLV4Module.point_plan = staticmethod(plan_bfcl)
BFCLV4Module.metric_namespace = "bfcl"
BFCLV4Module.metric_provider = staticmethod(bfcl_metrics.describe)
BFCLV4Module.metric_definitions = bfcl_metrics.DEFINITIONS
BFCLV4Module.measurement_provider = staticmethod(bfcl_metrics.measure)
BFCLV4Module.sealed_producer = staticmethod(bfcl_metrics.producer)

ReplayModule.metric_provider = staticmethod(describe_replay)
ReplayModule.metric_definitions = REPLAY_DEFINITIONS
ReplayModule.measurement_provider = staticmethod(measure_replay)
ReplayModule.measurement_sources = (
    _POINT_HELPERS, _BENCH / "tests/functional/replay.py",
    # Replay's judge shares the streaming and JSON response reader.
    _BENCH / "tests/functional/fixed_request_probe.py",
)

MODULE_REGISTRY: Dict[str, Type[TestModule]] = {
    BFCLV4Module.name: BFCLV4Module,
    PerfGuidellmModule.name:      PerfGuidellmModule,
    PerfGuidellmSweepModule.name: PerfGuidellmSweepModule,
    CaseTruncationModule.name: CaseTruncationModule,
    OpenCompassModule.name:    OpenCompassModule,
    ReplayModule.name:  ReplayModule,
    AgenticModule.name:        AgenticModule,
    HallucinationModule.name:        HallucinationModule,
    ToolCallSuccessModule.name:      ToolCallSuccessModule,
    FunctionalAcceptanceModule.name: FunctionalAcceptanceModule,
}


def get_module(name: str) -> Type[TestModule]:
    """Return a TestModule class by registry name. Raises KeyError if unknown."""
    if name not in MODULE_REGISTRY:
        raise KeyError(f"Unknown module {name!r}. Available: {list(MODULE_REGISTRY)}")
    return MODULE_REGISTRY[name]


def list_modules() -> List[dict]:
    """Return a list of module descriptor dicts (for GET /modules API)."""
    return [cls.descriptor() for cls in MODULE_REGISTRY.values()]
