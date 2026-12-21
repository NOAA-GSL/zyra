# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator


class AcquireHttpArgs(BaseModel):
    url: str | None = None
    output: str | None = None
    # Batch/listing options
    list_mode: bool | None = Field(default=None, alias="list")
    pattern: str | None = None
    since: str | None = None
    since_period: str | None = None
    until: str | None = None
    date_format: str | None = None
    inputs: list[str] | None = None
    manifest: str | None = None
    output_dir: str | None = None
    headers: dict[str, str] | None = None
    header: list[str] | None = None
    auth: str | None = None
    credentials: dict[str, str] | None = None
    credential: list[str] | None = None
    credential_file: str | None = None

    @model_validator(mode="after")
    def _require_source_or_listing(self):  # type: ignore[override]
        if not (self.url or self.inputs or self.manifest or self.list_mode):
            raise ValueError("Provide url or inputs/manifest, or set list=true")
        return self


class ProcessConvertFormatArgs(BaseModel):
    file_or_url: str | None = None
    format: str
    stdout: bool | None = None
    output: str | None = None
    # Batch
    inputs: list[str] | None = None
    output_dir: str | None = None
    output_names: list[str] | None = Field(
        default=None,
        description="Destination filenames for inputs, one per input, in order",
    )
    # Advanced
    backend: str | None = None
    var: str | None = None
    pattern: str | None = None
    unsigned: bool | None = None

    @model_validator(mode="after")
    def _check_output_names(self):  # type: ignore[override]
        return _validate_batch_output_names(self)


class ProcessDecodeGrib2Args(BaseModel):
    file_or_url: str
    pattern: str | None = None
    raw: bool | None = None
    backend: str | None = None
    unsigned: bool | None = None


class ProcessExtractVariableArgs(BaseModel):
    file_or_url: str
    pattern: str
    backend: str | None = None
    stdout: bool | None = None
    format: str | None = None


class VisualizeHeatmapArgs(BaseModel):
    input: str | None = None
    inputs: list[str] | None = None
    output: str | None = None
    output_dir: str | None = None
    output_names: list[str] | None = Field(
        default=None,
        description="Destination filenames for inputs, one per input, in order",
    )
    var: str | None = None
    band: int | None = Field(
        default=None, description="GeoTIFF band to read (1-based; default 1)"
    )
    basemap: str | None = None
    extent: list[float] | None = Field(
        default=None, description="[west,east,south,north]"
    )
    width: int | None = None
    height: int | None = None
    dpi: int | None = None
    cmap: str | None = None
    cmap_file: str | None = Field(
        default=None,
        description="Palette JSON (classified or continuous); path or http(s)/s3 URL",
    )
    legend_file: str | None = Field(
        default=None, description="Write a standalone colorbar legend image"
    )
    legend_orientation: str | None = None
    # vmin/vmax were missing here while the CLI has always accepted
    # them, and `extra="ignore"` dropped them silently — so an API
    # caller asking for a fixed colour scale got a per-frame autoscale
    # and no error. Data-encoded output cannot tolerate that (luma
    # would mean something different in every frame), which is what
    # surfaced the gap.
    vmin: float | None = Field(
        default=None, description="Fixed minimum data value for colour scaling"
    )
    vmax: float | None = Field(
        default=None, description="Fixed maximum data value for colour scaling"
    )
    data_encoded: bool | None = Field(
        default=None,
        description=(
            "Write value-exact grayscale (luma is the normalised value) "
            "instead of a picture; requires vmin and vmax"
        ),
    )
    color_scale_file: str | None = Field(
        default=None,
        description="Write the palette + scale sidecar JSON for data_encoded",
    )
    # Strict, so the API refuses what the CLI's type=int refuses: lax
    # mode would turn true into 1 and "1.0" into 1 before the range
    # check below ever saw them.
    data_min_luma: int | None = Field(
        default=None,
        strict=True,
        description=(
            "With data_encoded, keep the codes below this for missing data and "
            "map vmin..vmax onto it..255 (sidecar dataMinLuma); 0 reserves nothing"
        ),
    )
    colorbar: bool | None = None
    label: str | None = None
    units: str | None = None
    xarray_engine: str | None = None
    map_type: str | None = None
    tile_source: str | None = None
    tile_zoom: int | None = None
    timestamp: str | None = None
    crs: str | None = None
    reproject: bool | None = None

    @model_validator(mode="after")
    def _data_encoded_needs_range(self):  # type: ignore[override]
        if self.data_encoded and (self.vmin is None or self.vmax is None):
            raise ValueError("data_encoded requires both vmin and vmax")
        if self.data_min_luma is not None:
            if not self.data_encoded:
                raise ValueError(
                    "data_min_luma applies to data_encoded frames; a picture has no "
                    "codes to reserve"
                )
            from zyra.visualization.luma_writer import check_data_min_luma

            check_data_min_luma(self.data_min_luma, name="data_min_luma")
        # width/height/dpi size a matplotlib figure. A data-encoded
        # frame is written at the source grid and never builds one, so
        # accepting them would promise a size that is never applied.
        # These fields default to None, so unlike the CLI this can tell
        # an omitted value from one supplied at the parser default, and
        # so rejects any value at all — the two surfaces differ only in
        # that this one is the stricter.
        if self.data_encoded:
            supplied = [
                name
                for name in ("width", "height", "dpi")
                if getattr(self, name, None) is not None
            ]
            if supplied:
                raise ValueError(
                    f"data_encoded does not support {'/'.join(supplied)}: the frame is "
                    "written at the source grid, and resizing it would average values "
                    "that were never measured. Regrid upstream instead."
                )
        return self

    @field_validator("extent")
    @classmethod
    def _extent_len(cls, v: list[float] | None):
        if v is not None and len(v) != 4:
            raise ValueError("extent must have 4 numbers: [west,east,south,north]")
        return v

    @model_validator(mode="after")
    def _cmap_exclusive(self):  # type: ignore[override]
        return _validate_cmap_legend_fields(self)

    @model_validator(mode="after")
    def _check_output_names(self):  # type: ignore[override]
        return _validate_batch_output_names(self)


