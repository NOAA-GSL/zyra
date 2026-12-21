# SPDX-License-Identifier: Apache-2.0
"""Tests for ``visualize volume-atlas``.

The load-bearing one is ``test_round_trip_within_one_code``: a volume is
only worth shipping if each level's value comes back from its tile, so
the whole run (inventory, fetch, decode, regrid, heights, packing) is
driven on a synthetic model and every in-domain texel of every level is
decoded against the value the interpolation should give.

The rest pin the parts TerraViz's reader is strict about, since it
refuses a layout it does not fully understand: the planner's geometry,
the header's bits, the gutters, the box and the publish-side rules this
command checks early (a scale from 0, no mixing ratios).
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from pathlib import Path

import numpy as np
import pytest

from zyra.visualization import volume_atlas as va


def _parser():
    from zyra.visualization.cli_register import register_cli

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_cli(sub)
    return parser


# --- the header and the plan --------------------------------------------------


def test_header_bits_match_the_readers_encoding():
    # step 0x1234, frame 1: nibbles 4+3+2+1 plus the frame is 11, whose
    # complement in four bits is 4, so the word is 0x411234.
    assert va.header_bits(0x1234, 1) == [(0x411234 >> b) & 1 for b in range(24)]
    # The step wraps at 2^16, as the reader's does.
    assert va.header_bits(65536 + 3, 2) == va.header_bits(3, 2)


def _decode_header(bits):
    word = sum(bit << i for i, bit in enumerate(bits))
    step, frame, check = word & 0xFFFF, (word >> 16) & 0xF, (word >> 20) & 0xF
    s = step
    want = (
        ~((s & 0xF) + ((s >> 4) & 0xF) + ((s >> 8) & 0xF) + ((s >> 12) & 0xF) + frame)
        & 0xF
    )
    return (step, frame) if check == want else None


@pytest.mark.parametrize("step", [0, 1, 255, 4660, 65535])
@pytest.mark.parametrize("frame", [0, 1, 2, 3])
def test_header_bits_round_trip(step, frame):
    assert _decode_header(va.header_bits(step, frame)) == (step, frame)


def test_plan_for_hrrr_heights_is_one_4k_frame_of_4x4():
    plan = va.plan_atlas(15)
    assert plan.frame == (4096, 2048)
    assert plan.frames_per_step == 1
    assert plan.grid == (4, 4)
    assert plan.pitch == (1024, 512)
    assert plan.raster == (1008, 496)
    assert plan.level_slots == tuple((0, i) for i in range(15))
    assert plan.surface_slot == (0, 15)
    assert plan.header is None


def test_plan_interleaves_levels_and_leaves_room_for_the_header():
    plan = va.plan_atlas(31)
    assert plan.frames_per_step == 2
    assert plan.grid == (4, 4)
    # 2048 less the 64-texel header strip, split four ways and rounded
    # down to the block grid.
    assert plan.pitch == (1024, 448)
    assert plan.header == (0, 2048 - 64)
    assert [ref[0] for ref in plan.level_slots] == [i % 2 for i in range(31)]
    # 16 levels in frame 0 fill it; the surface goes in frame 1, after
    # its 15 levels.
    assert plan.surface_slot == (1, 15)
    rows = plan.grid[1]
    assert rows * plan.pitch[1] <= plan.header[1]


@pytest.mark.parametrize(
    ("levels", "kwargs", "message"),
    [
        (15, {"frame": "1920x1080"}, "--frame"),
        (15, {"gutter": 4}, "--gutter"),
        (1, {}, "two levels"),
        (15, {"frames_per_step": 5}, "--frames-per-step"),
        (15, {"grid": (2, 2), "frames_per_step": 1}, "do not fit"),
        (80, {}, "do not fit"),
    ],
)
def test_plan_refusals(levels, kwargs, message):
    with pytest.raises(ValueError, match=message):
        va.plan_atlas(levels, **kwargs)


@pytest.mark.parametrize("frame", list(va.FRAME_SHAPES))
def test_every_plan_fits_its_frame(frame):
    """Every plan the planner returns, for every level count it accepts.

    The rules a reader holds a layout to (``parseVolumeLayout``): pitches
    on the 64-texel block grid, every tile inside the frame and clear of
    the header strip, no two tiles in one slot, and the fewest frames a
    step that fit, since each extra frame costs the client latency.
    """
    planned = 0
    for levels in range(2, 70):
        for fps in (None, 1, 2, 3, 4):
            try:
                plan = va.plan_atlas(levels, frame=frame, frames_per_step=fps)
            except ValueError:
                continue
            planned += 1
            width, height = plan.frame
            cols, rows = plan.grid
            f = plan.frames_per_step
            assert plan.pitch[0] % va.TILE_PITCH_ALIGN == 0
            assert plan.pitch[1] % va.TILE_PITCH_ALIGN == 0
            assert plan.raster[0] > 0 and plan.raster[1] > 0
            assert cols * plan.pitch[0] <= width
            tiles_bottom = rows * plan.pitch[1]
            if f > 1:
                hx, hy = plan.header
                assert tiles_bottom <= hy and hy + va.HEADER_BLOCK <= height
                assert hx + va.HEADER_BITS * va.HEADER_BLOCK <= width
            else:
                assert plan.header is None and tiles_bottom <= height
            slots = [*plan.level_slots, plan.surface_slot]
            assert len(set(slots)) == len(slots), "two tiles share a slot"
            assert all(0 <= fr < f and 0 <= s < cols * rows for fr, s in slots)
            assert [fr for fr, _ in plan.level_slots] == [i % f for i in range(levels)]
            if fps is None:
                for fewer in range(1, f):
                    with pytest.raises(ValueError):
                        va.plan_atlas(levels, frame=frame, frames_per_step=fewer)
    assert planned > 100


def test_parse_grid():
    assert va.parse_grid("4x3") == (4, 3)
    assert va.parse_grid(None) is None
    with pytest.raises(ValueError, match="COLSxROWS"):
        va.parse_grid("4 by 3")


def test_pack_frames_replicates_edges_into_the_gutter_and_writes_the_header():
    plan = va.plan_atlas(3, frames_per_step=2)
    rw, rh = plan.raster
    rng = np.random.default_rng(0)
    levels = [rng.integers(1, 255, (rh, rw), dtype=np.uint8) for _ in range(3)]
    surface = np.full((rh, rw), 77, np.uint8)
    frames = va.pack_frames(plan, levels, surface, step=9)
    assert len(frames) == 2
    g = plan.gutter
    for (fr, slot), codes in zip(plan.level_slots, levels, strict=True):
        x, y = plan.slot_origin(slot)
        img = frames[fr]
        assert np.array_equal(img[y + g : y + g + rh, x + g : x + g + rw], codes)
        # Top gutter rows repeat the raster's first row; left columns its first column.
        assert np.array_equal(
            img[y : y + g, x + g : x + g + rw], np.repeat(codes[:1], g, 0)
        )
        assert np.array_equal(
            img[y + g : y + g + rh, x : x + g], np.repeat(codes[:, :1], g, 1)
        )
    fr, slot = plan.surface_slot
    x, y = plan.slot_origin(slot)
    assert (frames[fr][y : y + plan.pitch[1], x : x + plan.pitch[0]] == 77).all()
    hx, hy = plan.header
    for fr, img in enumerate(frames):
        bits = [int(img[hy + 32, hx + b * 64 + 32] == 255) for b in range(24)]
        assert _decode_header(bits) == (9, fr)


# --- heights ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lat", "added"),
    # The plan's figures for Z = 12 km: about +55 m at the equator, +23 m
    # at 45 degrees, -9 m at the poles.
    [(0.0, 55), (45.0, 23), (90.0, -9)],
)
def test_geometric_height_matches_the_plans_figures(lat, added):
    z = va.geometric_height(12_000.0, lat)
    assert abs((z - 12_000.0) - added) < 1.5


def test_geometric_height_is_zero_at_zero():
    assert va.geometric_height(0.0, 37.0) == 0.0


def test_interpolate_linear_between_levels_and_nan_above_the_top():
    values = np.array([[10.0], [20.0], [40.0]])
    heights = np.array([[100.0], [300.0], [700.0]])
    out = va.interpolate_columns(values, heights, [100, 200, 500, 700, 800])
    assert out[:, 0][:4].tolist() == pytest.approx([10, 15, 30, 40])
    assert math.isnan(out[4, 0])


def test_interpolate_below_the_lowest_level_holds_or_uses_the_near_surface_field():
    values = np.array([[10.0], [20.0]])
    heights = np.array([[100.0], [300.0]])
    held = va.interpolate_columns(values, heights, [0, 50])
    assert held[:, 0].tolist() == [10, 10]
    near = va.interpolate_columns(
        values,
        heights,
        [0, 10, 55],
        near_surface=np.array([4.0]),
        near_surface_m=10.0,
    )
    # Held below its own height, then linear up to the lowest level.
    assert near[:, 0].tolist() == pytest.approx([4, 4, 7])


def test_interpolate_uses_the_near_surface_field_only_below_the_lowest_level():
    # Column 0's lowest level is 100 m up, column 1's 5 m: a 10 m record
    # fills under column 0, and column 1 holds its lowest level down
    # rather than taking a value from above that level.
    values = np.array([[10.0, 10.0], [20.0, 20.0]])
    heights = np.array([[100.0, 5.0], [300.0, 300.0]])
    out = va.interpolate_columns(
        values,
        heights,
        [0, 10],
        near_surface=np.array([4.0, 4.0]),
        near_surface_m=10.0,
    )
    assert out[:, 0].tolist() == pytest.approx([4, 4])
    assert out[0, 1] == pytest.approx(10)
    assert out[1, 1] == pytest.approx(10 + 5 / 295 * 10)


def test_interpolate_skips_unusable_levels_and_leaves_empty_columns_nan():
    values = np.array([[10.0, np.nan], [np.nan, np.nan], [30.0, np.nan]])
    # A level below ground (an isobaric level under a mountain) is unusable.
    heights = np.array([[-50.0, 0.0], [200.0, 100.0], [400.0, 200.0]])
    out = va.interpolate_columns(values, heights, [0, 300])
    assert out[:, 0].tolist() == pytest.approx([30, 30])
    assert np.isnan(out[:, 1]).all()


def test_interpolate_refuses_heights_that_do_not_rise():
    values = np.ones((3, 2))
    heights = np.array([[0.0, 0.0], [100.0, 300.0], [200.0, 200.0]])
    with pytest.raises(ValueError, match="do not rise"):
        va.interpolate_columns(values, heights, [50])


# --- inventory -------------------------------------------------------------


HRRR_IDX = """\
1:0:d=2023060715:PRES:1 hybrid level:1 hour fcst:
2:100:d=2023060715:HGT:1 hybrid level:1 hour fcst:
3:200:d=2023060715:MASSDEN:1 hybrid level:1 hour fcst:
4:300:d=2023060715:HGT:2 hybrid level:1 hour fcst:
5:400:d=2023060715:MASSDEN:2 hybrid level:1 hour fcst:
6:500:d=2023060715:HGT:surface:1 hour fcst:
7:600:d=2023060715:MASSDEN:8 m above ground:1 hour fcst:
8:700:d=2023060715:COLMD:entire atmosphere:1 hour fcst:
"""


def test_parse_idx_bounds_each_record_by_the_next():
    recs = va.parse_idx(HRRR_IDX.splitlines())
    assert [(r.number, r.offset, r.end) for r in recs[:2]] == [
        ("1", 0, 100),
        ("2", 100, 200),
    ]
    assert recs[-1].end is None
    assert recs[2].label == "MASSDEN:1 hybrid level"


def test_select_records_pairs_levels_with_their_heights():
    sel = va.select_records(
        va.parse_idx(HRRR_IDX.splitlines()),
        var="MASSDEN",
        near_surface="MASSDEN:8 m above ground",
    )
    assert sel.level_kind == "hybrid"
    assert sel.levels == ("1 hybrid level", "2 hybrid level")
    assert [r.number for r in sel.field] == ["3", "5"]
    assert [r.number for r in sel.height] == ["2", "4"]
    assert sel.surface.number == "6"
    assert sel.near_surface.number == "7"
    assert sel.near_surface_m == 8.0
    assert [r.number for r in sel.records()] == ["2", "3", "4", "5", "6", "7"]


@pytest.mark.parametrize(
    ("idx", "kwargs", "message"),
    [
        (
            HRRR_IDX.replace("HGT:2 hybrid", "TMP:2 hybrid"),
            {},
            "no HGT on the same level",
        ),
        (HRRR_IDX.replace("HGT:surface", "TMP:surface"), {}, "HGT:surface"),
        (HRRR_IDX, {"var": "SMOKE"}, "no SMOKE records"),
        (HRRR_IDX, {"near_surface": "MASSDEN:surface"}, "m above ground"),
        (HRRR_IDX, {"surface": "HGT"}, "VAR:LEVEL"),
        (HRRR_IDX, {"level_type": "sigma"}, "--level-type"),
        (
            HRRR_IDX + "9:800:d=1:MASSDEN:500 mb:x:\n10:900:d=1:MASSDEN:700 mb:x:\n",
            {},
            "both hybrid and isobaric",
        ),
        (HRRR_IDX.replace("3:200:", "3.1:200:"), {}, "sub-message"),
    ],
)
def test_select_records_refusals(idx, kwargs, message):
    args = {"var": "MASSDEN", **kwargs}
    with pytest.raises(ValueError, match=message):
        va.select_records(va.parse_idx(idx.splitlines()), **args)


def _fake_grib2(payload: bytes) -> bytes:
    body = b"GRIB" + b"\x00\x00" + b"\x00" + b"\x02"
    length = 16 + len(payload) + 4
    return body + length.to_bytes(8, "big") + payload + b"7777"


def test_split_grib2_by_declared_length_skipping_padding():
    a, b = _fake_grib2(b"one"), _fake_grib2(b"second")
    assert va.split_grib2(a + b"\x00\x00" + b) == [a, b]


@pytest.mark.parametrize(
    ("blob", "message"),
    [
        (_fake_grib2(b"x")[:-6], "truncated"),
        (_fake_grib2(b"x")[:-4] + b"XXXX", "7777"),
        (b"GRIB\x00\x00\x00\x01" + bytes(12), "GRIB2 only"),
    ],
)
def test_split_grib2_refusals(blob, message):
    with pytest.raises(ValueError, match=message):
        va.split_grib2(blob)


def test_local_input_needs_its_idx(tmp_path):
    grib = tmp_path / "x.grib2"
    grib.write_bytes(_fake_grib2(b"x"))
    with pytest.raises(ValueError, match="no .idx beside it"):
        va.read_inventory(str(grib))


def test_fetch_messages_slices_a_local_file_at_its_offsets(tmp_path):
    a, b = _fake_grib2(b"aa"), _fake_grib2(b"bbbb")
    grib = tmp_path / "x.grib2"
    grib.write_bytes(a + b)
    (tmp_path / "x.grib2.idx").write_text(
        f"1:0:d=1:HGT:surface:anl:\n2:{len(a)}:d=1:TMP:surface:anl:\n"
    )
    recs = va.read_inventory(str(grib))
    assert va.fetch_messages(str(grib), [recs[1], recs[0]]) == [b, a]
    stale = va.IdxRecord("1", 3, None, "HGT", "surface")
    with pytest.raises(ValueError, match="does the .idx belong"):
        va.fetch_messages(str(grib), [stale])


def test_fetch_messages_reads_the_last_record_by_its_declared_length(tmp_path):
    a, b = _fake_grib2(b"aa"), _fake_grib2(b"bbbb")
    grib = tmp_path / "x.grib2"
    # Whatever follows the last message (a second file appended without
    # its .idx, trailing junk) is not read as part of it.
    grib.write_bytes(a + b + b"not a message" * 1000)
    (tmp_path / "x.grib2.idx").write_text(
        f"1:0:d=1:HGT:surface:anl:\n2:{len(a)}:d=1:TMP:surface:anl:\n"
    )
    recs = va.read_inventory(str(grib))
    assert va.fetch_messages(str(grib), recs) == [a, b]


def _ranged(blob):
    """A stand-in for a backend's ``download_byteranges`` over ``blob``."""
    seen = []

    def download(url, *args, **kwargs):
        ranges = args[-1]
        seen.append((url, list(ranges), kwargs))
        out = b""
        for r in ranges:
            lo, _, hi = r.removeprefix("bytes=").partition("-")
            out += blob[int(lo) : int(hi) + 1 if hi else None]
        return out

    return download, seen


