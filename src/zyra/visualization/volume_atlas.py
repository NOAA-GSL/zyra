# SPDX-License-Identifier: Apache-2.0
"""Pack a model's 3D field into a TerraViz volume atlas.

``heatmap --data-encoded`` writes one level of a field as value-exact
grayscale. A *volume* needs every level at once: the client ray-marches
a stack of tiles, so this writes the stack. For each timestep it

1. reads the source's ``.idx`` and fetches only the records it needs
   (the field and its geopotential height on every model level, the
   surface height, and optionally a near-surface record), by byte range
   for a URL;
2. gives every level a geometric height above ground from the model's
   own geopotential height (the plan's ``model-geopotential`` tier);
3. regrids, nearest neighbour, onto an equirectangular raster over the
   volume's box;
4. interpolates each column, linearly in height, onto fixed target
   heights above ground, never extrapolating above the model top;
5. normalises against a fixed ``vmin``/``vmax`` exactly as the luma
   writer does, so a volume and its 2D companion agree code for code;
6. packs the level tiles, with 8 px replicated gutters, into one or more
   frames of a fixed size, plus a static surface-elevation tile, and
   writes them as grayscale PNGs.

Beside the frames it writes the **layout sidecar** (where each tile
sits, what height it is, the box, the surface tile's range) and the same
palette + scale sidecar the 2D path writes. Both are the wire shapes
TerraViz's ``docs/protocol/VOLUME.md`` defines; its parser refuses a
layout it does not fully understand, so the rules here are deliberately
the parser's rules, checked before anything is fetched.

Design notes worth keeping:

- **Records are found by their** ``.idx`` **label** (``MASSDEN:12
  hybrid level``), not by eccodes' short names: eccodes has none for
  HRRR's smoke (``unknown``), and the label is what a pipeline author
  reads in the inventory anyway. A local input therefore needs its
  ``.idx`` beside it.
- **Select, then interpolate.** Nearest-neighbour regridding is a pure
  selection, so the vertical interpolation runs on the selected columns
  only: the same answer as interpolating the whole model grid first, at
  a fraction of the memory.
- **No extrapolation.** Above the model top a column is NaN, which
  encodes as 0, the transparent code. Below the lowest model level the
  column is completed from the near-surface record when one is given,
  else by holding the lowest level down; the layout's ``nearSurface``
  says which actually happened (a near-surface record that repeats the
  lowest level, as HRRR's ``8 m above ground`` smoke does, is ``held``).
- **The box is the volume's.** Every tile spans it, and TerraViz shows
  the volume only when the dataset's bounding box equals it exactly, so
  the publisher copies it from the layout rather than restating it.

See ``docs/VOLUMETRIC_DATA_PLAN.md`` and ``docs/VOLUMETRIC_PHASE4_PLAN.md``
(§4c) in the TerraViz repo.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

# --- the wire contract (mirrors TerraViz's src/types/volume-layout.ts) -----

#: Layout version this writes; TerraViz refuses any other.
VOLUME_LAYOUT_VERSION = 1
#: Longest layout, compact JSON, a reader takes.
VOLUME_LAYOUT_MAX_CHARS = 16_384
#: Frame shapes measured on devices; no other is accepted. 4096x2048 is
#: what TerraViz's publish step encodes today.
FRAME_SHAPES: dict[str, tuple[int, int]] = {
    "4096x2048": (4096, 2048),
    "8192x4096": (8192, 4096),
}
DEFAULT_FRAME = "4096x2048"
#: Slot pitches sit on the codec's 64-texel block grid.
TILE_PITCH_ALIGN = 64
#: Narrowest replicated gutter measured to keep a tile's edge clean.
MIN_TILE_GUTTER = 8
MAX_FRAMES_PER_STEP = 4
#: The planner's largest automatic grid side; ``grid`` can override it.
MAX_AUTO_GRID = 4
HEADER_BLOCK = 64
HEADER_BITS = 24
MAX_DEFAULT_EXAGGERATION = 1000
HEIGHT_SOURCES = ("model-geopotential", "hypsometric", "standard-atmosphere")
EXTINCTIONS = ("value", "palette")

#: The plan's fifteen target heights above ground (§The vertical
#: coordinate): dense near the ground, where smoke lives.
DEFAULT_HEIGHTS_M: tuple[float, ...] = (
    0,
    100,
    250,
    500,
    1000,
    1500,
    2000,
    2500,
    3000,
    4000,
    5000,
    6000,
    8000,
    10000,
    12000,
)

#: Standard gravity, against which GRIB's geopotential height is defined.
G0 = 9.80665
#: The surface tile's range is rounded out to this many metres, so a
#: range read back from the layout is a round number.
SURFACE_RANGE_STEP_M = 100.0

_FRAME_EXT_RE = re.compile(r"\.(png|jpe?g|webp)$", re.IGNORECASE)


# --- the .idx inventory -------------------------------------------------------


@dataclass(frozen=True)
class IdxRecord:
    """One GRIB message, located by its ``.idx`` line.

    ``end`` is exclusive: the next record's offset, or ``None`` for the
    last record (read to the end of the file).
    """

    number: str
    offset: int
    end: int | None
    var: str
    level: str

    @property
    def label(self) -> str:
        return f"{self.var}:{self.level}"


def parse_idx(lines: Sequence[str]) -> list[IdxRecord]:
    """Parse wgrib2-style ``.idx`` lines (``n:offset:d=...:VAR:LEVEL:...``)."""
    rows = []
    for line in lines:
        if not line.strip():
            continue
        parts = line.split(":")
        if len(parts) < 5:
            raise ValueError(f"not a GRIB .idx line: {line!r}")
        try:
            offset = int(parts[1])
        except ValueError as exc:
            raise ValueError(f"not a GRIB .idx line: {line!r}") from exc
        rows.append((parts[0], offset, parts[3], parts[4]))
    out = []
    for i, (number, offset, var, level) in enumerate(rows):
        end = None
        # Sub-messages share their parent's offset; the next record that
        # starts further on bounds this one.
        for _, nxt, _, _ in rows[i + 1 :]:
            if nxt > offset:
                end = nxt
                break
        out.append(IdxRecord(number, offset, end, var, level))
    return out


#: Level families the field can be on: the ``.idx`` spelling, and the
#: eccodes ``typeOfLevel`` the decoded message must carry.
LEVEL_KINDS: dict[str, tuple[re.Pattern[str], str]] = {
    "hybrid": (re.compile(r"^(\d+) hybrid level$"), "hybrid"),
    "isobaric": (re.compile(r"^(\d+(?:\.\d+)?) mb$"), "isobaric"),
}


@dataclass(frozen=True)
class Selection:
    """The records one timestep needs, by role."""

    level_kind: str
    levels: tuple[str, ...]
    field: tuple[IdxRecord, ...]
    height: tuple[IdxRecord, ...]
    surface: IdxRecord
    near_surface: IdxRecord | None = None
    near_surface_m: float | None = None

    def records(self) -> list[IdxRecord]:
        """Every record to fetch, once each, in file order."""
        seen: dict[int, IdxRecord] = {}
        for rec in (*self.field, *self.height, self.surface, self.near_surface):
            if rec is not None:
                seen[rec.offset] = rec
        return [seen[k] for k in sorted(seen)]


_ABOVE_GROUND_RE = re.compile(r"^(\d+(?:\.\d+)?) m above ground$")


def _split_label(label: str, flag: str) -> tuple[str, str]:
    var, sep, level = label.partition(":")
    if not sep or not var or not level:
        raise ValueError(
            f"{flag} takes a record label VAR:LEVEL as the .idx writes it "
            f"(e.g. 'HGT:surface'), not {label!r}"
        )
    return var, level


def select_records(
    records: Sequence[IdxRecord],
    *,
    var: str,
    height_var: str = "HGT",
    surface: str = "HGT:surface",
    near_surface: str | None = None,
    level_type: str | None = None,
) -> Selection:
    """Pick the field, its heights, the surface and near-surface records.

    The field's levels are every ``VAR:N hybrid level`` (or ``VAR:N mb``)
    record; each must have a ``height_var`` record on the same level, or
    the height of that level is unknown and the column cannot be placed.
    ``level_type`` picks the family when a file carries both.
    """
    for rec in records:
        if "." in rec.number and rec.var in (var, height_var):
            raise ValueError(
                f"record {rec.number} ({rec.label}) is a GRIB sub-message; "
                "sub-messages are not supported"
            )
    kinds = [level_type] if level_type else list(LEVEL_KINDS)
    if level_type and level_type not in LEVEL_KINDS:
        raise ValueError(
            f"--level-type must be one of {', '.join(LEVEL_KINDS)} (got {level_type!r})"
        )
    found: dict[str, tuple[dict[str, IdxRecord], dict[str, IdxRecord]]] = {}
    for kind in kinds:
        rx = LEVEL_KINDS[kind][0]
        fields = {r.level: r for r in records if r.var == var and rx.match(r.level)}
        heights = {
            r.level: r for r in records if r.var == height_var and rx.match(r.level)
        }
        if len(fields) >= 2:
            found[kind] = (fields, heights)
    if not found:
        raise ValueError(
            f"no {var} records on two or more model levels in the inventory "
            f"(looked for {' / '.join(kinds)} levels)"
        )
    if len(found) > 1:
        raise ValueError(
            f"{var} is on both {' and '.join(found)} levels; "
            "say which with --level-type"
        )
    (kind, (fields, heights)) = next(iter(found.items()))
    missing = [lv for lv in fields if lv not in heights]
    if missing:
        raise ValueError(
            f"{len(missing)} {var} level(s) have no {height_var} on the same level "
            f"(first: {missing[0]!r}); every level needs a geopotential height"
        )
    levels = tuple(sorted(fields, key=lambda lv: fields[lv].offset))

    s_var, s_level = _split_label(surface, "--surface-height")
    surf = [r for r in records if r.var == s_var and r.level == s_level]
    if len(surf) != 1:
        raise ValueError(
            f"expected one {surface} record in the inventory, found {len(surf)}"
        )

    near_rec = None
    near_m = None
    if near_surface:
        n_var, n_level = _split_label(near_surface, "--near-surface")
        m = _ABOVE_GROUND_RE.match(n_level)
        if not m:
            raise ValueError(
                f"--near-surface must be a record 'N m above ground' "
                f"(got {near_surface!r}): its height is read from the label"
            )
        near = [r for r in records if r.var == n_var and r.level == n_level]
        if len(near) != 1:
            raise ValueError(
                f"expected one {near_surface} record in the inventory, found {len(near)}"
            )
        near_rec = near[0]
        near_m = float(m.group(1))

    return Selection(
        level_kind=kind,
        levels=levels,
        field=tuple(fields[lv] for lv in levels),
        height=tuple(heights[lv] for lv in levels),
        surface=surf[0],
        near_surface=near_rec,
        near_surface_m=near_m,
    )


# --- fetching -------------------------------------------------------------------


def is_remote(src: str) -> bool:
    return src.startswith(("http://", "https://", "s3://"))


def read_inventory(src: str, *, unsigned: bool = False) -> list[IdxRecord]:
    """The source's ``.idx`` records: fetched beside a URL, read beside a path."""
    if src.startswith(("http://", "https://")):
        from zyra.connectors.backends import http as http_backend

        try:
            return parse_idx(http_backend.get_idx_lines(src))
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"could not read {src}.idx: {exc}") from exc
    if src.startswith("s3://"):
        from zyra.connectors.backends import s3 as s3_backend

        try:
            return parse_idx(s3_backend.get_idx_lines(src, unsigned=unsigned))
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"could not read {src}.idx: {exc}") from exc
    from zyra.utils.grib import ensure_idx_path

    idx = Path(ensure_idx_path(src))
    if not Path(src).is_file():
        raise ValueError(f"input not found: {src}")
    if not idx.is_file():
        raise ValueError(
            f"{src} has no .idx beside it ({idx.name}): records are found by their "
            "inventory label, so a local file needs one (wgrib2 -s FILE > FILE.idx)"
        )
    return parse_idx(idx.read_text(encoding="utf-8").splitlines())


