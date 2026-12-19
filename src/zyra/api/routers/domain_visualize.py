# SPDX-License-Identifier: Apache-2.0
"""Domain API: Visualize.

Exposes ``POST /visualize`` for visualization tools using the domain envelope.
Enforces an optional body-size cap (``ZYRA_DOMAIN_MAX_BODY_BYTES``) and logs
structured call information.
"""

from __future__ import annotations

from typing import Annotated, Union

from fastapi import APIRouter, BackgroundTasks, Body, Request
from pydantic import ValidationError

from zyra.api.models.cli_request import CLIRunRequest
from zyra.api.models.domain_api import (
    DomainRunResponse,
    VisualizeAnimateRun,
    VisualizeComposeVideoRun,
    VisualizeContourRun,
    VisualizeHeatmapRun,
    VisualizeInteractiveRun,
    VisualizeTimeSeriesRun,
    VisualizeVectorRun,
    VisualizeVolumeAtlasRun,
)
from zyra.api.routers.cli import get_cli_matrix, run_cli_endpoint
from zyra.api.schemas.domain_args import normalize_and_validate
from zyra.api.utils.assets import infer_assets
from zyra.api.utils.errors import domain_error_response
from zyra.api.utils.obs import log_domain_call
from zyra.utils.env import env_int

router = APIRouter(tags=["visualize"], prefix="")


VisualizeRequest = Annotated[
    Union[
        VisualizeHeatmapRun,
        VisualizeContourRun,
        VisualizeAnimateRun,
        VisualizeTimeSeriesRun,
        VisualizeVectorRun,
        VisualizeComposeVideoRun,
        VisualizeInteractiveRun,
        VisualizeVolumeAtlasRun,
    ],
    Body(discriminator="tool"),
]


@router.post("/visualize", response_model=DomainRunResponse)
def visualize_run(
    req: VisualizeRequest, bg: BackgroundTasks, request: Request
) -> DomainRunResponse:
    """Run a visualize-domain tool and return a standardized response."""
    try:
        max_bytes = int(env_int("DOMAIN_MAX_BODY_BYTES", 0))
    except Exception:
        max_bytes = 0
    if max_bytes:
        try:
            cl = int(request.headers.get("content-length") or 0)
        except Exception:
            cl = 0
        if cl and cl > max_bytes:
            return domain_error_response(
                status_code=413,
                err_type="request_too_large",
                message=f"Request too large: {cl} bytes (limit {max_bytes})",
                details={"content_length": cl, "limit": max_bytes},
            )
    matrix = get_cli_matrix()
    stage = "visualize"
    allowed = set(matrix.get(stage, {}).get("commands", []) or [])
    if req.tool not in allowed:
        return domain_error_response(
            status_code=400,
            err_type="validation_error",
            message="Invalid tool for visualize domain",
            details={"allowed": sorted(list(allowed))},
        )

    if req.options and req.options.sync is not None:
        mode = "sync" if req.options.sync else "async"
    else:
        mode = (req.options.mode if req.options else None) or "sync"
    try:
        raw_args = req.args
        if hasattr(raw_args, "model_dump"):
            raw_args = raw_args.model_dump(exclude_none=True)  # type: ignore[attr-defined]
        args = normalize_and_validate(stage, req.tool, raw_args)
    except ValidationError as ve:
        return domain_error_response(
            status_code=400,
            err_type="validation_error",
            message="Invalid arguments",
            details={"errors": ve.errors()},
        )
    import time as _time

    _t0 = _time.time()
    resp = run_cli_endpoint(
        CLIRunRequest(stage=stage, command=req.tool, args=args, mode=mode), bg
    )
    if getattr(resp, "job_id", None):
        return DomainRunResponse(
            status="accepted",
            job_id=resp.job_id,
            poll=f"/jobs/{resp.job_id}",
            download=f"/jobs/{resp.job_id}/download",
            manifest=f"/jobs/{resp.job_id}/manifest",
        )
    ok = resp.exit_code == 0
    assets = []
    try:
        assets = infer_assets(stage, req.tool, args)
    except Exception:
        assets = []
    res = DomainRunResponse(
        status="ok" if ok else "error",
        result={"argv": getattr(resp, "argv", None)},
        assets=assets or None,
        logs=[
            *(
                [{"stream": "stdout", "text": resp.stdout}]
                if getattr(resp, "stdout", None)
                else []
            ),
            *(
                [{"stream": "stderr", "text": resp.stderr}]
                if getattr(resp, "stderr", None)
                else []
            ),
        ],
        stdout=getattr(resp, "stdout", None),
        stderr=getattr(resp, "stderr", None),
        exit_code=getattr(resp, "exit_code", None),
        error=(
            {
                "type": "execution_error",
                "message": (resp.stderr or "Command failed"),
                "details": {"exit_code": resp.exit_code},
            }
            if not ok
            else None
        ),
    )
    from contextlib import suppress

    with suppress(Exception):
        log_domain_call(
            stage,
            req.tool,
            args,
            getattr(resp, "job_id", None),
            getattr(resp, "exit_code", None),
            _t0,
        )
    return res


# Alias for render (same handler; canonical stage remains 'visualize')
@router.post("/render", response_model=DomainRunResponse)
def render_run(
    req: VisualizeRequest, bg: BackgroundTasks, request: Request
) -> DomainRunResponse:  # noqa: D401
    """Alias of /visualize for render terminology."""
    return visualize_run(req, bg, request)