def _validate_batch_output_names(model):
    """Shared CLI-parity checks for ``output_names``.

    Count, uniqueness and the filename rule come from the same helper
    the CLI handlers call, so the two surfaces cannot drift on what
    they accept, and those three report identically.

    The missing-``inputs`` case is checked here instead, and worded for
    this surface: a JSON body has no ``--inputs`` flag to point at, so
    the message names the fields. Same rule, different vocabulary.

    Only the supplied case is checked here. When ``output_names`` is
    absent the names are derived, and only the handler knows the output
    extension to derive them with.
    """
    names = getattr(model, "output_names", None)
    if names is None:
        return model
    inputs = getattr(model, "inputs", None)
    if not inputs:
        raise ValueError(
            "output_names requires inputs; use output to name a single result"
        )
    from zyra.utils.cli_helpers import resolve_batch_output_names

    resolve_batch_output_names(list(inputs), list(names), derive=str)
    return model


def _validate_cmap_legend_fields(model):
    """Shared CLI-parity checks for cmap_file/legend fields."""
    if getattr(model, "cmap", None) and getattr(model, "cmap_file", None):
        raise ValueError("cmap and cmap_file are mutually exclusive")
    orientation = getattr(model, "legend_orientation", None)
    if orientation is not None and orientation not in ("horizontal", "vertical"):
        raise ValueError("legend_orientation must be 'horizontal' or 'vertical'")
    return model


class DecimateLocalArgs(BaseModel):
    input: str
    path: str


class DecimateS3Args(BaseModel):
    input: str | None = None
    url: str | None = None
    bucket: str | None = None
    key: str | None = None
    content_type: str | None = None

    @model_validator(mode="after")
    def _check_target(self):  # type: ignore[override]
        if not (self.url or self.bucket):
            raise ValueError("Provide either url or bucket (with optional key)")
        return self


class DecimateFtpArgs(BaseModel):
    input: str
    path: str
    user: str | None = None
    password: str | None = None
    credentials: dict[str, str] | None = None
    credential: list[str] | None = None
    credential_file: str | None = None


class AcquireS3Args(BaseModel):
    url: str | None = None
    bucket: str | None = None
    key: str | None = None
    unsigned: bool | None = None
    output: str | None = None
    # Listing/batch
    list_mode: bool | None = Field(default=None, alias="list")
    pattern: str | None = None
    since: str | None = None
    since_period: str | None = None
    until: str | None = None
    date_format: str | None = None
    inputs: list[str] | None = None
    manifest: str | None = None
    output_dir: str | None = None

    @model_validator(mode="after")
    def _check_target(self):  # type: ignore[override]
        if not (self.url or self.bucket):
            raise ValueError("Provide either url or bucket (with optional key)")
        return self