def _three_messages():
    a, b, c = _fake_grib2(b"one"), _fake_grib2(b"second"), _fake_grib2(b"last")
    blob = a + b"\x00\x00" + b + c  # two bytes of padding after the first
    recs = va.parse_idx(
        [
            "1:0:d=1:A:surface:anl:",
            f"2:{len(a) + 2}:d=1:B:surface:anl:",
            f"3:{len(a) + 2 + len(b)}:d=1:C:surface:anl:",
        ]
    )
    return (a, b, c), blob, recs


def test_remote_fetch_asks_for_exactly_the_selected_ranges(monkeypatch):
    from zyra.connectors.backends import http as http_backend

    (a, _, c), blob, recs = _three_messages()
    download, seen = _ranged(blob)
    monkeypatch.setattr(http_backend, "download_byteranges", download)
    url = "https://example.test/m.grib2"
    assert va.fetch_messages(url, [recs[2], recs[0]]) == [c, a]
    # In file order, each bounded by the next record; the last open-ended.
    assert seen == [
        (url, [f"bytes=0-{recs[1].offset - 1}", f"bytes={recs[2].offset}-"], {})
    ]


def test_remote_fetch_from_s3_passes_unsigned(monkeypatch):
    from zyra.connectors.backends import s3 as s3_backend

    (a, b, _), blob, recs = _three_messages()
    download, seen = _ranged(blob)
    monkeypatch.setattr(s3_backend, "download_byteranges", download)
    assert va.fetch_messages("s3://bucket/m.grib2", recs[:2], unsigned=True) == [a, b]
    assert seen[0][2] == {"unsigned": True}


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (lambda got: got[:-1], "fetched"),  # short
        (lambda got: got + b"x", "fetched"),  # long, every range bounded
    ],
)
def test_remote_fetch_refuses_an_answer_of_the_wrong_length(
    monkeypatch, answer, message
):
    from zyra.connectors.backends import http as http_backend

    _, blob, recs = _three_messages()
    download, _ = _ranged(blob)
    monkeypatch.setattr(
        http_backend,
        "download_byteranges",
        lambda url, ranges, **kw: answer(download(url, ranges)),
    )
    with pytest.raises(ValueError, match=message):
        va.fetch_messages("https://example.test/m.grib2", recs[:2])