def split_grib2(blob: bytes) -> list[bytes]:
    """Split concatenated GRIB2 messages by their own declared lengths.

    Bytes between messages (padding an ``.idx`` range can include) are
    skipped; a message that is truncated, not edition 2, or does not end
    in ``7777`` is an error rather than a guess.
    """
    out = []
    pos = blob.find(b"GRIB")
    while pos >= 0:
        if len(blob) < pos + 16:
            raise ValueError("truncated GRIB message header")
        if blob[pos + 7] != 2:
            raise ValueError(f"GRIB edition {blob[pos + 7]} message; GRIB2 only")
        length = int.from_bytes(blob[pos + 8 : pos + 16], "big")
        if length < 16 or pos + length > len(blob):
            raise ValueError("truncated GRIB2 message")
        if blob[pos + length - 4 : pos + length] != b"7777":
            raise ValueError("GRIB2 message does not end in 7777")
        out.append(blob[pos : pos + length])
        pos = blob.find(b"GRIB", pos + length)
    return out


def fetch_messages(
    src: str, records: Sequence[IdxRecord], *, unsigned: bool = False
) -> list[bytes]:
    """One GRIB2 message per record, in the order of ``records``.

    A URL is fetched by byte range (only these records cross the
    network); a local file is sliced at the ``.idx`` offsets.
    """
    ordered = sorted(records, key=lambda r: r.offset)
    if is_remote(src):
        from zyra.utils.io_utils import read_bytes_any

        pattern = "^(?:" + "|".join(re.escape(r.number) for r in ordered) + "):"
        try:
            blob = read_bytes_any(src, idx_pattern=pattern, unsigned=unsigned)
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc
        msgs = split_grib2(blob)
    else:
        msgs = []
        with Path(src).open("rb") as fh:
            for rec in ordered:
                fh.seek(rec.offset)
                chunk = fh.read() if rec.end is None else fh.read(rec.end - rec.offset)
                got = split_grib2(chunk) if chunk.startswith(b"GRIB") else []
                if not got:
                    raise ValueError(
                        f"{src}: no GRIB2 message at offset {rec.offset} "
                        f"({rec.label}); does the .idx belong to this file?"
                    )
                msgs.append(got[0])
    if len(msgs) != len(ordered):
        raise ValueError(
            f"{src}: fetched {len(msgs)} GRIB2 messages for {len(ordered)} records"
        )
    by_offset = {rec.offset: msg for rec, msg in zip(ordered, msgs, strict=True)}
    return [by_offset[rec.offset] for rec in records]


