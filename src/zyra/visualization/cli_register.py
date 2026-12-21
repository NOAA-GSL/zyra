# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from typing import Any

# Import only lightweight CLI handler modules. Heavy managers are imported lazily
# within each handler, minimizing startup cost.
from .cli_animate import handle_animate
from .cli_compose_video import handle_compose_video
from .cli_contour import handle_contour
from .cli_heatmap import handle_heatmap
from .cli_interactive import handle_interactive
from .cli_sos import register_sos_cli
from .cli_timeseries import handle_timeseries
from .cli_vector import handle_vector
from .cli_volume_atlas import handle_volume_atlas

# Figure-canvas defaults for `visualize heatmap`. Named because the
# data-encoded path has to tell "the caller asked for this size" from
# "argparse supplied it", and comparing against a literal here and a
# literal there is how those two drift apart.
HEATMAP_DEFAULT_WIDTH = 1024
HEATMAP_DEFAULT_HEIGHT = 512
HEATMAP_DEFAULT_DPI = 96


def register_cli(subparsers: Any) -> None:
    """Register visualization subcommands using lightweight CLI modules.

    This avoids importing the visualization package root (which pulls heavy
    plotting stacks) unless commands are actually invoked.
    """

    # heatmap
    p_hm = subparsers.add_parser("heatmap", help="Visualization: render 2D heatmap")
    # Not required=True: batch rendering supplies --inputs/--output-dir
    # instead, and an argparse-level requirement made that documented
    # mode unreachable. The handler requires at least one of the two
    # forms; when both are given, --inputs wins and --input is ignored.
    # (contour already declares --input the same way.)
    p_hm.add_argument("--input", help="Path to .nc/.nc4, .npy, or .tif/.tiff input")
    p_hm.add_argument("--var", help="Variable name for NetCDF inputs")
    p_hm.add_argument(
        "--band",
        type=int,
        default=1,
        help="Band to read for GeoTIFF (.tif/.tiff) inputs (1-based; nodata renders transparent)",
    )
    p_hm.add_argument(
        "--basemap",
        help="Basemap (path, bare image name, or pkg:ref)",
    )
    # extent flags use action="extend" with default=None: the Domain API
    # runner expands list args as repeated flags (--extent w --extent e ...)
    # which nargs=4 cannot parse, and argparse's extend action appends to
    # a list default. Handlers apply the full-globe default and validate
    # length via cli_utils.resolve_extent.
    p_hm.add_argument(
        "--extent",
        nargs="+",
        type=float,
        action="extend",
        default=None,
        help="west east south north (default: -180 180 -90 90) (note: `process reproject --dst-bounds` uses west south east north)",
    )
    p_hm.add_argument(
        "--output",
        help="Output PNG path (required when using --input; for --inputs use --output-dir)",
    )
    # action="extend" on --inputs so both arg-expansion styles work:
    # the pipeline runner emits `--inputs a b c` while the Domain API
    # executor emits repeated `--inputs a --inputs b`. Plain nargs="+"
    # keeps only the last of those, silently dropping every earlier
    # input. Same reason --bounds/--extent use it.
    p_hm.add_argument(
        "--inputs",
        nargs="+",
        action="extend",
        help="Multiple input paths for batch rendering",
    )
    p_hm.add_argument(
        "--output-dir",
        dest="output_dir",
        help="Directory to write outputs for --inputs",
    )
    p_hm.add_argument(
        "--output-names",
        dest="output_names",
        nargs="+",
        action="extend",
        help=(
            "Destination filenames for --inputs, one per input, in order "
            "(default: the source stem + .png)"
        ),
    )
    p_hm.add_argument("--width", type=int, default=HEATMAP_DEFAULT_WIDTH)
    p_hm.add_argument("--height", type=int, default=HEATMAP_DEFAULT_HEIGHT)
    p_hm.add_argument("--dpi", type=int, default=HEATMAP_DEFAULT_DPI)
    hm_cmap = p_hm.add_mutually_exclusive_group()
    hm_cmap.add_argument("--cmap", default="YlOrBr")
    hm_cmap.add_argument(
        "--cmap-file",
        dest="cmap_file",
        help=(
            "Palette JSON (classified bands or continuous spec); "
            "path, '-', or an http(s)/s3 URL"
        ),
    )
    p_hm.add_argument(
        "--legend-file",
        dest="legend_file",
        help="Write a standalone colorbar legend image (transparent background)",
    )
    p_hm.add_argument(
        "--legend-orientation",
        dest="legend_orientation",
        choices=["horizontal", "vertical"],
        default="horizontal",
        help="Orientation for --legend-file",
    )
    p_hm.add_argument(
        "--vmin",
        type=float,
        help="Fixed minimum data value for color scaling (use across frame sequences to avoid flicker)",
    )
    p_hm.add_argument(
        "--vmax",
        type=float,
        help="Fixed maximum data value for color scaling (use across frame sequences to avoid flicker)",
    )
    p_hm.add_argument(
        "--data-encoded",
        dest="data_encoded",
        action="store_true",
        help=(
            "Write value-exact 8-bit grayscale instead of a picture: luma "
            "is the value normalised against --vmin/--vmax, and a palette "
            "sidecar colours it at display time. Requires --vmin/--vmax; "
            "never autoscales per frame. Bypasses the basemap and the "
            "figure pipeline entirely"
        ),
    )
    p_hm.add_argument(
        "--color-scale-file",
        dest="color_scale_file",
        help=(
            "Write the palette + scale sidecar JSON for --data-encoded "
            "(stops, vmin, vmax, units, transparentRange, dataMinLuma)"
        ),
    )
    p_hm.add_argument(
        "--data-min-luma",
        dest="data_min_luma",
        type=int,
        default=None,
        help=(
            "With --data-encoded, keep the codes below N for missing data "
            "(NaN, masked, GeoTIFF nodata) and map --vmin..--vmax onto N..255, "
            "so a reader can tell 'no data here' from the bottom of the scale. "
            "The sidecar declares it as dataMinLuma. 1 is enough; 0, like "
            "leaving it out, reserves nothing and missing data shares code 0 "
            "with --vmin"
        ),
    )
    p_hm.add_argument("--colorbar", action="store_true")
    p_hm.add_argument("--label")
    p_hm.add_argument("--units")
    p_hm.add_argument(
        "--features", help="Comma-separated features: coastline,borders,gridlines"
    )
    p_hm.add_argument(
        "--xarray-engine",
        dest="xarray_engine",
        help="xarray engine for NetCDF inputs (e.g., netcdf4, h5netcdf, scipy)",
    )
    p_hm.add_argument(
        "--map-type",
        choices=["image", "tile"],
        default="image",
        help="Basemap type: image (default) or tile",
    )
    p_hm.add_argument(
        "--tile-source",
        help="Contextily tile source name or URL (when --map-type=tile)",
    )
    p_hm.add_argument(
        "--tile-zoom",
        dest="tile_zoom",
        type=int,
        default=3,
        help="Tile source zoom level",
    )
    p_hm.add_argument("--timestamp", help="Overlay timestamp string")
    p_hm.add_argument("--crs", help="Force input CRS (e.g., EPSG:3857)")
    p_hm.add_argument(
        "--reproject",
        action="store_true",
        help="Attempt reprojection to EPSG:4326 (limited support)",
    )
    p_hm.add_argument(
        "--timestamp-loc",
        dest="timestamp_loc",
        choices=["upper_left", "upper_right", "lower_left", "lower_right"],
        default="lower_right",
        help="Timestamp placement (axes-relative)",
    )
    p_hm.add_argument("--no-coastline", action="store_true")
    p_hm.add_argument("--no-borders", action="store_true")
    p_hm.add_argument("--no-gridlines", action="store_true")
    # Logging and trace controls
    p_hm.add_argument(
        "--verbose", action="store_true", help="Verbose logging for this command"
    )
    p_hm.add_argument(
        "--quiet", action="store_true", help="Quiet logging for this command"
    )
    p_hm.add_argument(
        "--trace",
        action="store_true",
        help="Shell-style trace of key steps and external commands",
    )
    p_hm.set_defaults(func=handle_heatmap)

    # contour
    p_ct = subparsers.add_parser(
        "contour", help="Visualization: render contour/filled contours"
    )
    p_ct.add_argument("--input", help="Path to .nc/.nc4, .npy, or .tif/.tiff input")
    p_ct.add_argument(
        "--inputs",
        nargs="+",
        action="extend",
        help="Multiple inputs for batch rendering",
    )
    p_ct.add_argument(
        "--output-dir",
        dest="output_dir",
        help="Directory to write outputs for --inputs",
    )
    p_ct.add_argument(
        "--output-names",
        dest="output_names",
        nargs="+",
        action="extend",
        help=(
            "Destination filenames for --inputs, one per input, in order "
            "(default: the source stem + .png)"
        ),
    )
    p_ct.add_argument("--var", help="Variable name for NetCDF inputs")
    p_ct.add_argument(
        "--band",
        type=int,
        default=1,
        help="Band to read for GeoTIFF (.tif/.tiff) inputs (1-based; nodata renders transparent)",
    )
    p_ct.add_argument("--basemap", help="Basemap (path, bare image name, or pkg:ref)")
    p_ct.add_argument(
        "--extent",
        nargs="+",
        type=float,
        action="extend",
        default=None,
        help="west east south north (default: -180 180 -90 90) (note: `process reproject --dst-bounds` uses west south east north)",
    )
    # Not required=True: --inputs/--output-dir is the documented batch
    # mode (see this flag's own help), and an argparse-level requirement
    # made it unreachable without passing a dummy --output. The handler
    # validates that exactly one form is present.
    p_ct.add_argument(
        "--output",
        help="Output PNG path (required for single --input; when using --inputs, prefer --output-dir)",
    )
    p_ct.add_argument("--width", type=int, default=1024)
    p_ct.add_argument("--height", type=int, default=512)
    p_ct.add_argument("--dpi", type=int, default=96)
    ct_cmap = p_ct.add_mutually_exclusive_group()
    ct_cmap.add_argument("--cmap", default="YlOrBr")
    ct_cmap.add_argument(
        "--cmap-file",
        dest="cmap_file",
        help=(
            "Palette JSON (classified bands or continuous spec); "
            "path, '-', or an http(s)/s3 URL"
        ),
    )
    p_ct.add_argument(
        "--legend-file",
        dest="legend_file",
        help="Write a standalone colorbar legend image (transparent background)",
    )
    p_ct.add_argument(
        "--legend-orientation",
        dest="legend_orientation",
        choices=["horizontal", "vertical"],
        default="horizontal",
        help="Orientation for --legend-file",
    )
    p_ct.add_argument("--filled", action="store_true", help="Use filled contours")
    p_ct.add_argument(
        "--levels",
        default=None,
        help=(
            "Count or comma-separated levels (default: 10; with a classified "
            "--cmap-file the palette bounds are used unless set)"
        ),
    )
    p_ct.add_argument("--colorbar", action="store_true")
    p_ct.add_argument("--label")
    p_ct.add_argument("--units")
    p_ct.add_argument(
        "--features", help="Comma-separated features: coastline,borders,gridlines"
    )
    p_ct.add_argument(
        "--xarray-engine",
        dest="xarray_engine",
        help="xarray engine for NetCDF inputs (e.g., netcdf4, h5netcdf, scipy)",
    )
    p_ct.add_argument("--map-type", choices=["image", "tile"], default="image")
    p_ct.add_argument(
        "--tile-source", help="Contextily tile source (when --map-type=tile)"
    )
    p_ct.add_argument("--tile-zoom", dest="tile_zoom", type=int, default=3)
    p_ct.add_argument("--timestamp", help="Overlay timestamp string")
    p_ct.add_argument("--crs", help="Force input CRS (e.g., EPSG:3857)")
    p_ct.add_argument("--reproject", action="store_true")
    p_ct.add_argument(
        "--timestamp-loc",
        dest="timestamp_loc",
        choices=["upper_left", "upper_right", "lower_left", "lower_right"],
        default="lower_right",
        help="Timestamp placement (axes-relative)",
    )
    p_ct.add_argument("--no-coastline", action="store_true")
    p_ct.add_argument("--no-borders", action="store_true")
    p_ct.add_argument("--no-gridlines", action="store_true")
    p_ct.add_argument(
        "--verbose", action="store_true", help="Verbose logging for this command"
    )
    p_ct.add_argument(
        "--quiet", action="store_true", help="Quiet logging for this command"
    )
    p_ct.add_argument(
        "--trace",
        action="store_true",
        help="Shell-style trace of key steps and external commands",
    )
    p_ct.set_defaults(func=handle_contour)

    # timeseries
    p_ts = subparsers.add_parser("timeseries", help="Visualization: time series plots")
    p_ts.add_argument("--input", required=True)
    p_ts.add_argument("--x")
    p_ts.add_argument("--y")
    p_ts.add_argument("--var")
    p_ts.add_argument("--output", required=True)
    p_ts.add_argument("--title")
    p_ts.add_argument("--xlabel")
    p_ts.add_argument("--ylabel")
    p_ts.add_argument("--style", default="line", choices=["line", "scatter"])
    p_ts.add_argument("--width", type=int, default=1024)
    p_ts.add_argument("--height", type=int, default=512)
    p_ts.add_argument("--dpi", type=int, default=96)
    p_ts.add_argument(
        "--verbose", action="store_true", help="Verbose logging for this command"
    )
    p_ts.add_argument(
        "--quiet", action="store_true", help="Quiet logging for this command"
    )
    p_ts.add_argument(
        "--trace",
        action="store_true",
        help="Shell-style trace of key steps and external commands",
    )
    p_ts.set_defaults(func=handle_timeseries)

    # vector
    p_vec = subparsers.add_parser(
        "vector", help="Visualization: vector/quiver/streamlines"
    )
    p_vec.add_argument("--input")
    p_vec.add_argument("--inputs", nargs="+", action="extend")
    p_vec.add_argument("--output")
    p_vec.add_argument("--output-dir")
    p_vec.add_argument("--uvar")
    p_vec.add_argument("--vvar")
    p_vec.add_argument("--u")
    p_vec.add_argument("--v")
    p_vec.add_argument("--basemap", help="Basemap (path, bare image name, or pkg:ref)")
    p_vec.add_argument(
        "--extent",
        nargs="+",
        type=float,
        action="extend",
        default=None,
        help="west east south north (default: -180 180 -90 90) (note: `process reproject --dst-bounds` uses west south east north)",
    )
    p_vec.add_argument("--width", type=int, default=1024)
    p_vec.add_argument("--height", type=int, default=512)
    p_vec.add_argument("--dpi", type=int, default=96)
    p_vec.add_argument("--crs")
    p_vec.add_argument("--reproject", action="store_true")
    p_vec.add_argument("--map-type", choices=["image", "tile"], default="image")
    p_vec.add_argument("--tile-source")
    p_vec.add_argument("--tile-zoom", dest="tile_zoom", type=int, default=3)
    p_vec.add_argument("--density", type=float, default=0.2)
    p_vec.add_argument("--scale", type=float)
    p_vec.add_argument("--color", default="#333333")
    p_vec.add_argument("--streamlines", action="store_true")
    p_vec.add_argument("--features")
    p_vec.add_argument("--no-coastline", action="store_true")
    p_vec.add_argument("--no-borders", action="store_true")
    p_vec.add_argument("--no-gridlines", action="store_true")
    p_vec.add_argument(
        "--verbose", action="store_true", help="Verbose logging for this command"
    )
    p_vec.add_argument(
        "--quiet", action="store_true", help="Quiet logging for this command"
    )
    p_vec.add_argument(
        "--trace",
        action="store_true",
        help="Shell-style trace of key steps and external commands",
    )
    p_vec.set_defaults(func=handle_vector)

    # animate + compose-video
    p_anim = subparsers.add_parser(
        "animate", help="Visualization: frame generation + videos"
    )
    p_anim.add_argument("--input")
    p_anim.add_argument("--inputs", nargs="+", action="extend")
    p_anim.add_argument("--output")
    p_anim.add_argument("--output-dir")
    p_anim.add_argument(
        "--mode",
        choices=["heatmap", "contour", "vector", "particles"],
        default="heatmap",
    )
    p_anim.add_argument("--var")
    p_anim.add_argument("--uvar")
    p_anim.add_argument("--vvar")
    p_anim.add_argument("--u")
    p_anim.add_argument("--v")
    p_anim.add_argument("--density", type=float, default=0.2)
    p_anim.add_argument("--scale")
    p_anim.add_argument("--color", default="#333333")
    p_anim.add_argument("--basemap", help="Basemap (path, bare image name, or pkg:ref)")
    p_anim.add_argument(
        "--extent",
        nargs="+",
        type=float,
        action="extend",
        default=None,
        help="west east south north (default: -180 180 -90 90) (note: `process reproject --dst-bounds` uses west south east north)",
    )
    p_anim.add_argument("--width", type=int, default=1024)
    p_anim.add_argument("--height", type=int, default=512)
    p_anim.add_argument("--dpi", type=int, default=96)
    p_anim.add_argument("--cmap", default="YlOrBr")
    p_anim.add_argument("--levels")
    p_anim.add_argument("--vmin")
    p_anim.add_argument("--vmax")
    p_anim.add_argument("--colorbar", action="store_true")
    p_anim.add_argument("--label")
    p_anim.add_argument("--units")
    p_anim.add_argument("--show-timestamp", action="store_true")
    p_anim.add_argument("--timestamps-csv")
    p_anim.add_argument(
        "--timestamp-loc",
        choices=["upper_left", "upper_right", "lower_left", "lower_right"],
        default="lower_right",
    )
    p_anim.add_argument("--map-type", choices=["image", "tile"], default="image")
    p_anim.add_argument("--tile-source")
    p_anim.add_argument("--tile-zoom", type=int, default=3)
    p_anim.add_argument("--xarray-engine")
    p_anim.add_argument("--crs")
    p_anim.add_argument("--reproject", action="store_true")
    p_anim.add_argument("--to-video")
    p_anim.add_argument("--fps", type=int, default=30)
    p_anim.add_argument(
        "--grid-mode", default="grid", choices=["grid", "hstack", "vstack"]
    )  # compose multiple videos
    p_anim.add_argument("--grid-cols", type=int, default=2)
    p_anim.add_argument("--combine-to")
    p_anim.add_argument("--seed", type=int, default=0)
    p_anim.add_argument("--particles", type=int, default=2000)
    p_anim.add_argument("--custom-seed", action="store_true")
    p_anim.add_argument("--dt", type=float, default=0.5)
    p_anim.add_argument("--steps-per-frame", type=int, default=1)
    p_anim.add_argument(
        "--method", default="RK4-SPH", choices=["RK4-SPH", "RK4-Grid"]
    )  # particles
    p_anim.add_argument(
        "--verbose", action="store_true", help="Verbose logging for this command"
    )
    p_anim.add_argument(
        "--quiet", action="store_true", help="Quiet logging for this command"
    )
    p_anim.add_argument(
        "--trace",
        action="store_true",
        help="Shell-style trace of key steps and external commands",
    )
    p_anim.set_defaults(func=handle_animate)

    p_cv = subparsers.add_parser(
        "compose-video", help="Compose videos from frame directories"
    )
    p_cv.add_argument("--frames", required=True, help="Frames directory")
    p_cv.add_argument("-o", "--output", required=True, help="Output MP4 path")
    p_cv.add_argument(
        "--glob",
        help="Filename glob within frames dir (e.g., '*.png'); defaults to first extension found",
    )
    p_cv.add_argument(
        "--fps", type=int, default=None, help="Frames per second (default: 30)"
    )
    p_cv.add_argument("--basemap", help="Basemap (path, bare image name, or pkg:ref)")
    p_cv.add_argument(
        "--preset",
        choices=["sos"],
        help=(
            "Named output preset. 'sos' pins the Science On a Sphere spec: "
            "4096x2048, 30 fps, H.264 yuv420p, faststart. Explicit flags "
            "override individual preset values."
        ),
    )
    p_cv.add_argument(
        "--size",
        help=(
            "Output size as WIDTHxHEIGHT (e.g., 4096x2048); frames are scaled "
            "preserving aspect ratio and padded to fit"
        ),
    )
    p_cv.add_argument(
        "--verbose", action="store_true", help="Verbose logging for this command"
    )
    p_cv.add_argument(
        "--quiet", action="store_true", help="Quiet logging for this command"
    )
    p_cv.add_argument(
        "--trace",
        action="store_true",
        help="Shell-style trace of key steps and external commands",
    )
    p_cv.set_defaults(func=handle_compose_video)

    # volume-atlas (TerraViz 3D volume: atlas frames + layout sidecar)
    p_va = subparsers.add_parser(
        "volume-atlas",
        help=(
            "Pack a model's 3D field (every level, on heights above ground) into "
            "TerraViz volume atlas frames plus its layout sidecar"
        ),
    )
    # action="extend" for the same reason heatmap's --inputs uses it: the
    # pipeline runner emits `--inputs a b`, the Domain API `--inputs a
    # --inputs b`, and plain nargs="+" keeps only the last of the latter.
    p_va.add_argument(
        "--inputs",
        nargs="+",
        action="extend",
        help=(
            "GRIB2 sources, one per timestep in time order: http(s)/s3 URLs "
            "(fetched by byte range from their .idx) or local paths with a "
            ".idx beside them"
        ),
    )
    p_va.add_argument(
        "--output-dir",
        dest="output_dir",
        help="Directory for the atlas frames (PNG); it should hold nothing else",
    )
    p_va.add_argument(
        "--output-names",
        dest="output_names",
        nargs="+",
        action="extend",
        help=(
            "Frame filenames, one per input, in order (default: the source stem "
            "+ .png). With several frames a timestep, _f0, _f1, ... is added. "
            "They must sort into time order"
        ),
    )
    p_va.add_argument(
        "--layout-file",
        dest="layout_file",
        help="Write the volume layout sidecar JSON (TerraViz volume_layout)",
    )
    p_va.add_argument(
        "--color-scale-file",
        dest="color_scale_file",
        help="Write the palette + scale sidecar JSON (TerraViz volume_color_scale)",
    )
    p_va.add_argument(
        "--var",
        help="The field, as the .idx names it (e.g. MASSDEN)",
    )
    p_va.add_argument(
        "--height-var",
        dest="height_var",
        default="HGT",
        help="Geopotential height on the same levels, as the .idx names it (default: HGT)",
    )
    p_va.add_argument(
        "--surface-height",
        dest="surface_height",
        default="HGT:surface",
        help="The surface geopotential height record, VAR:LEVEL (default: HGT:surface)",
    )
    p_va.add_argument(
        "--near-surface",
        dest="near_surface",
        help=(
            "Optional near-surface record of the field, VAR:N m above ground "
            "(e.g. 'MASSDEN:8 m above ground'), used below the lowest model level"
        ),
    )
    p_va.add_argument(
        "--level-type",
        dest="level_type",
        choices=["hybrid", "isobaric"],
        help="Which model levels to use when the source has the field on both",
    )
    p_va.add_argument(
        "--heights",
        nargs="+",
        type=float,
        action="extend",
        default=None,
        help=(
            "Target heights above ground, metres, rising (default: 0 100 250 500 "
            "1000 1500 2000 2500 3000 4000 5000 6000 8000 10000 12000)"
        ),
    )
    p_va.add_argument(
        "--vmin",
        type=float,
        help="Fixed minimum of the scale (required; never autoscaled)",
    )
    p_va.add_argument(
        "--vmax",
        type=float,
        help="Fixed maximum of the scale (required; never autoscaled)",
    )
    p_va.add_argument(
        "--scale-factor",
        dest="scale_factor",
        type=float,
        default=1.0,
        help=(
            "Multiply the field by this before scaling, to change its units "
            "(e.g. 1e9 for kg m-3 to ug m-3); say the new units with --units"
        ),
    )
    p_va.add_argument(
        "--units",
        help=(
            "Units of the scaled field, for the readout and the publish check; "
            "required unless --extinction palette (an amount per volume of air, "
            "e.g. 'ug m-3')"
        ),
    )
    p_va.add_argument(
        "--cmap-file",
        dest="cmap_file",
        help=(
            "Palette JSON (classified bands or continuous spec); path, '-', or "
            "an http(s)/s3 URL"
        ),
    )
    p_va.add_argument(
        "--extent",
        nargs="+",
        type=float,
        action="extend",
        default=None,
        help=(
            "The volume's box: west east south north (default: the source's "
            "extent rounded out to whole degrees). The dataset's bounding box "
            "must equal it"
        ),
    )
    p_va.add_argument(
        "--frame",
        choices=["4096x2048", "8192x4096"],
        default="4096x2048",
        help="Atlas frame size (default 4096x2048, what TerraViz encodes today)",
    )
    p_va.add_argument(
        "--gutter",
        type=int,
        default=8,
        help="Replicated edge texels around each tile (at least 8; default 8)",
    )
    p_va.add_argument(
        "--frames-per-step",
        dest="frames_per_step",
        type=int,
        choices=[1, 2, 3, 4],
        help="Frames per timestep (default: the fewest that fit)",
    )
    p_va.add_argument(
        "--grid",
        help="Tile grid per frame, COLSxROWS (default: the smallest square up to 4x4)",
    )
    p_va.add_argument(
        "--extinction",
        choices=["value", "palette"],
        help=(
            "What makes a sample opaque: value (an amount per volume of air; "
            "the default when omitted) or palette (any other field)"
        ),
    )
    p_va.add_argument(
        "--default-exaggeration",
        dest="default_exaggeration",
        type=float,
        help="Vertical exaggeration a viewer starts at (0 < x <= 1000)",
    )
    p_va.add_argument(
        "--unsigned",
        action="store_true",
        help="Anonymous access for public S3 buckets (s3:// inputs)",
    )
    p_va.add_argument(
        "--verbose", action="store_true", help="Verbose logging for this command"
    )
    p_va.add_argument(
        "--quiet", action="store_true", help="Quiet logging for this command"
    )
    p_va.add_argument(
        "--trace",
        action="store_true",
        help="Shell-style trace of key steps and external commands",
    )
    p_va.set_defaults(func=handle_volume_atlas)

    # interactive
    p_int = subparsers.add_parser(
        "interactive", help="Interactive visualizations (HTML)"
    )
    p_int.add_argument("--input", required=True)
    p_int.add_argument("--var")
    p_int.add_argument(
        "--mode", default="heatmap", choices=["heatmap", "vector", "points"]
    )  # noqa: E501
    p_int.add_argument("--engine", default="plotly", choices=["plotly", "folium"])  # noqa: E501
    p_int.add_argument("--cmap", default="YlOrBr")
    p_int.add_argument("--colorbar", action="store_true")
    p_int.add_argument("--label")
    p_int.add_argument("--units")
    p_int.add_argument("--timestamp")
    p_int.add_argument("--timestamp-loc", default="lower_right")
    p_int.add_argument("--tiles", default="OpenStreetMap")
    p_int.add_argument("--zoom", type=int, default=3)
    p_int.add_argument(
        "--extent",
        nargs="+",
        type=float,
        action="extend",
        default=None,
        help="west east south north (default: -180 180 -90 90) (note: `process reproject --dst-bounds` uses west south east north)",
    )
    p_int.add_argument("--width", type=int, default=1024)
    p_int.add_argument("--height", type=int, default=512)
    p_int.add_argument("--output", required=True)
    p_int.add_argument("--uvar")
    p_int.add_argument("--vvar")
    p_int.add_argument("--u")
    p_int.add_argument("--v")
    p_int.add_argument("--density", type=float, default=0.2)
    p_int.add_argument("--scale", type=float, default=1.0)
    p_int.add_argument("--color", default="#333333")
    p_int.add_argument("--streamlines", action="store_true")
    p_int.add_argument("--features")
    p_int.add_argument(
        "--verbose", action="store_true", help="Verbose logging for this command"
    )
    p_int.add_argument(
        "--quiet", action="store_true", help="Quiet logging for this command"
    )
    p_int.add_argument(
        "--trace",
        action="store_true",
        help="Shell-style trace of key steps and external commands",
    )
    p_int.set_defaults(func=handle_interactive)

    # sos (Science On a Sphere)
    register_sos_cli(subparsers)