def test_remote_fetch_failure_is_a_value_error(monkeypatch):
    from zyra.connectors.backends import http as http_backend

    def fail(url, ranges, **kw):
        raise RuntimeError("503 Service Unavailable")

    monkeypatch.setattr(http_backend, "download_byteranges", fail)
    _, _, recs = _three_messages()
    with pytest.raises(ValueError, match="could not fetch .*503"):
        va.fetch_messages("https://example.test/m.grib2", recs[:1])


def test_select_records_refuses_a_label_listed_twice():
    dup = HRRR_IDX + "9:800:d=2023060715:MASSDEN:2 hybrid level:1 hour fcst:\n"
    with pytest.raises(ValueError, match="lists MASSDEN:2 hybrid level twice"):
        va.select_records(va.parse_idx(dup.splitlines()), var="MASSDEN")


def test_select_records_refuses_any_selected_sub_message():
    # A sub-message among the heights or the surface is as ambiguous as
    # one among the field's records.
    for line in ("2:100:", "6:500:"):  # a height, the surface
        number, offset, _ = line.split(":")
        idx = HRRR_IDX.replace(line, f"{number}.2:{offset}:", 1)
        with pytest.raises(ValueError, match=f"record {number}.2 .* sub-message"):
            va.select_records(va.parse_idx(idx.splitlines()), var="MASSDEN")


def _dec(kind, level, param=None):
    return va.Decoded(
        values=np.zeros(1, np.float32),
        grid_key="g",
        shape=(1, 1),
        step=0.0,
        type_of_level=kind,
        level=float(level),
        param=param,
    )


def test_check_level_reads_isobaric_levels_in_hpa_and_pa():
    rec = va.IdxRecord("1", 0, None, "HGT", "500 mb")
    va.check_level(rec, _dec("isobaricInhPa", 500))
    with pytest.raises(ValueError, match="decodes as isobaricInhPa 700"):
        va.check_level(rec, _dec("isobaricInhPa", 700))
    # eccodes reports levels under 1 hPa in Pa.
    va.check_level(
        va.IdxRecord("2", 0, None, "HGT", "0.4 mb"), _dec("isobaricInPa", 40)
    )
    with pytest.raises(ValueError, match="decodes as hybrid"):
        va.check_level(rec, _dec("hybrid", 500))


def test_check_height_param():
    rec = va.IdxRecord("1", 0, None, "HGT", "1 hybrid level")
    va.check_height_param(rec, _dec("hybrid", 1, va.GEOPOTENTIAL_HEIGHT))
    va.check_height_param(rec, _dec("hybrid", 1, None))  # unknown: not refused
    with pytest.raises(ValueError, match="0/3/6, not geopotential height"):
        va.check_height_param(rec, _dec("hybrid", 1, (0, 3, 6)))


def test_interpolation_is_the_same_in_chunks(monkeypatch):
    rng = np.random.default_rng(7)
    z = np.cumsum(rng.uniform(50, 500, (6, 1001)), axis=0).astype(np.float32)
    v = rng.uniform(0, 100, (6, 1001)).astype(np.float32)
    v[2, ::5] = np.nan  # unusable in some columns
    near = rng.uniform(0, 100, 1001).astype(np.float32)
    targets = [0.0, 10.0, 300.0, 900.0, 2000.0, 9000.0]
    whole = va.interpolate_columns(v, z, targets, near_surface=near, near_surface_m=8)
    monkeypatch.setattr(va, "COLUMN_CHUNK", 7)
    chunked = va.interpolate_columns(v, z, targets, near_surface=near, near_surface_m=8)
    assert np.array_equal(whole, chunked, equal_nan=True)


# --- the options' checks, shared by the CLI, the API and the run ----------------


def _opts(tmp_path, **over):
    opts = va.VolumeAtlasOptions(
        inputs=["a/m.f01.grib2"],
        output_dir=str(tmp_path / "frames"),
        layout_file=str(tmp_path / "layout.json"),
        var="MASSDEN",
        vmin=0.0,
        vmax=335.0,
        units="ug m-3",
    )
    for key, value in over.items():
        setattr(opts, key, value)
    return opts


def test_validate_options_returns_what_a_run_needs(tmp_path):
    checked = va.validate_options(
        _opts(
            tmp_path,
            extent=[-134.0, -60.0, 21.0, 53.0],
            color_scale_file=str(tmp_path / "scale.json"),
        )
    )
    assert checked.box == {"n": 53.0, "s": 21.0, "w": -134.0, "e": -60.0}
    assert checked.heights == list(va.DEFAULT_HEIGHTS_M)
    assert checked.plan.frames_per_step == 1
    assert checked.names == [["m.f01.png"]]
    assert checked.color_scale["units"] == "ug m-3"
    assert va.validate_options(_opts(tmp_path)).box is None  # read from the source


def test_a_palette_volume_needs_no_units(tmp_path):
    va.validate_options(
        _opts(tmp_path, units=None, extinction="palette", vmin=250.0, vmax=320.0)
    )


@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"inputs": []}, "--inputs"),
        ({"inputs": [" "]}, "--inputs"),
        ({"var": " "}, "--var is required"),
        ({"output_dir": ""}, "--output-dir is required"),
        ({"output_dir": " "}, "--output-dir is required"),
        ({"layout_file": ""}, "--layout-file is required"),
        ({"layout_file": " "}, "--layout-file is required"),
        ({"color_scale_file": " "}, "--color-scale-file is blank"),
        ({"vmax": math.inf}, "finite"),
        ({"vmax": 0.0}, "above --vmin"),
        ({"units": None}, "needs --units"),
        ({"units": " "}, "needs --units"),
        ({"units": "ug/kg"}, "mixing ratio"),
        ({"scale_factor": 0.0}, "--scale-factor"),
        ({"scale_factor": math.nan}, "--scale-factor"),
        ({"default_exaggeration": 0.0}, "--default-exaggeration"),
        ({"level_type": "sigma"}, "--level-type"),
        ({"extinction": "fog"}, "--extinction"),
        ({"extent": [1.0, 2.0]}, "exactly 4"),
        ({"extent": [-60.0, -134.0, 53.0, 21.0]}, "south < north"),
        ({"frame": "1920x1080"}, "--frame"),
        ({"output_names": ["a.png", "b.png"]}, "names"),
    ],
)
def test_validate_options_refusals(tmp_path, over, message):
    with pytest.raises(ValueError, match=message):
        va.validate_options(_opts(tmp_path, **over))


def test_the_layout_and_the_colour_scale_must_be_different_files(tmp_path):
    with pytest.raises(ValueError, match="different files"):
        va.validate_options(
            _opts(tmp_path, color_scale_file=str(tmp_path / "x" / ".." / "layout.json"))
        )


@pytest.mark.parametrize("flag", ["layout_file", "color_scale_file"])
def test_a_sidecar_on_a_frames_path_is_refused(tmp_path, flag):
    # The sidecars are written after the frames: one on a frame's path
    # would replace it and the run would still report success.
    frame = tmp_path / "frames" / "x" / ".." / "m.f01.png"
    over = {flag: str(frame)}
    if flag == "color_scale_file":
        over["layout_file"] = str(tmp_path / "layout.json")
    with pytest.raises(ValueError, match="is also the path of a frame"):
        va.validate_options(_opts(tmp_path, **over))


