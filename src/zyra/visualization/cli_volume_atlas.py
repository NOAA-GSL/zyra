# SPDX-License-Identifier: Apache-2.0
"""CLI handler for ``visualize volume-atlas``.

Thin on purpose: the work, and every rule it enforces, lives in
``volume_atlas`` so the API and any caller share one implementation.
This maps the namespace onto ``VolumeAtlasOptions`` and keeps the
handlers' contract: input, validation and file errors are a logged
message and exit code 2, not a traceback.
"""

from __future__ import annotations

import json
import logging
import os

from zyra.utils.cli_helpers import configure_logging_from_env


def handle_volume_atlas(ns) -> int:
    """Handle ``visualize volume-atlas``."""
    try:
        return _handle_impl(ns)
    except (ValueError, OSError) as exc:
        # OSError: an unreadable input, an unwritable output directory.
        # Both are the caller's to fix, like a bad flag.
        logging.error(str(exc))
        return 2


def _handle_impl(ns) -> int:
    if getattr(ns, "verbose", False):
        os.environ["ZYRA_VERBOSITY"] = "debug"
    elif getattr(ns, "quiet", False):
        os.environ["ZYRA_VERBOSITY"] = "quiet"
    if getattr(ns, "trace", False):
        os.environ["ZYRA_SHELL_TRACE"] = "1"
    configure_logging_from_env()

    from zyra.visualization.volume_atlas import (
        DEFAULT_FRAME,
        DEFAULT_HEIGHTS_M,
        MIN_TILE_GUTTER,
        VolumeAtlasOptions,
        build_volume_atlas,
    )

    for flag in ("inputs", "output_dir", "layout_file", "var"):
        if not getattr(ns, flag, None):
            raise ValueError(f"--{flag.replace('_', '-')} is required")
    if getattr(ns, "vmin", None) is None or getattr(ns, "vmax", None) is None:
        # Never autoscaled: the codes would mean something different in
        # every timestep, and in every level.
        raise ValueError("--vmin and --vmax are required")

    palette = None
    if getattr(ns, "cmap_file", None):
        from zyra.visualization.cli_utils import load_palette_spec

        palette = load_palette_spec(ns.cmap_file)

    def opt(name: str, default):
        # `is None`, not truthiness: an explicit 0 is a value the core
        # refuses with a reason, not one to replace with the default.
        value = getattr(ns, name, None)
        return default if value is None else value

    opts = VolumeAtlasOptions(
        inputs=[str(x) for x in ns.inputs],
        output_dir=ns.output_dir,
        layout_file=ns.layout_file,
        var=ns.var,
        vmin=float(ns.vmin),
        vmax=float(ns.vmax),
        output_names=getattr(ns, "output_names", None),
        color_scale_file=getattr(ns, "color_scale_file", None),
        height_var=opt("height_var", "HGT"),
        surface_height=opt("surface_height", "HGT:surface"),
        near_surface=getattr(ns, "near_surface", None),
        level_type=getattr(ns, "level_type", None),
        heights=list(opt("heights", DEFAULT_HEIGHTS_M)),
        scale_factor=float(opt("scale_factor", 1.0)),
        units=getattr(ns, "units", None),
        palette=palette,
        extent=getattr(ns, "extent", None),
        frame=opt("frame", DEFAULT_FRAME),
        gutter=int(opt("gutter", MIN_TILE_GUTTER)),
        frames_per_step=getattr(ns, "frames_per_step", None),
        grid=getattr(ns, "grid", None),
        extinction=getattr(ns, "extinction", None),
        default_exaggeration=getattr(ns, "default_exaggeration", None),
        unsigned=bool(getattr(ns, "unsigned", False)),
    )
    summary = build_volume_atlas(opts)
    try:
        print(json.dumps(summary))
    except Exception:
        pass
    return 0