# --- decoding -------------------------------------------------------------------


@dataclass
class Decoded:
    """One decoded message: flat values (NaN where missing) and its grid."""

    values: np.ndarray
    grid_key: str
    shape: tuple[int, int]
    step: float
    type_of_level: str
    level: float
    lat: np.ndarray | None = None
    lon: np.ndarray | None = None


def decode_message(msg: bytes, *, coords: bool = False) -> Decoded:
    """Decode one GRIB2 message with eccodes.

    ``step`` is the packing's quantisation step (``2^E / 10^D``), what
    two values must differ by to be different numbers in the file.
    ``shape`` is the grid as stored (rows of consecutive points), so the
    flat arrays reshape to it for neighbour arithmetic.
    """
    try:
        import eccodes as ec
    except Exception as exc:  # RuntimeError when the library is missing
        raise ValueError(
            f"volume-atlas needs eccodes to decode GRIB2 ({exc}); "
            "install the processing extra"
        ) from exc
    gid = ec.codes_new_from_message(msg)
    try:

        def key(name: str, default: Any = 0) -> Any:
            return (
                ec.codes_get(gid, name) if ec.codes_is_defined(gid, name) else default
            )

        if key("alternativeRowScanning"):
            raise ValueError("grids with alternating row scanning are not supported")
        if not (ec.codes_is_defined(gid, "Ni") and ec.codes_is_defined(gid, "Nj")):
            raise ValueError("only structured (Ni x Nj) grids are supported")
        ni, nj = ec.codes_get(gid, "Ni"), ec.codes_get(gid, "Nj")
        if ni in (None, 0, ec.CODES_MISSING_LONG) or nj in (None, 0):
            raise ValueError("only structured (Ni x Nj) grids are supported")
        shape = (ni, nj) if key("jPointsAreConsecutive") else (nj, ni)
        vals = ec.codes_get_values(gid).astype(np.float32)
        if vals.size != ni * nj:
            raise ValueError(f"expected {ni * nj} values, got {vals.size}")
        if ec.codes_get(gid, "bitmapPresent"):
            vals[vals == ec.codes_get(gid, "missingValue")] = np.nan
        e, d = key("binaryScaleFactor"), key("decimalScaleFactor")
        out = Decoded(
            values=vals,
            grid_key=str(ec.codes_get(gid, "md5GridSection")),
            shape=shape,
            step=float(2.0**e / 10.0**d),
            type_of_level=str(ec.codes_get(gid, "typeOfLevel")),
            level=float(ec.codes_get(gid, "level", ktype=float)),
        )
        if coords:
            out.lat = np.asarray(ec.codes_get_array(gid, "latitudes"), np.float64)
            out.lon = np.asarray(ec.codes_get_array(gid, "longitudes"), np.float64)
        return out
    finally:
        ec.codes_release(gid)


def check_level(rec: IdxRecord, dec: Decoded) -> None:
    """Refuse a message whose own level disagrees with its ``.idx`` label.

    The ``.idx`` is how records are found, so a stale or mismatched one
    would put the wrong field at the wrong height without a sound; the
    decoded message's level is the cross-check. Labels of a shape this
    does not know are not checked.
    """
    want: tuple[str, float | None] | None = None
    if m := LEVEL_KINDS["hybrid"][0].match(rec.level):
        want = ("hybrid", float(m.group(1)))
    elif LEVEL_KINDS["isobaric"][0].match(rec.level):
        want = ("isobaric", None)
    elif rec.level == "surface":
        want = ("surface", None)
    elif m := _ABOVE_GROUND_RE.match(rec.level):
        want = ("heightAboveGround", float(m.group(1)))
    if want is None:
        return
    kind, level = want
    ok = dec.type_of_level.startswith(kind)
    if ok and level is not None:
        ok = math.isclose(dec.level, level)
    if not ok:
        raise ValueError(
            f"record {rec.number} is labelled {rec.label!r} but decodes as "
            f"{dec.type_of_level} {dec.level:g}; does the .idx belong to this file?"
        )


# --- geopotential -> geometric height ------------------------------------------


def normal_gravity(lat_deg: np.ndarray | float) -> np.ndarray | float:
    """Normal gravity at sea level, Smithsonian Meteorological Tables, m s^-2."""
    phi = np.radians(lat_deg)
    s2 = np.sin(phi) ** 2
    s2_2 = np.sin(2 * phi) ** 2
    return 9.780356 * (1 + 0.0052885 * s2 - 0.0000059 * s2_2)


def effective_radius(lat_deg: np.ndarray | float) -> np.ndarray | float:
    """The radius that makes gravity fall off correctly with height,
    Smithsonian Meteorological Tables, m."""
    phi = np.radians(lat_deg)
    gamma = normal_gravity(lat_deg)
    return (
        2 * gamma / (3.085462e-6 + 2.27e-9 * np.cos(2 * phi) - 2e-12 * np.cos(4 * phi))
    )


def geometric_height(
    geopotential_m: np.ndarray | float, lat_deg: np.ndarray | float
) -> np.ndarray | float:
    """``z = R Z / ((gamma / g0) R - Z)``, the plan's latitude-dependent form.

    At Z = 12 km it adds about 55 m at the equator and 23 m at 45 degrees,
    and takes about 9 m off at the poles: small against the levels'
    spacing, but a fixed bias otherwise, and free to remove.
    """
    r = effective_radius(lat_deg)
    gamma = normal_gravity(lat_deg)
    return r * geopotential_m / ((gamma / G0) * r - geopotential_m)


# --- regridding -----------------------------------------------------------------


def _unit_vectors(lat_deg: np.ndarray, lon_deg: np.ndarray) -> np.ndarray:
    la, lo = np.radians(lat_deg), np.radians(lon_deg)
    c = np.cos(la)
    return np.stack([c * np.cos(lo), c * np.sin(lo), np.sin(la)], axis=-1)


def box_width_deg(box: dict[str, float]) -> float:
    """East of ``w`` to ``e``, across the antimeridian when ``e < w``."""
    w = box["e"] - box["w"]
    return w if w > 0 else w + 360