def test_a_palette_volume_without_a_palette_fades_in_from_vmin(tmp_path):
    # Its opacity is the palette's alpha, and the plain ramp is opaque at
    # every code, which would draw the box as a solid block.
    scale = tmp_path / "scale.json"
    faded = va.validate_options(
        _opts(
            tmp_path,
            units=None,
            extinction="palette",
            vmin=250.0,
            vmax=320.0,
            color_scale_file=str(scale),
        )
    ).color_scale["stops"]
    assert faded[0]["rgba"][3] == 0 and faded[-1]["rgba"][3] == 255
    assert all(s["rgba"][3] == round(255 * s["t"]) for s in faded)
    # A value volume's ramp is left opaque (its opacity is its value).
    value = va.validate_options(_opts(tmp_path, color_scale_file=str(scale)))
    assert {s["rgba"][3] for s in value.color_scale["stops"]} == {255}


def test_a_palette_the_caller_gives_keeps_its_alpha(tmp_path):
    pytest.importorskip("matplotlib")
    from zyra.visualization.luma_writer import build_color_scale

    spec = {"type": "continuous", "base": "YlOrBr"}
    checked = va.validate_options(
        _opts(
            tmp_path,
            units=None,
            extinction="palette",
            palette=spec,
            color_scale_file=str(tmp_path / "scale.json"),
        )
    )
    # Its alpha is a drawing choice, taken as the palette gives it.
    own = build_color_scale(spec, vmin=0.0, vmax=335.0)["stops"]
    assert checked.color_scale["stops"] == own