class AcquireFtpArgs(BaseModel):
    path: str | None = None
    output: str | None = None
    # Listing/batch
    list_mode: bool | None = Field(default=None, alias="list")
    pattern: str | None = None
    since: str | None = None
    since_period: str | None = None
    until: str | None = None
    date_format: str | None = None
    inputs: list[str] | None = None
    manifest: str | None = None
    output_dir: str | None = None
    user: str | None = None
    password: str | None = None
    credentials: dict[str, str] | None = None
    credential: list[str] | None = None
    credential_file: str | None = None
    # Sync mode options
    sync_dir: str | None = None
    overwrite_existing: bool | None = None
    recheck_existing: bool | None = None
    min_remote_size: str | int | None = None
    prefer_remote: bool | None = None
    prefer_remote_if_meta_newer: bool | None = None
    skip_if_local_done: bool | None = None
    recheck_missing_meta: bool | None = None
    frames_meta: str | None = None

    @model_validator(mode="after")
    def _require_path_or_listing(self):  # type: ignore[override]
        if not (self.path or self.inputs or self.manifest or self.list_mode):
            raise ValueError("Provide path or inputs/manifest, or set list=true")
        return self


class AcquireThreddsArgs(BaseModel):
    catalog_url: str
    output: str | None = None
    # Listing/sync/batch
    list_mode: bool | None = Field(default=None, alias="list")
    sync_dir: str | None = None
    output_dir: str | None = None
    # Enumeration
    recursive: bool | None = None
    max_depth: int | None = None
    pattern: str | None = None
    since: str | None = None
    since_period: str | None = None
    until: str | None = None
    date_format: str | None = None
    header: list[str] | None = None
    auth: str | None = None
    credential: list[str] | None = None
    credential_file: str | None = None
    # Sync mode options (subset meaningful over HTTP)
    overwrite_existing: bool | None = None
    recheck_existing: bool | None = None
    min_remote_size: str | int | None = None
    prefer_remote: bool | None = None
    skip_if_local_done: bool | None = None


# New: acquire api (generic REST)
class AcquireApiArgs(BaseModel):
    url: str | None = None
    method: str | None = None
    output: str | None = None
    # Use dicts for API convenience
    headers: dict[str, str] | None = None
    params: dict[str, str] | None = None
    data: str | dict | None = None
    content_type: str | None = None
    # Pagination
    paginate: str | None = None
    page_param: str | None = None
    page_start: int | None = None
    page_size_param: str | None = None
    page_size: int | None = None
    empty_json_path: str | None = None
    cursor_param: str | None = None
    next_cursor_json_path: str | None = None
    # Link-based pagination
    link_rel: str | None = None
    # Streaming/binary
    stream: bool | None = None
    detect_filename: bool | None = None
    accept: str | None = None
    expect_content_type: str | None = None
    head_first: bool | None = None
    resume: bool | None = None
    progress: bool | None = None
    # OpenAPI validation
    openapi_validate: bool | None = None
    openapi_strict: bool | None = None
    # Convenience auth helper
    auth: str | None = None
    # NDJSON option for paginated responses
    newline_json: bool | None = None
    # Preset helpers
    preset: str | None = None
    since: str | None = None
    start: str | None = None
    end: str | None = None
    duration: str | None = None
    audio_source: str | None = None

    @model_validator(mode="after")
    def _require_url_or_preset(self):  # type: ignore[override]
        if not (self.url or self.preset):
            raise ValueError("Provide url or preset")
        return self