def auto_box(lat: np.ndarray, lon: np.ndarray) -> dict[str, float]:
    """The source's extent rounded out to whole degrees.

    Longitudes are read in (-180, 180]; a grid that spans 359 degrees or
    more is the whole globe. A regional grid that crosses the
    antimeridian is not detected; pass an extent for one.
    """
    finite = np.isfinite(lat) & np.isfinite(lon)
    la, lo = lat[finite], ((lon[finite] + 180.0) % 360.0) - 180.0
    if la.size == 0:
        raise ValueError("the source grid has no finite coordinates")
    s = max(-90.0, math.floor(float(la.min())))
    n = min(90.0, math.ceil(float(la.max())))
    w, e = math.floor(float(lo.min())), math.ceil(float(lo.max()))
    if e - w >= 359:
        w, e = -180.0, 180.0
    return {"n": float(n), "s": float(s), "w": float(w), "e": float(e)}


def check_box(box: dict[str, float]) -> None:
    """The box rules a reader applies (``parseBox``)."""
    n, s, w, e = (float(box[k]) for k in ("n", "s", "w", "e"))
    if not all(math.isfinite(v) for v in (n, s, w, e)):
        raise ValueError("the volume's box must be finite")
    if not (s >= -90 and n <= 90 and n > s):
        raise ValueError(
            f"the volume's box needs -90 <= south < north <= 90 (got {s}, {n})"
        )
    if abs(w) > 360 or abs(e) > 360 or w == e:
        raise ValueError(f"the volume's box has no width (west {w}, east {e})")
    if not (0 < box_width_deg(box) <= 360):
        raise ValueError(
            f"the volume's box is wider than the globe (west {w}, east {e})"
        )


def texel_centers(box: dict[str, float], width: int, height: int):
    """Latitude/longitude of each raster texel's centre, row 0 north."""
    lon = box["w"] + (np.arange(width) + 0.5) * box_width_deg(box) / width
    lat = box["n"] - (np.arange(height) + 0.5) * (box["n"] - box["s"]) / height
    return np.meshgrid(lat, lon, indexing="ij")


class NearestRegridder:
    """Nearest-neighbour from any structured grid onto the volume's raster.

    Grid-agnostic: neighbours are found on the sphere (a KD-tree of unit
    vectors), so Lambert, polar-stereographic and lat-lon sources alike
    need nothing but their coordinates.

    A raster texel farther from its nearest source point than 0.55 of
    that point's cell diagonal is outside the source's domain and stays
    NaN, rather than smearing the domain's edge across the box. Inside a
    cell no point is farther than half the diagonal from a corner, so the
    extra tenth is margin for curved, uneven cells. On HRRR at 1008x496
    it masks no texel the TerraViz spike's grid-index regridder filled,
    and fills 249 (of 500,000) along the domain's edge that it masked.
    """

    def __init__(
        self,
        lat: np.ndarray,
        lon: np.ndarray,
        shape: tuple[int, int],
        box: dict[str, float],
        width: int,
        height: int,
    ) -> None:
        try:
            from scipy.spatial import cKDTree
        except Exception as exc:
            raise ValueError(
                f"volume-atlas needs scipy to regrid ({exc}); install the "
                "processing extra"
            ) from exc
        self.width, self.height = width, height
        src = _unit_vectors(lat, lon)
        tree = cKDTree(src.reshape(-1, 3))
        tlat, tlon = texel_centers(box, width, height)
        dist, idx = tree.query(_unit_vectors(tlat, tlon).reshape(-1, 3))
        reach = 0.55 * _cell_diagonals(src.reshape(*shape, 3)).reshape(-1)[idx]
        self.valid = dist <= reach
        self.index = idx[self.valid]
        self.lat = lat.reshape(-1)[self.index]

    @property
    def columns(self) -> int:
        return int(self.index.size)

    def sample(self, values: np.ndarray) -> np.ndarray:
        """The source values at the raster's in-domain texels, ``(T,)``."""
        return values.reshape(-1)[self.index]

    def to_raster(self, columns: np.ndarray) -> np.ndarray:
        """Sampled columns back onto the ``(height, width)`` raster, NaN outside."""
        out = np.full(self.width * self.height, np.nan, np.float32)
        out[self.valid] = columns
        return out.reshape(self.height, self.width)


def _cell_diagonals(xyz: np.ndarray) -> np.ndarray:
    """Per grid point, the chord length of the larger cell diagonal around it."""

    def spacing(axis: int) -> np.ndarray:
        d = np.linalg.norm(np.diff(xyz, axis=axis), axis=-1)
        pad_before = [(0, 0)] * 2
        pad_after = [(0, 0)] * 2
        pad_before[axis] = (1, 0)
        pad_after[axis] = (0, 1)
        before = np.pad(d, pad_before, mode="edge")
        after = np.pad(d, pad_after, mode="edge")
        return np.maximum(before, after)

    if min(xyz.shape[:2]) < 2:
        raise ValueError("the source grid needs at least 2 points on each axis")
    return np.hypot(spacing(0), spacing(1))


# --- onto heights above ground -------------------------------------------------


def interpolate_columns(
    values: np.ndarray,
    heights: np.ndarray,
    targets: Sequence[float],
    *,
    near_surface: np.ndarray | None = None,
    near_surface_m: float | None = None,
) -> np.ndarray:
    """Linear in height, per column, onto ``targets`` metres above ground.

    ``values`` and ``heights`` are ``(levels, columns)`` with levels
    ordered upward. A level is usable in a column where both are finite
    and the height is not below ground (an isobaric level under a
    mountain). Usable heights must rise with the level index, or the
    column has no single height for a level and this refuses.

    - Between usable levels: linear.
    - Above the top usable level: NaN, never extrapolated (a target
      exactly at the top takes the top's value).
    - Below the lowest usable level: the near-surface value when one is
      given (held below its own height, interpolated up to the lowest
      level above it), else the lowest level's value held down.
    - A column with no usable level: NaN.
    """
    values = np.asarray(values, np.float32)
    heights = np.asarray(heights, np.float32)
    if values.shape != heights.shape or values.ndim != 2:
        raise ValueError("values and heights must both be (levels, columns)")
    usable = np.isfinite(values) & np.isfinite(heights) & (heights >= 0)
    z = np.where(usable, heights, np.nan)

    # Rising with level: compare each usable height with the highest
    # usable height below it.
    below = np.fmax.accumulate(np.where(usable, z, -np.inf), axis=0)
    prev = np.concatenate([np.full((1, z.shape[1]), -np.inf, np.float32), below[:-1]])
    bad = usable & (z <= prev)
    if bad.any():
        lv, col = np.argwhere(bad)[0]
        raise ValueError(
            f"model level heights do not rise with level index (level {lv} at "
            f"column {col}: {z[lv, col]:.1f} m, not above {prev[lv, col]:.1f} m)"
        )

    n_levels, n_cols = values.shape
    cols = np.arange(n_cols)
    any_usable = usable.any(axis=0)
    out = np.full((len(targets), n_cols), np.nan, np.float32)
    for t, h in enumerate(targets):
        h = float(h)
        le = usable & (z <= h)
        gt = usable & (z > h)
        has_lo, has_hi = le.any(axis=0), gt.any(axis=0)
        lo = n_levels - 1 - np.argmax(le[::-1], axis=0)
        hi = np.argmax(gt, axis=0)
        z_lo, v_lo = z[lo, cols], values[lo, cols]
        z_hi, v_hi = z[hi, cols], values[hi, cols]
        # Columns without both brackets compute NaN here and are
        # replaced below.
        with np.errstate(invalid="ignore", divide="ignore"):
            w = (h - z_lo) / (z_hi - z_lo)
            between = v_lo + w * (v_hi - v_lo)
        row = np.where(has_lo & has_hi, between, np.nan)
        # At or above the top usable level: only an exact hit is defined.
        row = np.where(has_lo & ~has_hi & (z_lo == h), v_lo, row)
        # Below the lowest usable level.
        under = has_hi & ~has_lo
        if near_surface is not None and near_surface_m is not None:
            ns = np.asarray(near_surface, np.float32)
            if h <= near_surface_m:
                fill = ns
            else:
                with np.errstate(invalid="ignore", divide="ignore"):
                    wn = (h - near_surface_m) / (z_hi - near_surface_m)
                    fill = ns + wn * (v_hi - ns)
            fill = np.where(np.isfinite(ns), fill, v_hi)
        else:
            fill = v_hi
        row = np.where(under, fill, row)
        out[t] = np.where(any_usable, row, np.nan)
    return out