def test_an_extent_west_of_its_east_warns_it_crosses_the_antimeridian(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        va.validate_options(_opts(tmp_path, extent=[170.0, -170.0, -10.0, 10.0]))
    assert "crosses the antimeridian and is 20 degrees wide" in caplog.text


def test_require_names_the_missing_module():
    with pytest.raises(ValueError, match="needs not_a_module_zz to test"):
        va._require("not_a_module_zz", "to test")


# --- the publish rules checked early ------------------------------------------


@pytest.mark.parametrize(
    "units",
    [
        "kg/kg",
        "kg kg-1",
        "kg kg^-1",
        "kg kg**-1",
        "kg.kg-1",
        "kg·kg-1",
        "µg/kg",
        "μg kg⁻¹",
        "ug/kg",
        "ug kg-1",
        "g/kg",
        "mg kg-1",
        "kg/kg (dry air)",
        "  µg kg-1  ",
        "mol/mol",
        "mol mol-1",
        "umol/mol",
        "ppb",
        "ppbv",
        "ppmv",
        "PPM",
        "pptv",
        "kg2 kg-2",
        "mol kg-1",
        "mol/kg",
        "umol kg-1",
        "kg-1",
    ],
)
def test_mixing_ratio_units(units):
    # The vectors of TerraViz's isMixingRatioUnit tests, which this ports.
    assert va.is_mixing_ratio_unit(units)


@pytest.mark.parametrize(
    "units",
    [
        "kg m-3",
        "kg/m3",
        "kg m^-3",
        "µg m-3",
        "ug/m3",
        "µg m⁻³",
        "kg m-2",
        "kg",
        "K",
        "%",
        "1",
        "",
        "dBZ",
        "g/m3",
        "kg/kg/s",
        "kg kg-1 s-1",
        "mol m-3",
        "kg/mol",
        "m/s",
        "pp",
        "kg kg-1 of dry air",
        "# kg-1",
        "mol",
    ],
)
def test_not_mixing_ratio_units(units):
    assert not va.is_mixing_ratio_unit(units)


def test_extinction_rules():
    assert va.extinction_problem(None, 0, 335, "ug m-3") is None
    assert "from 0" in va.extinction_problem(None, 5, 335, "ug m-3")
    assert "mixing ratio" in va.extinction_problem("value", 0, 335, "ug/kg")
    assert va.extinction_problem("palette", 250, 320, "K") is None


def test_check_box_and_auto_box():
    va.check_box({"n": 53, "s": 21, "w": -134, "e": -60})
    va.check_box({"n": 10, "s": -10, "w": 170, "e": -170})  # across the antimeridian
    for bad in (
        {"n": 21, "s": 53, "w": -134, "e": -60},
        {"n": 53, "s": 21, "w": -60, "e": -60},
        {"n": 91, "s": 21, "w": -134, "e": -60},
    ):
        with pytest.raises(ValueError):
            va.check_box(bad)
    lat = np.array([21.14, 47.8, 52.6])
    lon = np.array([-134.1, -100.0, 299.1])  # 299.1 == -60.9
    assert va.auto_box(lat, lon) == {"n": 53.0, "s": 21.0, "w": -135.0, "e": -60.0}
    glat, glon = np.meshgrid(np.arange(-90, 90.25, 0.25), np.arange(0, 360, 0.25))
    assert va.auto_box(glat, glon) == {"n": 90.0, "s": -90.0, "w": -180.0, "e": 180.0}


def test_frame_names_must_sort_into_time_order():
    names = va.frame_names(["a/hrrr_f01.grib2", "a/hrrr_f02.grib2"], None, 2)
    assert names == [
        ["hrrr_f01_f0.png", "hrrr_f01_f1.png"],
        ["hrrr_f02_f0.png", "hrrr_f02_f1.png"],
    ]
    with pytest.raises(ValueError, match="sort"):
        va.frame_names(["x", "y"], ["b.png", "a.png"], 1)
    with pytest.raises(ValueError, match="PNG"):
        va.frame_names(["x"], ["a.jpg"], 1)


def test_layout_json_is_compact_and_bounded():
    plan = va.plan_atlas(15)
    layout = va.build_layout(
        plan,
        {"n": 53, "s": 21, "w": -134, "e": -60},
        va.DEFAULT_HEIGHTS_M,
        near_surface="held",
        surface=(-100.0, 4000.0),
        default_exaggeration=50,
    )
    text = va.layout_json(layout)
    assert " " not in text
    parsed = json.loads(text)
    assert parsed["surfaceTile"] == {
        "at": {"frame": 0, "slot": 15},
        "vmin": -100.0,
        "vmax": 4000.0,
    }
    assert "header" not in parsed and "extinction" not in parsed
    huge = dict(layout, levels=layout["levels"] * 200)
    with pytest.raises(ValueError, match="at most"):
        va.layout_json(huge)


def test_surface_range_rounds_out_to_100_m():
    assert va.surface_range(np.array([[-3.0, 3999.0], [np.nan, 12.0]])) == (
        -100.0,
        4000.0,
    )
    assert va.surface_range(np.array([[0.0, 0.0]])) == (0.0, 100.0)
    assert va.surface_range(np.full((2, 2), np.nan)) == (0.0, 100.0)


def test_regridder_picks_the_nearest_point_and_masks_outside_the_domain():
    pytest.importorskip("scipy")
    lat2, lon2 = np.meshgrid(
        np.linspace(30.0, 40.0, 11), np.linspace(-110.0, -90.0, 21), indexing="ij"
    )
    box = {"n": 44.0, "s": 26.0, "w": -114.0, "e": -86.0}
    rg = va.NearestRegridder(lat2, lon2, lat2.shape, box, 280, 180)
    tlat, tlon = va.texel_centers(box, 280, 180)
    fy, fx = tlat - 30.0, tlon + 110.0  # fractional grid position, 1 degree cells
    # Well inside the domain and well away from a rounding boundary, the
    # nearest point is unambiguous: it is the rounded grid position.
    clear = (fy > 0.2) & (fy < 9.8) & (fx > 0.2) & (fx < 19.8)
    clear &= (np.abs(fy - np.rint(fy)) < 0.3) & (np.abs(fx - np.rint(fx)) < 0.3)
    pick = np.full(280 * 180, -1)
    pick[rg.valid] = rg.index
    pick = pick.reshape(180, 280)
    want = np.rint(fy).astype(int) * 21 + np.rint(fx).astype(int)
    assert clear.sum() > 1000
    assert np.array_equal(pick[clear], want[clear])
    # Every texel inside the grid's cells is kept; a whole cell beyond
    # the edge is not.
    within = (fy >= 0) & (fy <= 10) & (fx >= 0) & (fx <= 20)
    assert (pick[within] >= 0).all()
    beyond = (fy < -1) | (fy > 11) | (fx < -1) | (fx > 21)
    assert (pick[beyond] == -1).all()
    filled = rg.to_raster(np.ones(rg.columns, np.float32))
    assert np.isnan(filled[beyond]).all() and (filled[within] == 1).all()


# --- the whole run on a synthetic model ----------------------------------------

SRCS = [
    "https://example.test/m.t00z.f01.grib2",
    "https://example.test/m.t00z.f02.grib2",
]


class _Model:
    """A 4-level model on a coarse lat-lon grid inside the box.

    Level k's geopotential is ``(k + 1) * 1000 + 50 * row`` metres over a
    surface at ``40 * col``, and its value ``(k + 1) * 10 + col``, so
    every column has its own heights and values to get wrong. Frames are
    kept in ``frames`` rather than written, so a run needs no Pillow.
    """

    LEVELS = 4

    def __init__(
        self,
        near_offset: float | None = None,
        *,
        near_m: int = 8,
        valid: dict[str, str] | None = None,
    ) -> None:
        self.lat = np.linspace(30.0, 40.0, 11)
        self.lon = np.linspace(-110.0, -90.0, 21)
        self.lat2, self.lon2 = np.meshgrid(self.lat, self.lon, indexing="ij")
        self.rows, self.cols = np.indices(self.lat2.shape)
        self.near_offset = near_offset
        self.near_m = near_m
        self.valid = valid or {}
        lines = []
        offset = 0
        self.payload = {}
        n = 1
        for k in range(self.LEVELS):
            for var in ("HGT", "MASSDEN"):
                lines.append(f"{n}:{offset}:d=1:{var}:{k + 1} hybrid level:anl:")
                self.payload[offset] = (var, k)
                offset += 100
                n += 1
        lines.append(f"{n}:{offset}:d=1:HGT:surface:anl:")
        self.payload[offset] = ("HGT", "surface")
        offset += 100
        n += 1
        lines.append(f"{n}:{offset}:d=1:MASSDEN:{near_m} m above ground:anl:")
        self.payload[offset] = ("MASSDEN", "near")
        self.idx = va.parse_idx(lines)
        self.fetched = []
        self.frames: dict[str, np.ndarray] = {}

    def inventory(self, src, *, unsigned=False):
        return self.idx

    def fetch(self, src, records, *, unsigned=False):
        self.fetched.append(src)
        return [f"{src}|{r.offset}".encode() for r in records]

    def decode(self, msg, *, coords=False):
        src, _, offset = msg.decode().rpartition("|")
        var, k = self.payload[int(offset)]
        if k == "surface":
            vals, kind, level = 40.0 * self.cols, "surface", 0
        elif k == "near":
            base = 10.0 + self.cols
            vals = base + (self.near_offset or 0.0)
            kind, level = "heightAboveGround", self.near_m
        elif var == "HGT":
            vals, kind, level = (k + 1) * 1000.0 + 50.0 * self.rows, "hybrid", k + 1
        else:
            vals, kind, level = (k + 1) * 10.0 + self.cols, "hybrid", k + 1
        dec = va.Decoded(
            values=vals.astype(np.float32).reshape(-1),
            grid_key="g",
            shape=self.lat2.shape,
            step=0.01,
            type_of_level=kind,
            level=float(level),
            valid=self.valid.get(src),
            param=va.GEOPOTENTIAL_HEIGHT if var == "HGT" else (0, 20, 0),
        )
        if coords:
            dec.lat, dec.lon = self.lat2.reshape(-1), self.lon2.reshape(-1)
        return dec

    def write(self, img, dest):
        self.frames[str(dest)] = img.copy()

    def expected(self, row, col, h):
        """The value at height ``h`` above ground in source column (row, col)."""
        lat = self.lat2[row, col]
        surface = va.geometric_height(40.0 * col, lat)
        z = [
            va.geometric_height((k + 1) * 1000.0 + 50.0 * row, lat) - surface
            for k in range(self.LEVELS)
        ]
        v = [(k + 1) * 10.0 + col for k in range(self.LEVELS)]
        if h > z[-1]:
            return math.nan
        if h <= z[0]:
            return v[0]
        return float(np.interp(h, z, v))


def _run(tmp_path, model, **over):
    pytest.importorskip("scipy")
    opts = va.VolumeAtlasOptions(
        inputs=list(SRCS),
        output_dir=str(tmp_path / "frames"),
        layout_file=str(tmp_path / "layout.json"),
        color_scale_file=str(tmp_path / "scale.json"),
        var="MASSDEN",
        vmin=0.0,
        vmax=60.0,
        # 3500 m is above the model's top in about an eighth of the
        # columns (east and south, where the ground is high and the
        # levels low), which the round trip needs to see coded 0.
        heights=[0.0, 1500.0, 2500.0, 3500.0],
        grid="4x4",
        extent=[-112.0, -88.0, 28.0, 42.0],
        units="ug m-3",
    )
    for key, value in over.items():
        setattr(opts, key, value)
    summary = va.build_volume_atlas(
        opts,
        decode=model.decode,
        fetch=model.fetch,
        inventory=model.inventory,
        write_frame=model.write,
    )
    return opts, summary


def _tile(img, layout, at):
    t = layout["tile"]
    cols = layout["grid"]["cols"]
    x = (at["slot"] % cols) * t["pitch"]["width"] + t["gutter"]
    y = (at["slot"] // cols) * t["pitch"]["height"] + t["gutter"]
    return img[y : y + t["height"], x : x + t["width"]]


def test_round_trip_within_one_code(tmp_path):
    model = _Model()
    opts, summary = _run(tmp_path, model)
    assert model.fetched == opts.inputs
    assert [Path(p).name for p in summary["outputs"]] == [
        "m.t00z.f01.png",
        "m.t00z.f02.png",
    ]
    layout = json.loads((tmp_path / "layout.json").read_text())
    assert layout["box"] == {"n": 42.0, "s": 28.0, "w": -112.0, "e": -88.0}
    assert layout["heightSource"] == "model-geopotential"
    assert layout["nearSurface"] == "held"  # no near-surface record given
    img = model.frames[summary["outputs"][0]]
    assert img.shape == (2048, 4096) and img.dtype == np.uint8

    t = layout["tile"]
    # The source column each texel took, from the regridder the run used
    # (its choice is tested on its own above); this test is about what
    # happens to the column afterwards.
    rg = va.NearestRegridder(
        model.lat2, model.lon2, model.lat2.shape, layout["box"], t["width"], t["height"]
    )
    pick = np.full(t["width"] * t["height"], -1)
    pick[rg.valid] = rg.index
    pick = pick.reshape(t["height"], t["width"])
    inside = pick >= 0
    row, col = np.divmod(np.maximum(pick, 0), model.lat2.shape[1])
    half_step = 60.0 / 254 / 2
    sample = np.argwhere(inside)[::997]
    above_top = 0
    for i, lv in enumerate(layout["levels"]):
        codes = _tile(img, layout, lv["at"])
        assert (codes[~inside] == 0).all(), "outside the model's domain is no data"
        assert (codes[inside] >= va.DATA_MIN_LUMA).any()
        for y, x in sample:
            want = model.expected(row[y, x], col[y, x], lv["heightM"])
            got = (
                (float(codes[y, x]) - va.DATA_MIN_LUMA)
                / (255 - va.DATA_MIN_LUMA)
                * 60.0
            )
            if math.isnan(want):
                above_top += 1
                assert codes[y, x] == 0, "above the model's top is no data"
            else:
                assert abs(got - want) <= half_step + 1e-6, (i, y, x, got, want)
    assert above_top > 0, "the sample should reach above the model's top"

    st = layout["surfaceTile"]
    surf = _tile(img, layout, st["at"])
    elev = surf.astype(float) / 255 * (st["vmax"] - st["vmin"]) + st["vmin"]
    y, x = sample[len(sample) // 2]
    assert abs(elev[y, x] - 40.0 * col[y, x]) <= (st["vmax"] - st["vmin"]) / 255
    # Outside the domain the ground takes the nearest in-domain height,
    # not the range's floor: east of the domain that is the high eastern
    # edge, so no cliff down to 0 along it.
    mid = np.flatnonzero(inside.any(axis=1))
    y = mid[len(mid) // 2]
    east = np.flatnonzero(inside[y])[-1]
    assert surf[y, east] > 0
    assert (surf[y, east + 1 :] == surf[y, east]).all()

    scale = json.loads((tmp_path / "scale.json").read_text())
    assert (scale["vmin"], scale["vmax"], scale["units"]) == (0.0, 60.0, "ug m-3")
    assert scale["dataMinLuma"] == va.DATA_MIN_LUMA and "transparentRange" not in scale
    assert summary["records"] == 2 * 9
    assert summary["valid_times"] is None  # the stand-in names no valid time
    assert summary["clipping"]["share_above_vmax"] == 0
    assert [lv["heightM"] for lv in summary["clipping"]["levels"]] == opts.heights
    p50, p99 = summary["lowest_level_m"]
    assert 0 < p50 <= p99 < 1600
    # 24 x 14 degrees on a 1008 x 496 raster, at 35 N.
    assert summary["texel_km"] == pytest.approx([2.17, 3.14], abs=0.01)


def test_near_surface_record_that_repeats_the_lowest_level_is_held(tmp_path):
    model = _Model(near_offset=0.0)
    _run(tmp_path, model, near_surface="MASSDEN:8 m above ground")
    assert json.loads((tmp_path / "layout.json").read_text())["nearSurface"] == "held"


def test_near_surface_record_that_differs_is_a_field(tmp_path):
    model = _Model(near_offset=-5.0)
    _run(tmp_path, model, near_surface="MASSDEN:8 m above ground")
    assert json.loads((tmp_path / "layout.json").read_text())["nearSurface"] == "field"


def test_near_surface_record_above_the_lowest_level_is_refused(tmp_path):
    # The lowest level sits 200 to 1500 m up; a "near-surface" record at
    # 2000 m would fill the column under it from above it.
    model = _Model(near_m=2000)
    with pytest.raises(ValueError, match="not below the lowest usable model level"):
        _run(tmp_path, model, near_surface="MASSDEN:2000 m above ground")
    assert model.frames == {}


def test_near_surface_record_is_used_only_where_the_lowest_level_is_above_it(
    tmp_path,
):
    # The lowest level sits 200 to 1500 m up, about 850 m in the middle. A
    # record at 900 m fills the columns whose lowest level is higher and
    # is left out where it is lower (that level is held down), rather
    # than refusing the run or sitting out of order in those columns.
    model = _Model(near_offset=-5.0, near_m=900)
    _, summary = _run(tmp_path, model, near_surface="MASSDEN:900 m above ground")
    layout = json.loads((tmp_path / "layout.json").read_text())
    assert layout["nearSurface"] == "field"
    t = layout["tile"]
    rg = va.NearestRegridder(
        model.lat2, model.lon2, model.lat2.shape, layout["box"], t["width"], t["height"]
    )
    pick = np.full(t["width"] * t["height"], -1)
    pick[rg.valid] = rg.index
    pick = pick.reshape(t["height"], t["width"])
    ground = next(lv for lv in layout["levels"] if lv["heightM"] == 0.0)
    codes = _tile(model.frames[summary["outputs"][0]], layout, ground["at"])
    half_step = 60.0 / 254 / 2
    seen = set()
    for y, x in np.argwhere(pick >= 0)[::499]:
        row, col = divmod(int(pick[y, x]), model.lat2.shape[1])
        lat = model.lat2[row, col]
        lowest = va.geometric_height(1000.0 + 50.0 * row, lat) - va.geometric_height(
            40.0 * col, lat
        )
        filled = lowest > 900
        seen.add(filled)
        want = (5.0 if filled else 10.0) + col
        got = (float(codes[y, x]) - va.DATA_MIN_LUMA) / (255 - va.DATA_MIN_LUMA) * 60.0
        assert abs(got - want) <= half_step + 1e-6, (y, x, filled, got, want)
    assert seen == {True, False}, "the sample should see both kinds of column"


def test_several_frames_a_step_carry_a_header_and_suffixed_names(tmp_path):
    model = _Model()
    _, summary = _run(tmp_path, model, frames_per_step=2)
    names = [Path(p).name for p in summary["outputs"]]
    assert names == [
        "m.t00z.f01_f0.png",
        "m.t00z.f01_f1.png",
        "m.t00z.f02_f0.png",
        "m.t00z.f02_f1.png",
    ]
    layout = json.loads((tmp_path / "layout.json").read_text())
    hx, hy = layout["header"]["x"], layout["header"]["y"]
    for n, path in enumerate(summary["outputs"]):
        img = model.frames[path]
        bits = [int(img[hy + 32, hx + b * 64 + 32] == 255) for b in range(24)]
        assert _decode_header(bits) == (n // 2, n % 2)


def test_valid_times_are_reported_and_must_rise(tmp_path):
    hours = ["2023-06-07T16:00Z", "2023-06-07T17:00Z"]
    model = _Model(valid=dict(zip(SRCS, hours, strict=True)))
    _, summary = _run(tmp_path, model)
    assert summary["valid_times"] == hours
    backwards = _Model(valid=dict(zip(SRCS, hours[::-1], strict=True)))
    with pytest.raises(ValueError, match="do not rise in input order"):
        _run(tmp_path / "backwards", backwards)


def test_valid_times_must_be_evenly_spaced():
    assert va._valid_times_problem(["2023-06-07T16:00Z", "2023-06-07T17:00Z"]) is None
    problem = va._valid_times_problem(
        ["2023-06-07T16:00Z", "2023-06-07T17:00Z", "2023-06-07T19:00Z"]
    )
    assert "unevenly spaced" in problem


def test_records_of_one_input_valid_at_different_times_are_refused(tmp_path):
    model = _Model(valid=dict.fromkeys(SRCS, "2023-06-07T16:00Z"))
    real = model.decode

    def stale_height(msg, *, coords=False):
        dec = real(msg, coords=coords)
        if dec.param == va.GEOPOTENTIAL_HEIGHT and dec.level == 2:
            dec.valid = "2023-06-07T15:00Z"
        return dec

    model.decode = stale_height
    with pytest.raises(ValueError, match="valid at different times"):
        _run(tmp_path, model)
    assert model.frames == {}


def test_a_surface_record_valid_at_another_time_is_refused(tmp_path):
    # The surface places every level, so it is held to the same timestep.
    model = _Model(valid=dict.fromkeys(SRCS, "2023-06-07T16:00Z"))
    real = model.decode

    def stale_surface(msg, *, coords=False):
        dec = real(msg, coords=coords)
        if dec.type_of_level == "surface":
            dec.valid = "2023-06-07T15:00Z"
        return dec

    model.decode = stale_surface
    with pytest.raises(ValueError, match="valid at different times"):
        _run(tmp_path, model)
    assert model.frames == {}


@pytest.mark.parametrize(("kind", "level"), [("hybrid", 3.0), ("surface", 0.0)])
def test_a_height_record_that_is_not_geopotential_height_is_refused(
    tmp_path, kind, level
):
    model = _Model()
    real = model.decode

    def other_param(msg, *, coords=False):
        dec = real(msg, coords=coords)
        if (
            dec.param == va.GEOPOTENTIAL_HEIGHT
            and dec.type_of_level == kind
            and dec.level == level
        ):
            dec.param = (0, 3, 6)
        return dec

    model.decode = other_param
    with pytest.raises(ValueError, match="not geopotential height"):
        _run(tmp_path, model)
    assert model.frames == {}


def test_a_level_above_the_model_top_in_most_columns_is_refused(tmp_path):
    model = _Model()
    with pytest.raises(ValueError, match="9000 m has no value in 100%"):
        _run(tmp_path, model, heights=[0.0, 1500.0, 9000.0])
    assert model.frames == {}


def test_a_field_that_never_rises_above_vmin_is_refused(tmp_path):
    # The field's units against the scale's, off by 1e9: every texel
    # codes 0, and the volume would publish as empty air.
    model = _Model()
    with pytest.raises(ValueError, match="no texel of any level codes above"):
        _run(tmp_path, model, scale_factor=1e-9)


def test_clipping_is_reported_per_level_and_warned_above_one_percent(tmp_path, caplog):
    model = _Model()
    with caplog.at_level(logging.WARNING):
        _, summary = _run(tmp_path, model, vmax=30.0)
    clip = summary["clipping"]
    assert clip["share_above_vmax"] > va.CLIP_WARN_SHARE
    low, *_, high = clip["levels"]
    # At the ground the field is 10..30, at 3500 m 30..60.
    assert low["share_above_vmax"] == 0 and low["max"] == pytest.approx(30.0)
    assert high["share_above_vmax"] > 0.5 and 30.0 < high["max"] <= 60.0
    assert "clip to the top of the palette" in caplog.text


def test_run_refuses_before_fetching(tmp_path):
    model = _Model()
    with pytest.raises(ValueError, match="from 0"):
        _run(tmp_path, model, vmin=1.0)
    with pytest.raises(ValueError, match="mixing ratio"):
        _run(tmp_path, model, units="ug/kg")
    with pytest.raises(ValueError, match="needs --units"):
        _run(tmp_path, model, units=None)
    with pytest.raises(ValueError, match="--heights must rise"):
        _run(tmp_path, model, heights=[0.0, 0.0])
    with pytest.raises(ValueError, match="west east south north"):
        _run(tmp_path, model, extent=[1.0, 2.0])
    assert model.fetched == []


def test_every_inventory_is_selected_before_the_first_fetch(tmp_path):
    model = _Model()
    real = model.inventory

    def second_lacks_the_field(src, *, unsigned=False):
        recs = real(src)
        return recs if src == SRCS[0] else [r for r in recs if r.var != "MASSDEN"]

    model.inventory = second_lacks_the_field
    with pytest.raises(ValueError, match="no MASSDEN records"):
        _run(tmp_path, model)
    assert model.fetched == []


def test_a_missing_decoder_is_refused_before_fetching(tmp_path, monkeypatch):
    # The default decoder needs eccodes; a run without it says so before
    # it spends a fetch, not at the first decode.
    monkeypatch.setitem(sys.modules, "eccodes", None)
    model = _Model()
    opts = va.VolumeAtlasOptions(
        inputs=list(SRCS),
        output_dir=str(tmp_path / "frames"),
        layout_file=str(tmp_path / "layout.json"),
        var="MASSDEN",
        vmin=0.0,
        vmax=60.0,
        units="ug m-3",
    )
    with pytest.raises(ValueError, match="needs eccodes to decode GRIB2"):
        va.build_volume_atlas(
            opts, fetch=model.fetch, inventory=model.inventory, write_frame=model.write
        )
    assert model.fetched == []


def test_run_refuses_a_directory_holding_other_frames(tmp_path):
    (tmp_path / "frames").mkdir()
    (tmp_path / "frames" / "stale.png").write_bytes(b"x")
    model = _Model()
    with pytest.raises(ValueError, match="empty directory"):
        _run(tmp_path, model)
    assert model.fetched == []


def test_run_refuses_an_output_dir_that_is_a_file(tmp_path):
    (tmp_path / "frames").write_bytes(b"x")
    model = _Model()
    with pytest.raises(ValueError, match="is a file, not a directory"):
        _run(tmp_path, model)
    assert model.fetched == []


def test_run_refuses_a_mislabelled_record(tmp_path):
    model = _Model()
    real = model.decode

    def wrong_level(msg, *, coords=False):
        dec = real(msg, coords=coords)
        if dec.type_of_level == "hybrid" and dec.level == 2:
            dec.level = 3.0
        return dec

    model.decode = wrong_level
    with pytest.raises(ValueError, match="does the .idx belong"):
        _run(tmp_path, model)


# --- eccodes on real GRIB2 -------------------------------------------------------


def _eccodes():
    try:
        import eccodes

        eccodes.codes_get_api_version()
    except Exception:  # ImportError, or RuntimeError without the library
        pytest.skip("eccodes library not available")
    return eccodes


def _message(ec, *, category, number, type_of_level, level, values):
    gid = ec.codes_grib_new_from_samples("regular_ll_sfc_grib2")
    try:
        ec.codes_set(gid, "Ni", values.shape[1])
        ec.codes_set(gid, "Nj", values.shape[0])
        ec.codes_set(gid, "latitudeOfFirstGridPointInDegrees", 40.0)
        ec.codes_set(gid, "latitudeOfLastGridPointInDegrees", 30.0)
        ec.codes_set(gid, "longitudeOfFirstGridPointInDegrees", 250.0)
        ec.codes_set(gid, "longitudeOfLastGridPointInDegrees", 270.0)
        ec.codes_set(gid, "iDirectionIncrementInDegrees", 1.0)
        ec.codes_set(gid, "jDirectionIncrementInDegrees", 1.0)
        ec.codes_set(gid, "discipline", 0)
        ec.codes_set(gid, "parameterCategory", category)
        ec.codes_set(gid, "parameterNumber", number)
        ec.codes_set(gid, "typeOfLevel", type_of_level)
        ec.codes_set(gid, "level", level)
        ec.codes_set_values(gid, values.reshape(-1).astype(float))
        return ec.codes_get_message(gid)
    finally:
        ec.codes_release(gid)


def test_decode_message_reads_values_coords_and_level():
    ec = _eccodes()
    values = np.arange(11 * 21, dtype=float).reshape(11, 21)
    msg = _message(
        ec, category=3, number=5, type_of_level="hybrid", level=7, values=values
    )
    dec = va.decode_message(msg, coords=True)
    assert dec.shape == (11, 21)
    assert dec.type_of_level == "hybrid" and dec.level == 7
    assert np.allclose(dec.values.reshape(11, 21), values, atol=dec.step)
    assert dec.lat[0] == pytest.approx(40.0) and dec.lon[-1] == pytest.approx(270.0)
    va.check_level(va.IdxRecord("1", 0, None, "HGT", "7 hybrid level"), dec)
    with pytest.raises(ValueError, match="decodes as"):
        va.check_level(va.IdxRecord("1", 0, None, "HGT", "8 hybrid level"), dec)


def test_whole_run_on_a_local_grib2_with_its_idx(tmp_path):
    pytest.importorskip("scipy")
    pytest.importorskip("PIL")
    ec = _eccodes()
    rows, cols = np.indices((11, 21)).astype(float)
    msgs, lines, offset = [], [], 0

    def add(label, **kw):
        nonlocal offset
        msg = _message(ec, **kw)
        lines.append(f"{len(msgs) + 1}:{offset}:d=1:{label}:anl:")
        msgs.append(msg)
        offset += len(msg)

    for k in range(3):
        add(
            f"HGT:{k + 1} hybrid level",
            category=3,
            number=5,
            type_of_level="hybrid",
            level=k + 1,
            values=(k + 1) * 1000.0 + 0 * rows,
        )
        add(
            f"MASSDEN:{k + 1} hybrid level",
            category=20,
            number=0,
            type_of_level="hybrid",
            level=k + 1,
            values=(k + 1) * 10.0 + cols,
        )
    add(
        "HGT:surface",
        category=3,
        number=5,
        type_of_level="surface",
        level=0,
        values=0 * rows,
    )
    grib = tmp_path / "m.f01.grib2"
    grib.write_bytes(b"".join(msgs))
    (tmp_path / "m.f01.grib2.idx").write_text("\n".join(lines) + "\n")
    opts = va.VolumeAtlasOptions(
        inputs=[str(grib)],
        output_dir=str(tmp_path / "frames"),
        layout_file=str(tmp_path / "layout.json"),
        var="MASSDEN",
        vmin=0.0,
        vmax=60.0,
        heights=[0.0, 1500.0, 2900.0],
        grid="4x4",
        units="ug m-3",
    )
    summary = va.build_volume_atlas(opts)
    layout = json.loads((tmp_path / "layout.json").read_text())
    # The box is the grid's extent, rounded out to whole degrees.
    assert layout["box"] == {"n": 40.0, "s": 30.0, "w": -110.0, "e": -90.0}
    assert summary["records"] == 7
    assert summary["bytes_fetched"] == grib.stat().st_size
    # eccodes names the valid time the stand-in model leaves out.
    assert len(summary["valid_times"]) == 1
    from PIL import Image

    with Image.open(summary["outputs"][0]) as img:
        assert (img.mode, img.size) == ("L", (4096, 2048))


def test_decode_message_masks_a_bitmap_and_reads_ieee_packing():
    ec = _eccodes()
    values = np.arange(11 * 21, dtype=float).reshape(11, 21) * 10.0
    gid = ec.codes_new_from_message(
        _message(
            ec, category=3, number=5, type_of_level="hybrid", level=1, values=values
        )
    )
    try:
        # 9999 is eccodes' default missing value, and a height a field
        # can really take; the decoder must not mask by it.
        values[0, :3] = 9999.0
        ec.codes_set(gid, "bitmapPresent", 1)
        ec.codes_set(gid, "missingValue", -1.0)
        flat = values.reshape(-1).copy()
        flat[5] = -1.0
        ec.codes_set_values(gid, flat)
        masked = ec.codes_get_message(gid)
        ec.codes_set(gid, "packingType", "grid_ieee")
        ieee = ec.codes_get_message(gid)
    finally:
        ec.codes_release(gid)
    dec = va.decode_message(masked)
    assert np.isnan(dec.values[5]) and np.isfinite(np.delete(dec.values, 5)).all()
    assert dec.values[0] == pytest.approx(9999.0, abs=dec.step)
    assert dec.param == va.GEOPOTENTIAL_HEIGHT
    assert dec.step > 0
    assert va.decode_message(ieee).step == 0.0


# --- the CLI ---------------------------------------------------------------------


def test_cli_inputs_extend_across_repeated_flags():
    ns = _parser().parse_args(
        [
            "volume-atlas",
            "--inputs",
            "a",
            "--inputs",
            "b",
            "c",
            "--heights",
            "0",
            "--heights",
            "100",
        ]
    )
    assert ns.inputs == ["a", "b", "c"]
    assert ns.heights == [0.0, 100.0]
    assert ns.func.__name__ == "handle_volume_atlas"


@pytest.mark.parametrize(
    "argv",
    [
        [
            "volume-atlas",
            "--inputs",
            "a",
            "--output-dir",
            "o",
            "--layout-file",
            "l",
            "--var",
            "V",
        ],
        [
            "volume-atlas",
            "--output-dir",
            "o",
            "--layout-file",
            "l",
            "--var",
            "V",
            "--vmin",
            "0",
            "--vmax",
            "1",
        ],
        [
            "volume-atlas",
            "--inputs",
            "a",
            "--output-dir",
            "o",
            "--layout-file",
            "l",
            "--var",
            "V",
            "--vmin",
            "0",
            "--vmax",
            "1",
            "--extent",
            "1",
            "2",
        ],
        [
            "volume-atlas",
            "--inputs",
            "a",
            "--output-dir",
            "o",
            "--layout-file",
            "l",
            "--var",
            "V",
            "--vmin",
            "0",
            "--vmax",
            "1",
            "--gutter",
            "0",
        ],
    ],
)
def test_cli_errors_exit_2(argv):
    ns = _parser().parse_args(argv)
    assert ns.func(ns) == 2


_CLI_BASE = [
    "volume-atlas",
    "--inputs",
    "a.grib2",
    "--output-dir",
    "o",
    "--layout-file",
    "l.json",
    "--var",
    "MASSDEN",
    "--vmin",
    "0",
    "--vmax",
    "335",
]


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ([], "needs --units"),
        (["--units", "ug/kg"], "mixing ratio"),
        (["--units", "ug m-3", "--heights", "100", "0"], "--heights must rise"),
        (["--units", "ug m-3", "--scale-factor", "0"], "--scale-factor"),
        (["--units", "ug m-3", "--color-scale-file", "l.json"], "different files"),
    ],
)
def test_cli_errors_say_why(tmp_path, monkeypatch, caplog, extra, message):
    monkeypatch.chdir(tmp_path)
    ns = _parser().parse_args(_CLI_BASE + extra)
    with caplog.at_level(logging.ERROR):
        assert ns.func(ns) == 2
    assert message in caplog.text


def test_cli_os_errors_exit_2(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)

    def unreadable(opts):
        raise PermissionError(13, "Permission denied", "a.grib2")

    monkeypatch.setattr(va, "build_volume_atlas", unreadable)
    ns = _parser().parse_args(_CLI_BASE + ["--units", "ug m-3"])
    with caplog.at_level(logging.ERROR):
        assert ns.func(ns) == 2
    assert "Permission denied" in caplog.text


def test_cli_errors_are_sanitized(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)

    def unreachable(opts):
        raise ValueError(
            "could not read https://user:hunter2@example.org/m.grib2?sig=abc123"
        )

    monkeypatch.setattr(va, "build_volume_atlas", unreachable)
    ns = _parser().parse_args(_CLI_BASE + ["--units", "ug m-3"])
    with caplog.at_level(logging.ERROR):
        assert ns.func(ns) == 2
    assert "could not read" in caplog.text
    assert "hunter2" not in caplog.text and "abc123" not in caplog.text


def test_cli_refuses_before_fetching_the_palette(tmp_path, monkeypatch, caplog):
    import zyra.visualization.cli_utils as cu

    monkeypatch.chdir(tmp_path)
    fetched = []
    monkeypatch.setattr(cu, "load_palette_spec", lambda src: fetched.append(src))
    ns = _parser().parse_args(
        _CLI_BASE + ["--cmap-file", "https://example.org/smoke.json"]
    )
    with caplog.at_level(logging.ERROR):
        assert ns.func(ns) == 2
    assert "needs --units" in caplog.text
    assert fetched == []


def test_cli_passes_the_palette_to_the_run(tmp_path, monkeypatch):
    import zyra.visualization.cli_utils as cu

    monkeypatch.chdir(tmp_path)
    spec = {"type": "continuous", "base": "YlOrBr"}
    monkeypatch.setattr(cu, "load_palette_spec", lambda src: spec)
    seen = []
    monkeypatch.setattr(
        va, "build_volume_atlas", lambda opts: seen.append(opts) or {"outputs": []}
    )
    ns = _parser().parse_args(
        _CLI_BASE + ["--units", "ug m-3", "--cmap-file", "smoke.json"]
    )
    assert ns.func(ns) == 0
    assert seen[0].palette == spec


def test_cli_choices_match_the_core():
    """The parser spells its choices out (no heavy import at registration);
    they must still be the core's."""
    sub = next(
        a for a in _parser()._actions if isinstance(a, argparse._SubParsersAction)
    )
    by_dest = {a.dest: a for a in sub.choices["volume-atlas"]._actions}
    assert list(by_dest["frame"].choices) == list(va.FRAME_SHAPES)
    assert list(by_dest["level_type"].choices) == list(va.LEVEL_KINDS)
    assert list(by_dest["extinction"].choices) == list(va.EXTINCTIONS)
    assert list(by_dest["frames_per_step"].choices) == list(
        range(1, va.MAX_FRAMES_PER_STEP + 1)
    )


# --- the API model ------------------------------------------------------------------


_API_BASE = {
    "inputs": ["a", "b"],
    "output_dir": "o",
    "layout_file": "l.json",
    "var": "MASSDEN",
    "vmin": 0,
    "vmax": 335,
    "units": "ug m-3",
}


def test_api_model_accepts_what_the_core_accepts():
    from zyra.api.schemas.domain_args import VisualizeVolumeAtlasArgs, resolve_model

    assert resolve_model("visualize", "volume-atlas") is VisualizeVolumeAtlasArgs
    ok = VisualizeVolumeAtlasArgs(**_API_BASE)
    assert ok.inputs == ["a", "b"]
    VisualizeVolumeAtlasArgs(
        **{
            **_API_BASE,
            "units": None,
            "extinction": "palette",
            "vmin": 250,
            "vmax": 320,
        }
    )


@pytest.mark.parametrize(
    "bad",
    [
        {"vmin": None},
        {"extent": [1, 2, 3]},
        {"grid": "four"},
        {"frame": "1920x1080"},
        {"gutter": 4},
        {"frames_per_step": 5},
        {"heights": [100, 0]},
        {"extinction": "fog"},
        {"vmin": 2},
        {"units": "ug/kg"},
        {"units": None},
        {"var": " "},
        {"output_dir": ""},
        {"layout_file": ""},
        {"scale_factor": 0},
        {"color_scale_file": "l.json"},
        {"output_names": ["one.png"]},
        {"default_exaggeration": 5000},
    ],
)
def test_api_model_refuses_what_the_core_refuses(bad):
    """Both refuse; where the refusal is the core's own, in its words.

    A field the request model checks itself (a list's length, a
    pattern) is refused there first, in the model's words; the rest
    reach the core's ``validate_options``.
    """
    from pydantic import ValidationError

    from zyra.api.schemas.domain_args import VisualizeVolumeAtlasArgs

    args = {**_API_BASE, **bad}
    with pytest.raises(ValidationError) as caught:
        VisualizeVolumeAtlasArgs(**args)
    try:
        va.validate_options(va.VolumeAtlasOptions(**args))
    except ValueError as exc:
        if caught.value.errors()[0]["loc"] == ():
            assert str(exc) in str(caught.value)
    except TypeError:
        pass  # a type the request model refuses before the core sees it
    else:
        pytest.fail(f"the core accepts {bad}, the API refuses it")


def test_encode_level_reserves_code_0_for_no_data():
    vals = np.array([[np.nan, 0.0, 30.0], [60.0, 90.0, -5.0]])
    codes = va.encode_level(vals, vmin=0.0, vmax=60.0)
    assert codes.dtype == np.uint8
    # No data, vmin, the middle, vmax, clamped above, clamped below.
    assert codes.tolist() == [[0, 1, 128], [255, 255, 1]]
    # The reader's inverse: vmin + (c - dataMinLuma) / (255 - dataMinLuma) * span.
    back = (codes[0, 2] - va.DATA_MIN_LUMA) / (255 - va.DATA_MIN_LUMA) * 60.0
    assert abs(back - 30.0) <= 60.0 / 254 / 2
    with pytest.raises(ValueError, match="2-D"):
        va.encode_level(np.zeros(3), vmin=0.0, vmax=1.0)


def test_volume_color_scale_declares_the_no_data_code():
    scale = {"stops": [], "vmin": 0.0, "vmax": 1.0, "transparentRange": 0.046875}
    out = va.volume_color_scale(scale)
    # The reader refuses a transparentRange that disagrees with dataMinLuma.
    assert out == {"stops": [], "vmin": 0.0, "vmax": 1.0, "dataMinLuma": 1}
    assert "transparentRange" in scale  # the caller's dict is left alone