def _normalize_headers(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``payload`` with header aliases flattened."""

    header_items: list[str] = []
    existing_headers = payload.get("header")
    if isinstance(existing_headers, list):
        header_items.extend(existing_headers)
    headers_map = payload.get("headers")
    if isinstance(headers_map, dict):
        header_items.extend(f"{k}: {v}" for k, v in headers_map.items())
    result = payload.copy()
    result.pop("header", None)
    result.pop("headers", None)
    if header_items:
        result["header"] = header_items
    return result


def _normalize_credentials(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``payload`` with credential aliases flattened."""

    credential_items: list[str] = []
    existing_credentials = payload.get("credential")
    if isinstance(existing_credentials, list):
        credential_items.extend(existing_credentials)
    credentials_map = payload.get("credentials")
    if isinstance(credentials_map, dict):
        credential_items.extend(f"{k}={v}" for k, v in credentials_map.items())
    result = payload.copy()
    result.pop("credential", None)
    result.pop("credentials", None)
    if credential_items:
        result["credential"] = credential_items
    return result


def normalize_and_validate(stage: str, tool: str, args: dict) -> dict:
    """Validate known tool args via Pydantic models, else pass through as-is.

    Returns a new dict with validated/normalized keys. Unknown tools are not
    validated to preserve backward compatibility.
    """
    # Apply CLI-style normalization first so aliases are accepted (e.g., output->path)
    # Defer import to avoid heavy dependencies during OpenAPI schema generation
    try:
        from zyra.api.workers.executor import _normalize_args as _normalize_cli_like

        try:
            args = _normalize_cli_like(stage, tool, dict(args))
        except Exception:
            args = dict(args)
    except Exception:
        # Fallback when executor is unavailable
        args = dict(args)
    model = resolve_model(stage, tool)

    if model is None:
        return dict(args)
    obj = model(**args)
    out = obj.model_dump(exclude_none=True)

    if stage == "acquire" and tool == "http":
        out = _normalize_headers(out)
        out = _normalize_credentials(out)
    elif stage == "acquire" and tool == "ftp":
        out = _normalize_credentials(out)
    elif stage == "acquire" and tool == "thredds":
        out = _normalize_headers(out)
    elif stage == "decimate" and tool == "post":
        out = _normalize_headers(out)
        out = _normalize_credentials(out)
    elif stage == "decimate" and tool == "ftp":
        out = _normalize_credentials(out)

    return out


# Additional high-value tool schemas
class VisualizeContourArgs(BaseModel):
    input: str | None = None
    inputs: list[str] | None = None
    # output was required before the batch form was reachable; keep the
    # 400 by enforcing the same either/or the CLI handler does.
    output: str | None = None
    output_dir: str | None = None
    output_names: list[str] | None = Field(
        default=None,
        description="Destination filenames for inputs, one per input, in order",
    )
    band: int | None = Field(
        default=None, description="GeoTIFF band to read (1-based; default 1)"
    )
    cmap_file: str | None = Field(
        default=None,
        description="Palette JSON (classified or continuous); path or http(s)/s3 URL",
    )
    legend_file: str | None = Field(
        default=None, description="Write a standalone colorbar legend image"
    )
    legend_orientation: str | None = None
    levels: int | str | None = None
    filled: bool | None = None
    cmap: str | None = None

    @model_validator(mode="after")
    def _cmap_exclusive(self):  # type: ignore[override]
        return _validate_cmap_legend_fields(self)

    @model_validator(mode="after")
    def _check_output_names(self):  # type: ignore[override]
        return _validate_batch_output_names(self)

    @model_validator(mode="after")
    def _check_output_form(self):  # type: ignore[override]
        # Test `is not None`, not truthiness: an explicit `inputs: []` is
        # a malformed batch request, not an absent one, and must not fall
        # through to the single-output branch.
        if self.inputs is not None:
            if not self.inputs:
                raise ValueError("inputs must not be empty")
            if not self.output_dir:
                raise ValueError("output_dir is required with inputs")
        elif not self.output:
            raise ValueError("output is required (or use inputs with output_dir)")
        return self


class DecimatePostArgs(BaseModel):
    input: str
    url: str
    content_type: str | None = None
    headers: dict[str, str] | None = None
    header: list[str] | None = None
    auth: str | None = None
    credentials: dict[str, str] | None = None
    credential: list[str] | None = None
    credential_file: str | None = None


class VisualizeAnimateArgs(BaseModel):
    input: str | None = None
    inputs: list[str] | None = None
    output_dir: str
    mode: str | None = None
    fps: int | None = None
    to_video: str | None = None
    width: int | None = None
    height: int | None = None
    dpi: int | None = None
    cmap: str | None = None
    levels: int | str | None = None
    vmin: float | None = None
    vmax: float | None = None
    basemap: str | None = None
    extent: list[float] | None = None
    uvar: str | None = None
    vvar: str | None = None
    u: str | None = None
    v: str | None = None

    @field_validator("extent")
    @classmethod
    def _extent_len2(cls, v: list[float] | None):
        if v is not None and len(v) != 4:
            raise ValueError("extent must have 4 numbers: [west,east,south,north]")
        return v


class VisualizeTimeSeriesArgs(BaseModel):
    input: str
    output: str
    x: str | None = None
    y: str | None = None
    var: str | None = None
    width: int | None = None
    height: int | None = None
    dpi: int | None = None
    title: str | None = None
    xlabel: str | None = None
    ylabel: str | None = None
    style: str | None = None


class VisualizeVectorArgs(BaseModel):
    input: str | None = None
    inputs: list[str] | None = None
    uvar: str | None = None
    vvar: str | None = None
    u: str | None = None
    v: str | None = None
    basemap: str | None = None
    extent: list[float] | None = None
    output: str | None = None
    output_dir: str | None = None
    width: int | None = None
    height: int | None = None
    dpi: int | None = None
    density: float | None = None
    scale: float | None = None
    color: str | None = None
    xarray_engine: str | None = None
    map_type: str | None = None
    tile_source: str | None = None
    tile_zoom: int | None = None
    streamlines: bool | None = None
    crs: str | None = None
    reproject: bool | None = None

    @field_validator("extent")
    @classmethod
    def _extent_len3(cls, v: list[float] | None):
        if v is not None and len(v) != 4:
            raise ValueError("extent must have 4 numbers: [west,east,south,north]")
        return v

    @field_validator("density")
    @classmethod
    def _density_range(cls, v: float | None):
        if v is not None and not (0 < v <= 1):
            raise ValueError("density must be in (0,1]")
        return v


class VisualizeComposeVideoArgs(BaseModel):
    frames: str
    output: str
    basemap: str | None = None
    fps: int | None = None
    preset: str | None = None
    size: str | None = None

    @field_validator("preset")
    @classmethod
    def _check_preset(cls, v: str | None) -> str | None:
        if v is None:
            return v
        from zyra.visualization.cli_compose_video import COMPOSE_VIDEO_PRESETS

        if v not in COMPOSE_VIDEO_PRESETS:
            raise ValueError(
                f"unknown preset '{v}'; expected one of: "
                + ", ".join(sorted(COMPOSE_VIDEO_PRESETS))
            )
        return v

    @field_validator("size")
    @classmethod
    def _check_size(cls, v: str | None) -> str | None:
        if v is None:
            return v
        import re

        if not re.fullmatch(r"[1-9]\d*x[1-9]\d*", v.lower()):
            raise ValueError(f"size must be WIDTHxHEIGHT (e.g., 4096x2048); got: {v}")
        return v


class VisualizeVolumeAtlasArgs(BaseModel):
    """``visualize volume-atlas``: a TerraViz volume atlas and its sidecars.

    The rules a layout must meet are the core module's (``volume_atlas``),
    called here rather than restated, so the API and the CLI refuse the
    same requests for the same reasons.
    """

    inputs: list[str] = Field(
        description="GRIB2 sources, one per timestep in time order (URLs or paths with a .idx)"
    )
    output_dir: str = Field(description="Directory for the atlas frames (PNG)")
    output_names: list[str] | None = Field(
        default=None,
        description="Frame filenames, one per input, in order; they must sort into time order",
    )
    layout_file: str = Field(description="Write the volume layout sidecar JSON")
    color_scale_file: str | None = Field(
        default=None, description="Write the palette + scale sidecar JSON"
    )
    var: str = Field(description="The field, as the .idx names it (e.g. MASSDEN)")
    height_var: str | None = None
    surface_height: str | None = None
    near_surface: str | None = None
    level_type: str | None = None
    heights: list[float] | None = Field(
        default=None, description="Target heights above ground, metres, rising"
    )
    vmin: float = Field(description="Fixed minimum of the scale (never autoscaled)")
    vmax: float = Field(description="Fixed maximum of the scale (never autoscaled)")
    scale_factor: float | None = None
    units: str | None = None
    cmap_file: str | None = Field(
        default=None,
        description="Palette JSON (classified or continuous); path or http(s)/s3 URL",
    )
    extent: list[float] | None = Field(
        default=None,
        description="[west,east,south,north]; default: the source's extent",
    )
    frame: str | None = None
    gutter: int | None = None
    frames_per_step: int | None = None
    grid: str | None = Field(default=None, description="COLSxROWS")
    extinction: str | None = None
    default_exaggeration: float | None = None
    unsigned: bool | None = None

    @field_validator("extent")
    @classmethod
    def _extent_len(cls, v: list[float] | None):
        if v is not None and len(v) != 4:
            raise ValueError("extent must have 4 numbers: [west,east,south,north]")
        return v

    @model_validator(mode="after")
    def _volume_rules(self):  # type: ignore[override]
        from zyra.visualization import volume_atlas as va

        # The core's own data-free checks, the ones the CLI and the run
        # make (`validate_options`): the inputs, the scale and its units,
        # the box, the plan, the frame names, the layout's length. The
        # palette is fetched only when the run starts, so it is checked
        # then.
        defaults = va.VolumeAtlasOptions(
            inputs=[], output_dir="", layout_file="", var="", vmin=0, vmax=1
        )
        va.validate_options(
            va.VolumeAtlasOptions(
                inputs=list(self.inputs),
                output_dir=self.output_dir,
                layout_file=self.layout_file,
                var=self.var,
                vmin=self.vmin,
                vmax=self.vmax,
                output_names=self.output_names,
                color_scale_file=self.color_scale_file,
                level_type=self.level_type,
                heights=list(self.heights)
                if self.heights is not None
                else defaults.heights,
                scale_factor=self.scale_factor
                if self.scale_factor is not None
                else defaults.scale_factor,
                units=self.units,
                extent=self.extent,
                frame=self.frame or defaults.frame,
                gutter=self.gutter if self.gutter is not None else defaults.gutter,
                frames_per_step=self.frames_per_step,
                grid=self.grid,
                extinction=self.extinction,
                default_exaggeration=self.default_exaggeration,
            )
        )
        return self

    @model_validator(mode="after")
    def _check_output_names(self):  # type: ignore[override]
        return _validate_batch_output_names(self)


class VisualizeInteractiveArgs(BaseModel):
    input: str
    output: str
    var: str | None = None
    mode: str | None = None
    engine: str | None = None
    extent: list[float] | None = None
    cmap: str | None = None
    features: str | None = None
    no_coastline: bool | None = None
    no_borders: bool | None = None
    no_gridlines: bool | None = None
    colorbar: bool | None = None
    label: str | None = None
    units: str | None = None
    timestamp: str | None = None
    timestamp_loc: str | None = None
    tiles: str | None = None
    zoom: int | None = None
    attribution: str | None = None
    wms_url: str | None = None
    wms_layers: str | None = None
    wms_format: str | None = None
    wms_transparent: bool | None = None
    layer_control: bool | None = None
    width: int | None = None
    height: int | None = None
    crs: str | None = None
    reproject: bool | None = None
    time_column: str | None = None
    period: str | None = None
    transition_ms: int | None = None
    uvar: str | None = None
    vvar: str | None = None
    u: str | None = None
    v: str | None = None
    density: float | None = None
    scale: float | None = None
    color: str | None = None
    streamlines: bool | None = None


class SimulateSampleArgs(BaseModel):
    """Arguments for ``simulate sample``.

    Provides simple placeholders to facilitate early integration and testing
    of the simulate stage.
    """

    seed: int | None = Field(default=None, description="Random seed")
    trials: int | None = Field(default=None, description="Number of trials")


class DecideOptimizeArgs(BaseModel):
    """Arguments for ``decide optimize`` (skeleton)."""

    strategy: str | None = Field(
        default=None,
        description="Optimization strategy (e.g., 'greedy', 'random', 'grid')",
    )


class NarrateDescribeArgs(BaseModel):
    """Arguments for ``narrate describe`` (skeleton)."""

    topic: str | None = Field(default=None, description="Narration topic")


class NarrateSwarmArgs(BaseModel):
    """Arguments for ``narrate swarm``.

    Mirrors the CLI flags; types favor strings to align with CLI parsing.
    """

    preset: str | None = Field(default=None, description="Preset name (-P/--preset)")
    swarm_config: str | None = Field(
        default=None, description="YAML config path for swarm orchestrator"
    )
    agents: str | None = Field(
        default=None, description="Comma-separated agent IDs (e.g., summary,critic)"
    )
    audiences: str | None = Field(
        default=None, description="Comma-separated audiences (e.g., kids,policy)"
    )
    style: str | None = Field(default=None, description="Target writing style")
    provider: str | None = Field(
        default=None,
        description=(
            "LLM provider (mock|openai|ollama|gemini|vertex). Gemini accepts "
            "GOOGLE_API_KEY or Vertex credentials."
        ),
    )
    model: str | None = Field(default=None, description="Model name")
    base_url: str | None = Field(default=None, description="Provider base URL")
    max_workers: int | None = Field(
        default=None, description="Max concurrent agents (auto-scales if omitted)"
    )
    max_rounds: int | None = Field(default=None, description="Critic/editor rounds")
    pack: str | None = Field(
        default=None, description="Output pack path ('-' for stdout)"
    )
    memory: str | None = Field(
        default=None,
        description="Provenance store path (use '-' for in-memory only)",
    )
    guardrails: str | None = Field(
        default=None,
        description="Guardrails (.rail) schema to validate outputs",
    )
    strict_guardrails: bool | None = Field(
        default=None,
        description="Fail run when guardrails validation fails",
    )


class SwarmRunArgs(BaseModel):
    """Arguments for ``zyra swarm``."""

    plan: str = Field(..., description="Manifest path (YAML or JSON)")
    max_workers: int | None = Field(
        default=None, description="Max concurrent agents (auto when omitted)"
    )
    max_rounds: int | None = Field(default=1, description="Review rounds")
    memory: str | None = Field(
        default=None,
        description="Provenance store path (SQLite) or '-' for in-memory",
    )
    guardrails: str | None = Field(
        default=None, description="Guardrails (.rail) schema for validation"
    )
    strict_guardrails: bool | None = Field(
        default=None, description="Fail run if guardrails validation fails"
    )
    output: str | None = Field(
        default=None,
        description="Output JSON path ('-' for stdout; default prints summary)",
    )
    dry_run: bool | None = Field(
        default=None, description="Print plan summary without running"
    )


class VerifyEvaluateArgs(BaseModel):
    """Arguments for ``verify evaluate`` (skeleton)."""

    metric: str | None = Field(default=None, description="Metric name")


# New: process tools
class ProcessReprojectArgs(BaseModel):
    input: str | None = None
    output: str | None = None
    # Batch: mutually exclusive with input/output (validated by the CLI
    # handler, as the other batch-capable commands do).
    inputs: list[str] | None = None
    output_dir: str | None = None
    output_names: list[str] | None = Field(
        default=None,
        description="Destination filenames for inputs, one per input, in order",
    )
    s_srs: str | None = None
    t_srs: str | None = None
    bounds: list[float] | None = None
    dst_bounds: list[float] | str | None = None
    width: int | None = None
    height: int | None = None
    resampling: str | None = None
    dst_nodata: float | None = None

    @field_validator("bounds")
    @classmethod
    def _check_bounds(cls, v: list[float] | None) -> list[float] | None:
        if v is not None and len(v) != 4:
            raise ValueError("bounds must be [west, south, east, north]")
        return v

    @field_validator("dst_bounds")
    @classmethod
    def _check_dst_bounds(cls, v: list[float] | str | None) -> list[float] | str | None:
        if isinstance(v, str):
            if v.lower() != "auto":
                raise ValueError(
                    "dst_bounds must be [west, south, east, north] or 'auto'"
                )
            return "auto"
        if v is not None and len(v) != 4:
            raise ValueError("dst_bounds must be [west, south, east, north] or 'auto'")
        return v

    @field_validator("resampling")
    @classmethod
    def _check_resampling(cls, v: str | None) -> str | None:
        if v is not None and v not in ("bilinear", "nearest"):
            raise ValueError("resampling must be 'bilinear' or 'nearest'")
        return v

    @model_validator(mode="after")
    def _check_input_form(self):  # type: ignore[override]
        # input/output were required before batch mode existed; keep the
        # 400 by enforcing the same either/or the CLI handler does,
        # rather than letting a missing input fall through to a runtime
        # exit 2. Test `is not None`, not truthiness: an explicit
        # `inputs: []` is a malformed batch request, not an absent one,
        # and must not fall through to the single-input branch.
        if self.inputs is not None:
            if not self.inputs:
                raise ValueError("inputs must not be empty")
            if self.input or self.output:
                raise ValueError("inputs cannot be combined with input/output")
            if not self.output_dir:
                raise ValueError("output_dir is required with inputs")
            return self
        if self.output_dir:
            raise ValueError("output_dir requires inputs")
        if not self.input or not self.output:
            raise ValueError(
                "input and output are required (or use inputs with output_dir)"
            )
        return self

    @model_validator(mode="after")
    def _check_output_names(self):  # type: ignore[override]
        return _validate_batch_output_names(self)

    @field_validator("width", "height")
    @classmethod
    def _check_dims(cls, v: int | None) -> int | None:
        if v is not None and v <= 0:
            raise ValueError("width/height must be positive")
        return v

    @model_validator(mode="after")
    def _require_dst_bounds_for_other_crs(self):  # type: ignore[override]
        # Mirror the CLI's fail-fast: a non-EPSG:4326 target has no
        # implicit full-globe extent, so dst_bounds must be provided.
        if (
            self.t_srs is not None
            and self.t_srs.strip().lower() != "epsg:4326"
            and self.dst_bounds is None
        ):
            raise ValueError(
                "dst_bounds is required (or 'auto') when t_srs is not EPSG:4326"
            )
        return self


class ProcessApiJsonArgs(BaseModel):
    file_or_url: str
    records_path: str | None = None
    fields: str | None = None
    flatten: bool | None = None
    explode: list[str] | None = None
    derived: str | None = None
    format: str | None = None
    output: str | None = None
    preset: str | None = None


class ProcessAudioTranscodeArgs(BaseModel):
    input: str
    output: str
    to: str | None = None
    sample_rate: int | None = None
    mono: bool | None = None
    stereo: bool | None = None


class ProcessAudioMetadataArgs(BaseModel):
    input: str
    output: str | None = None


class ProcessVideoTranscodeArgs(BaseModel):
    """Arguments for ``process video-transcode``."""

    input: str
    output: str | None = None
    container: str | None = None
    codec: str | None = None
    audio_codec: str | None = None
    audio_bitrate: str | None = None
    scale: str | None = None
    fps: float | None = None
    bitrate: str | None = None
    pix_fmt: str | None = None
    preset: str | None = None
    crf: int | None = None
    gop: int | None = None
    extra_args: list[str] | None = None
    metadata_out: str | None = None
    write_metadata: bool | None = None
    sos_legacy: bool | None = None
    no_overwrite: bool | None = None


class PresetLimitlessAudioArgs(BaseModel):
    """Args for preset endpoint: /v1/presets/limitless/audio.

    Provide either (start & end) or (since & duration). Optionally specify
    audio_source (e.g., "pendant" or "app").
    """

    start: str | None = None
    end: str | None = None
    since: str | None = None
    duration: str | None = None
    audio_source: str | None = None

    @model_validator(mode="after")
    def _check_time_args(self):  # type: ignore[override]
        use_range = bool(self.start and self.end)
        use_since = bool(self.since and self.duration)
        if not (use_range or use_since):
            raise ValueError("Provide start+end or since+duration")
        return self


def resolve_model(stage: str, tool: str) -> type[BaseModel] | None:
    key = (stage, tool)
    if key == ("acquire", "http"):
        return AcquireHttpArgs
    if key == ("acquire", "api"):
        return AcquireApiArgs
    if key == ("acquire", "thredds"):
        return AcquireThreddsArgs
    # Aliases for acquire
    if key == ("import", "http"):
        return AcquireHttpArgs
    if key == ("import", "api"):
        return AcquireApiArgs
    if key == ("import", "thredds"):
        return AcquireThreddsArgs
    if key == ("process", "convert-format"):
        return ProcessConvertFormatArgs
    if key == ("process", "decode-grib2"):
        return ProcessDecodeGrib2Args
    if key == ("process", "extract-variable"):
        return ProcessExtractVariableArgs
    if key == ("process", "reproject"):
        return ProcessReprojectArgs
    if key == ("process", "api-json"):
        return ProcessApiJsonArgs
    if key == ("process", "audio-transcode"):
        return ProcessAudioTranscodeArgs
    if key == ("process", "audio-metadata"):
        return ProcessAudioMetadataArgs
    if key == ("process", "video-transcode"):
        return ProcessVideoTranscodeArgs
    if key == ("visualize", "heatmap"):
        return VisualizeHeatmapArgs
    if key == ("visualize", "contour"):
        return VisualizeContourArgs
    if key == ("visualize", "animate"):
        return VisualizeAnimateArgs
    if key == ("visualize", "timeseries"):
        return VisualizeTimeSeriesArgs
    if key == ("visualize", "vector"):
        return VisualizeVectorArgs
    if key == ("visualize", "compose-video"):
        return VisualizeComposeVideoArgs
    if key == ("visualize", "interactive"):
        return VisualizeInteractiveArgs
    if key == ("visualize", "volume-atlas"):
        return VisualizeVolumeAtlasArgs
    if key == ("decimate", "local"):
        return DecimateLocalArgs
    if key == ("decimate", "s3"):
        return DecimateS3Args
    if key == ("decimate", "post"):
        return DecimatePostArgs
    if key == ("decimate", "ftp"):
        return DecimateFtpArgs
    # Alias for disseminate/export mapping to decimate schemas
    if key == ("disseminate", "local"):
        return DecimateLocalArgs
    if key == ("disseminate", "s3"):
        return DecimateS3Args
    if key == ("disseminate", "post"):
        return DecimatePostArgs
    if key == ("disseminate", "ftp"):
        return DecimateFtpArgs
    if key == ("acquire", "s3"):
        return AcquireS3Args
    if key == ("acquire", "ftp"):
        return AcquireFtpArgs
    if key == ("acquire", "http"):
        return AcquireHttpArgs
    # New skeleton domains
    if key == ("simulate", "sample"):
        return SimulateSampleArgs
    if key == ("decide", "optimize"):
        return DecideOptimizeArgs
    if key == ("narrate", "describe"):
        return NarrateDescribeArgs
    if key == ("narrate", "swarm"):
        return NarrateSwarmArgs
    if key == ("swarm", "run"):
        return SwarmRunArgs
    if key == ("verify", "evaluate"):
        return VerifyEvaluateArgs
    return None