# --- the packing plan --------------------------------------------------------------


@dataclass(frozen=True)
class AtlasPlan:
    """Where every tile of a timestep goes."""

    frame: tuple[int, int]
    frames_per_step: int
    grid: tuple[int, int]
    pitch: tuple[int, int]
    gutter: int
    level_slots: tuple[tuple[int, int], ...]
    surface_slot: tuple[int, int]
    header: tuple[int, int] | None

    @property
    def raster(self) -> tuple[int, int]:
        """The field's raster, ``(width, height)``, gutters excluded."""
        return (self.pitch[0] - 2 * self.gutter, self.pitch[1] - 2 * self.gutter)

    def slot_origin(self, slot: int) -> tuple[int, int]:
        cols = self.grid[0]
        return ((slot % cols) * self.pitch[0], (slot // cols) * self.pitch[1])


def parse_grid(text: str | None) -> tuple[int, int] | None:
    if text is None:
        return None
    m = re.fullmatch(r"([1-9]\d*)x([1-9]\d*)", str(text).strip().lower())
    if not m:
        raise ValueError(f"--grid takes COLSxROWS (e.g. 4x4), not {text!r}")
    return int(m.group(1)), int(m.group(2))


def plan_atlas(
    levels: int,
    *,
    frame: str = DEFAULT_FRAME,
    gutter: int = MIN_TILE_GUTTER,
    frames_per_step: int | None = None,
    grid: tuple[int, int] | None = None,
) -> AtlasPlan:
    """Choose frames per timestep, grid and pitch for ``levels`` tiles + surface.

    Takes the fewest frames per timestep whose busiest frame fits a grid
    (``grid``, or the smallest square up to 4x4), because every extra
    frame costs the client a frame of latency and a header. Level ``i``
    goes in frame ``i mod F`` (each frame a complete, coarser volume), the
    surface tile in the frame with the fewest levels. The pitch is the
    frame split by the grid and rounded down to the 64-texel block grid,
    leaving a 64-texel strip at the bottom for the header when ``F > 1``.
    """
    if frame not in FRAME_SHAPES:
        raise ValueError(
            f"--frame must be one of {', '.join(FRAME_SHAPES)} (got {frame!r}): "
            "the frame shapes TerraViz has measured"
        )
    width, height = FRAME_SHAPES[frame]
    if not isinstance(gutter, int) or gutter < MIN_TILE_GUTTER:
        raise ValueError(f"--gutter must be an integer of at least {MIN_TILE_GUTTER}")
    if levels < 2:
        raise ValueError("a volume needs at least two levels")
    if frames_per_step is not None and not 1 <= frames_per_step <= MAX_FRAMES_PER_STEP:
        raise ValueError(f"--frames-per-step must be 1 to {MAX_FRAMES_PER_STEP}")
    candidates = (
        [frames_per_step] if frames_per_step else range(1, MAX_FRAMES_PER_STEP + 1)
    )
    reasons = []
    for f in candidates:
        if levels < f:
            reasons.append(f"{f} frame(s): fewer levels than frames")
            continue
        counts = [len(range(j, levels, f)) for j in range(f)]
        lightest = counts.index(min(counts))
        busiest = max(c + (j == lightest) for j, c in enumerate(counts))
        if grid is not None:
            cols, rows = grid
            if cols * rows < busiest:
                reasons.append(f"{f} frame(s): {busiest} tiles in a {cols}x{rows} grid")
                continue
        else:
            side = math.ceil(math.sqrt(busiest))
            if side > MAX_AUTO_GRID:
                reasons.append(f"{f} frame(s): {busiest} tiles need more than 4x4")
                continue
            cols = rows = side
        usable_h = height - HEADER_BLOCK if f > 1 else height
        pitch_w = (width // cols) // TILE_PITCH_ALIGN * TILE_PITCH_ALIGN
        pitch_h = (usable_h // rows) // TILE_PITCH_ALIGN * TILE_PITCH_ALIGN
        if pitch_w <= 2 * gutter or pitch_h <= 2 * gutter:
            reasons.append(f"{f} frame(s): a {cols}x{rows} grid leaves no raster")
            continue
        level_slots = tuple((i % f, i // f) for i in range(levels))
        surface_slot = (lightest, counts[lightest])
        header = (0, height - HEADER_BLOCK) if f > 1 else None
        return AtlasPlan(
            frame=(width, height),
            frames_per_step=f,
            grid=(cols, rows),
            pitch=(pitch_w, pitch_h),
            gutter=gutter,
            level_slots=level_slots,
            surface_slot=surface_slot,
            header=header,
        )
    raise ValueError(
        f"{levels} levels and a surface tile do not fit a {frame} atlas ("
        + "; ".join(reasons)
        + "): use fewer --heights, or set --grid / --frames-per-step"
    )


# --- frames -------------------------------------------------------------------------


def header_bits(step: int, frame: int) -> list[int]:
    """The header's bits, least significant first, 1 white and 0 black.

    ``step & 0xFFFF | (frame & 0xF) << 16 | check << 20``, where the
    check is the complement of the sum of the step's four nibbles and the
    frame: TerraViz's ``encodeVolumeHeader``, bit for bit.
    """
    s = step & 0xFFFF
    check = (
        ~(
            (s & 0xF)
            + ((s >> 4) & 0xF)
            + ((s >> 8) & 0xF)
            + ((s >> 12) & 0xF)
            + (frame & 0xF)
        )
        & 0xF
    )
    word = s | ((frame & 0xF) << 16) | (check << 20)
    return [(word >> b) & 1 for b in range(HEADER_BITS)]


def pack_frames(
    plan: AtlasPlan,
    level_codes: Sequence[np.ndarray],
    surface_codes: np.ndarray,
    step: int,
) -> list[np.ndarray]:
    """One timestep's frames, ``(height, width)`` uint8 each.

    Each raster sits ``gutter`` texels in from its slot's top-left, its
    edge texels replicated outward to fill the slot, so a sample that a
    filter or a codec block drags across the edge reads the edge's own
    value rather than a neighbour's. Unused texels are 0.
    """
    if len(level_codes) != len(plan.level_slots):
        raise ValueError(
            f"{len(level_codes)} level tiles for {len(plan.level_slots)} slots"
        )
    rw, rh = plan.raster
    pw, ph = plan.pitch
    g = plan.gutter
    width, height = plan.frame
    frames = [np.zeros((height, width), np.uint8) for _ in range(plan.frames_per_step)]
    tiles = [*zip(plan.level_slots, level_codes, strict=True)]
    tiles.append((plan.surface_slot, surface_codes))
    for (fr, slot), codes in tiles:
        if codes.shape != (rh, rw):
            raise ValueError(
                f"tile is {codes.shape[::-1]}, the plan's raster {rw}x{rh}"
            )
        x, y = plan.slot_origin(slot)
        pad = ((g, ph - rh - g), (g, pw - rw - g))
        frames[fr][y : y + ph, x : x + pw] = np.pad(codes, pad, mode="edge")
    if plan.header is not None:
        hx, hy = plan.header
        for fr, img in enumerate(frames):
            for b, bit in enumerate(header_bits(step, fr)):
                x0 = hx + b * HEADER_BLOCK
                img[hy : hy + HEADER_BLOCK, x0 : x0 + HEADER_BLOCK] = 255 * bit
    return frames


# --- the layout and the publish rules ----------------------------------------------


def surface_range(elev: np.ndarray) -> tuple[float, float]:
    """The surface tile's range: finite elevations rounded out to 100 m."""
    finite = elev[np.isfinite(elev)]
    if finite.size == 0:
        return 0.0, SURFACE_RANGE_STEP_M
    lo = math.floor(float(finite.min()) / SURFACE_RANGE_STEP_M) * SURFACE_RANGE_STEP_M
    hi = math.ceil(float(finite.max()) / SURFACE_RANGE_STEP_M) * SURFACE_RANGE_STEP_M
    if hi <= lo:
        hi = lo + SURFACE_RANGE_STEP_M
    return float(lo), float(hi)


def build_layout(
    plan: AtlasPlan,
    box: dict[str, float],
    heights_m: Sequence[float],
    *,
    height_source: str = "model-geopotential",
    near_surface: str | None = None,
    surface: tuple[float, float] | None = None,
    default_exaggeration: float | None = None,
    extinction: str | None = None,
) -> dict[str, Any]:
    """The layout sidecar, in the key order ``docs/protocol/VOLUME.md`` shows."""
    rw, rh = plan.raster

    def at(ref: tuple[int, int]) -> dict[str, int]:
        return {"frame": ref[0], "slot": ref[1]}

    layout: dict[str, Any] = {
        "version": VOLUME_LAYOUT_VERSION,
        "box": {k: float(box[k]) for k in ("n", "s", "w", "e")},
        "frame": {"width": plan.frame[0], "height": plan.frame[1]},
        "framesPerStep": plan.frames_per_step,
        "grid": {"cols": plan.grid[0], "rows": plan.grid[1]},
        "tile": {
            "width": rw,
            "height": rh,
            "gutter": plan.gutter,
            "pitch": {"width": plan.pitch[0], "height": plan.pitch[1]},
        },
        "projection": "equirect",
        "levels": [
            {"heightM": float(h), "at": at(ref)}
            for h, ref in zip(heights_m, plan.level_slots, strict=True)
        ],
        "verticalDatum": "agl",
        "heightSource": height_source,
    }
    if near_surface is not None:
        layout["nearSurface"] = near_surface
    if surface is not None:
        layout["surfaceTile"] = {
            "at": at(plan.surface_slot),
            "vmin": float(surface[0]),
            "vmax": float(surface[1]),
        }
    if plan.header is not None:
        layout["header"] = {
            "x": plan.header[0],
            "y": plan.header[1],
            "blocks": HEADER_BITS,
        }
    if default_exaggeration is not None:
        layout["defaultExaggeration"] = float(default_exaggeration)
    if extinction is not None:
        layout["extinction"] = extinction
    return layout


def layout_json(layout: dict[str, Any]) -> str:
    """Compact JSON, refused if longer than a reader takes."""
    text = json.dumps(layout, separators=(",", ":"))
    if len(text) > VOLUME_LAYOUT_MAX_CHARS:
        raise ValueError(
            f"the layout is {len(text)} characters; readers take at most "
            f"{VOLUME_LAYOUT_MAX_CHARS}"
        )
    return text


def check_heights(heights_m: Sequence[float]) -> list[float]:
    out = [float(h) for h in heights_m]
    if len(out) < 2:
        raise ValueError("--heights needs at least two heights")
    if any(not math.isfinite(h) or h < 0 for h in out):
        raise ValueError("--heights are metres above ground: finite and not negative")
    if any(b <= a for a, b in zip(out, out[1:], strict=False)):
        raise ValueError("--heights must rise strictly")
    return out


# The units rule is TerraViz's (isMixingRatioUnit in src/types/volume-wire.ts),
# ported so a run refuses here, before it fetches anything, rather than at
# publish.
_MASS_TOKEN_RE = re.compile(r"^(?:da|[QRYZEPTGMkhdcmuµμnpfazyrq])?g$")
_MOLE_TOKEN_RE = re.compile(r"^(?:da|[QRYZEPTGMkhdcmuµμnpfazyrq])?mol$")
_FACTOR_RE = re.compile(r"^([A-Za-zµμ]+)(-?\d+)?$")
_PARTS_PER_RE = re.compile(r"^pp[mbtq][vm]?$")
_UNITS_MAX_READ = 128


def is_mixing_ratio_unit(units: str) -> bool:
    """Whether ``units`` is an amount per mass of air (a mixing ratio).

    A mass per mass (``ug/kg``, ``kg kg**-1``), an amount per mass or per
    amount (``mol kg-1``, ``mol mol-1``), a bare per mass (``kg-1``), or a
    parts-per notation (``ppb``, ``ppmv``). A string this cannot read in
    full is not one, so an unusual spelling passes rather than being
    refused on a guess.
    """
    if len(units) > _UNITS_MAX_READ:
        return False
    text = re.sub(r"\([^()]*\)", " ", units)
    text = text.replace("⁻", "-")
    text = re.sub(r"[¹²³]", lambda m: str("¹²³".index(m.group(0)) + 1), text)
    text = re.sub(r"\*\*|\^", "", text).strip()
    if _PARTS_PER_RE.match(text.lower()):
        return True
    if text.count("/") > 1:
        return False
    parts = text.split("/") if "/" in text else [text]
    mass = mole = 0
    up = down = per_mass = False
    for p, part in enumerate(parts):
        factors = [f for f in re.split(r"[\s·*.]+", part) if f]
        if not factors:
            return False
        for factor in factors:
            m = _FACTOR_RE.match(factor)
            if not m:
                return False
            exponent = (1 if m.group(2) is None else int(m.group(2))) * (
                1 if p == 0 else -1
            )
            if exponent == 0:
                continue
            if _MASS_TOKEN_RE.match(m.group(1)):
                mass += exponent
                if exponent < 0:
                    per_mass = True
            elif _MOLE_TOKEN_RE.match(m.group(1)):
                mole += exponent
            else:
                return False
            if exponent > 0:
                up = True
            else:
                down = True
    return per_mass or (up and down and mass == 0 and mole == 0)


def extinction_problem(
    extinction: str | None, vmin: float, vmax: float, units: str | None
) -> str | None:
    """Why a ``value`` volume's scale or units cannot be published, or None.

    A ``value`` volume draws opacity in proportion to the value, so its
    scale must rise from 0 and its value must be an amount per volume of
    air: a mixing ratio over-draws aloft by the fall in air density
    (about 2x at 6 km, 4x at 12 km). TerraViz refuses both at publish.
    """
    if extinction == "palette":
        return None
    if vmin != 0:
        return (
            f"a volume whose opacity follows its value needs a scale from 0, not "
            f"{vmin:g}; pass --vmin 0, or --extinction palette if the field is "
            "not an amount"
        )
    if not vmax > 0:
        return f"a volume whose opacity follows its value needs a scale rising from 0, not to {vmax:g}"
    if units and is_mixing_ratio_unit(units):
        return (
            f"a volume whose opacity follows its value needs an amount per volume "
            f"of air (ug m-3), not a mixing ratio ({units!r}); convert it with the "
            "air's density, or pass --extinction palette if the field is not an amount"
        )
    return None


# --- the whole run ----------------------------------------------------------------


@dataclass
class VolumeAtlasOptions:
    """Everything one run takes; the CLI and the API both build this."""

    inputs: list[str]
    output_dir: str
    layout_file: str
    var: str
    vmin: float
    vmax: float
    output_names: list[str] | None = None
    color_scale_file: str | None = None
    height_var: str = "HGT"
    surface_height: str = "HGT:surface"
    near_surface: str | None = None
    level_type: str | None = None
    heights: list[float] = field(default_factory=lambda: list(DEFAULT_HEIGHTS_M))
    scale_factor: float = 1.0
    units: str | None = None
    palette: dict | None = None
    extent: list[float] | None = None
    frame: str = DEFAULT_FRAME
    gutter: int = MIN_TILE_GUTTER
    frames_per_step: int | None = None
    grid: str | None = None
    extinction: str | None = None
    default_exaggeration: float | None = None
    unsigned: bool = False


def frame_names(
    inputs: Sequence[str], output_names: Sequence[str] | None, frames_per_step: int
) -> list[list[str]]:
    """Each timestep's frame filenames, checked to sort into play order.

    The publisher uploads a directory's frames sorted by name, so a name
    that sorts out of order would play the atlas out of order; refuse it
    here rather than let the upload shuffle timesteps.
    """
    from zyra.utils.cli_helpers import resolve_batch_output_names

    names = resolve_batch_output_names(
        [str(x) for x in inputs],
        list(output_names) if output_names is not None else None,
        derive=lambda src: f"{Path(str(src).split('?')[0]).stem}.png",
    )
    out = []
    for name in names:
        if not name.lower().endswith(".png"):
            raise ValueError(f"atlas frames are PNG: {name!r} must end in .png")
        stem = name[: -len(".png")]
        if frames_per_step == 1:
            out.append([name])
        else:
            out.append([f"{stem}_f{j}.png" for j in range(frames_per_step)])
    flat = [n for step in out for n in step]
    if sorted(flat) != flat:
        raise ValueError(
            "the atlas frames' names do not sort into timestep order, and the "
            "publisher uploads them sorted by name; pass --output-names that sort "
            "(zero-padded or timestamped)"
        )
    return out


def _check_output_dir(out_dir: Path, ours: set[str]) -> None:
    if not out_dir.exists():
        return
    foreign = sorted(
        p.name
        for p in out_dir.iterdir()
        if _FRAME_EXT_RE.search(p.name) and p.name not in ours
    )
    if foreign:
        raise ValueError(
            f"--output-dir {out_dir} already holds {len(foreign)} other frame(s) "
            f"(first: {foreign[0]}); the publisher uploads every frame there, so "
            "use an empty directory"
        )


class _StepReader:
    """Decodes one timestep's messages, cross-checked against their labels."""

    def __init__(
        self,
        src: str,
        records: Sequence[IdxRecord],
        msgs: Sequence[bytes],
        decode: Callable[..., Decoded],
    ) -> None:
        self.src = src
        self.by_offset = {r.offset: m for r, m in zip(records, msgs, strict=True)}
        self.decode = decode
        self.grid_key: str | None = None
        self.regridder: Any = None

    def load(self, rec: IdxRecord, *, coords: bool = False) -> Decoded:
        dec = self.decode(self.by_offset[rec.offset], coords=coords)
        check_level(rec, dec)
        return dec

    def column(self, rec: IdxRecord) -> tuple[np.ndarray, float]:
        """The record at the raster's columns, and its packing step."""
        dec = self.load(rec)
        if dec.grid_key != self.grid_key:
            raise ValueError(f"{self.src}: {rec.label} is on a different grid")
        return self.regridder.sample(dec.values), dec.step


def build_volume_atlas(
    opts: VolumeAtlasOptions,
    *,
    decode: Callable[..., Decoded] = decode_message,
    fetch: Callable[..., list[bytes]] = fetch_messages,
    inventory: Callable[..., list[IdxRecord]] = read_inventory,
    regridder: Callable[..., Any] = NearestRegridder,
) -> dict[str, Any]:
    """Fetch, interpolate, pack and write one volume atlas + its sidecars.

    Everything that can be refused without data is refused first: the
    plan, the names, the heights, the scale and units rules, the box.
    Returns a summary (outputs, sidecar paths, records and bytes read).
    """
    from zyra.visualization.luma_writer import build_color_scale, normalize_to_luma

    if not opts.inputs:
        raise ValueError("--inputs needs at least one GRIB2 source, one per timestep")
    heights = check_heights(opts.heights)
    vmin, vmax = float(opts.vmin), float(opts.vmax)
    if not (math.isfinite(vmin) and math.isfinite(vmax) and vmax > vmin):
        raise ValueError(f"--vmax must be finite and above --vmin (got {vmin}, {vmax})")
    if opts.extinction is not None and opts.extinction not in EXTINCTIONS:
        raise ValueError(f"--extinction must be one of {', '.join(EXTINCTIONS)}")
    problem = extinction_problem(opts.extinction, vmin, vmax, opts.units)
    if problem:
        raise ValueError(problem)
    factor = float(opts.scale_factor)
    if not math.isfinite(factor) or factor == 0:
        raise ValueError("--scale-factor must be finite and not zero")
    ex = opts.default_exaggeration
    if ex is not None and not (
        math.isfinite(ex) and 0 < ex <= MAX_DEFAULT_EXAGGERATION
    ):
        raise ValueError(
            f"--default-exaggeration must be above 0 and at most {MAX_DEFAULT_EXAGGERATION}"
        )
    box = None
    if opts.extent is not None:
        if len(opts.extent) != 4:
            raise ValueError("--extent takes exactly 4 values: west east south north")
        w, e, s, n = (float(v) for v in opts.extent)
        box = {"n": n, "s": s, "w": w, "e": e}
        check_box(box)

    plan = plan_atlas(
        len(heights),
        frame=opts.frame,
        gutter=opts.gutter,
        frames_per_step=opts.frames_per_step,
        grid=parse_grid(opts.grid),
    )
    names = frame_names(opts.inputs, opts.output_names, plan.frames_per_step)
    out_dir = Path(opts.output_dir)
    _check_output_dir(out_dir, {n for step in names for n in step})

    from PIL import Image

    rw, rh = plan.raster
    grid_key = None
    rg = None
    surface_codes = None
    surface_m: tuple[float, float] | None = None
    near_differs = False
    near_used = False
    outputs: list[str] = []
    total_bytes = 0
    total_records = 0
    started = time.monotonic()
    for step, src in enumerate(opts.inputs):
        t0 = time.monotonic()
        sel = select_records(
            inventory(src, unsigned=opts.unsigned),
            var=opts.var,
            height_var=opts.height_var,
            surface=opts.surface_height,
            near_surface=opts.near_surface,
            level_type=opts.level_type,
        )
        if step == 0 and len(sel.levels) < 2:
            raise ValueError("the source has fewer than two levels")
        records = sel.records()
        msgs = fetch(src, records, unsigned=opts.unsigned)
        nbytes = sum(len(m) for m in msgs)
        total_bytes += nbytes
        total_records += len(records)
        reader = _StepReader(src, records, msgs, decode)
        first = reader.load(sel.surface, coords=rg is None)
        if rg is None:
            if box is None:
                box = auto_box(first.lat, first.lon)
                check_box(box)
            logging.info(
                "volume-atlas: box n=%g s=%g w=%g e=%g, %dx%d raster, %d frame(s) a step, %dx%d grid",
                box["n"],
                box["s"],
                box["w"],
                box["e"],
                rw,
                rh,
                plan.frames_per_step,
                plan.grid[0],
                plan.grid[1],
            )
            rg = regridder(
                first.lat.reshape(first.shape),
                first.lon.reshape(first.shape),
                first.shape,
                box,
                rw,
                rh,
            )
            if rg.columns == 0:
                raise ValueError("the source grid does not overlap the volume's box")
            grid_key = first.grid_key
        reader.grid_key = grid_key
        reader.regridder = rg
        if first.grid_key != grid_key:
            raise ValueError(f"{src} is on a different grid from the first input")

        surface_geo = geometric_height(
            rg.sample(first.values).astype(np.float64), rg.lat
        )
        values = np.empty((len(sel.levels), rg.columns), np.float32)
        z_agl = np.empty_like(values)
        steps = []
        for k, (frec, hrec) in enumerate(zip(sel.field, sel.height, strict=True)):
            v, vstep = reader.column(frec)
            hgt, _ = reader.column(hrec)
            values[k] = v
            steps.append(vstep)
            z_agl[k] = geometric_height(hgt.astype(np.float64), rg.lat) - surface_geo
        # Upward by each level's typical height, whichever way the source
        # numbers its levels (hybrid levels count up, isobaric ones down).
        with np.errstate(all="ignore"):
            order = np.argsort(np.nanmedian(z_agl, axis=1))
        values, z_agl = values[order], z_agl[order]
        lowest_step = steps[int(order[0])]

        near = None
        if sel.near_surface is not None:
            near, nstep = reader.column(sel.near_surface)
            near_used = True
            # A near-surface record that repeats the lowest level (HRRR's
            # 8 m smoke is byte-identical to hybrid level 1) adds nothing:
            # the column is in effect held, and the layout says so.
            tol = max(nstep, lowest_step)
            both = np.isfinite(near) & np.isfinite(values[0])
            diff = np.abs(near[both] - values[0][both])
            if diff.size and float(diff.max()) > tol:
                near_differs = True

        on_heights = interpolate_columns(
            values,
            z_agl,
            heights,
            near_surface=near,
            near_surface_m=sel.near_surface_m,
        )
        if factor != 1.0:
            on_heights = on_heights * np.float32(factor)
        level_codes = [
            normalize_to_luma(rg.to_raster(on_heights[i]), vmin=vmin, vmax=vmax)
            for i in range(len(heights))
        ]

        if surface_codes is None:
            elev = rg.to_raster(surface_geo.astype(np.float32))
            surface_m = surface_range(elev)
            surface_codes = normalize_to_luma(
                elev, vmin=surface_m[0], vmax=surface_m[1]
            )

        frames = pack_frames(plan, level_codes, surface_codes, step)
        out_dir.mkdir(parents=True, exist_ok=True)
        for img, name in zip(frames, names[step], strict=True):
            dest = out_dir / name
            Image.fromarray(img, mode="L").save(dest, format="PNG")
            outputs.append(str(dest))
        logging.info(
            "volume-atlas: step %d/%d %s: %d records, %.1f MB in %.1f s",
            step + 1,
            len(opts.inputs),
            src,
            len(records),
            nbytes / 1e6,
            time.monotonic() - t0,
        )

    near_surface = "field" if near_used and near_differs else "held"
    layout = build_layout(
        plan,
        box,
        heights,
        near_surface=near_surface,
        surface=surface_m,
        default_exaggeration=ex,
        extinction=opts.extinction,
    )
    text = layout_json(layout)
    Path(opts.layout_file).parent.mkdir(parents=True, exist_ok=True)
    Path(opts.layout_file).write_text(text, encoding="utf-8")

    if opts.color_scale_file:
        scale = build_color_scale(opts.palette, vmin=vmin, vmax=vmax, units=opts.units)
        Path(opts.color_scale_file).parent.mkdir(parents=True, exist_ok=True)
        Path(opts.color_scale_file).write_text(json.dumps(scale), encoding="utf-8")
    else:
        logging.warning(
            "volume-atlas without --color-scale-file: the atlas carries values but "
            "nothing describes its palette or scale"
        )

    return {
        "outputs": outputs,
        "layout": str(opts.layout_file),
        "color_scale": opts.color_scale_file,
        "box": layout["box"],
        "frames_per_step": plan.frames_per_step,
        "levels": len(heights),
        "near_surface": near_surface,
        "records": total_records,
        "bytes_fetched": total_bytes,
        "seconds": round(time.monotonic() - started, 1),
    }
