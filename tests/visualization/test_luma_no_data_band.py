# SPDX-License-Identifier: Apache-2.0
"""Tests for the data-encoded heatmap's no-data band (``--data-min-luma``).

Without a band, missing data and ``--vmin`` share code 0, so a reader
cannot say "no data here" where it would otherwise say "the bottom of
the scale". With one, the codes below the band are missing data alone
and the sidecar declares ``dataMinLuma``. The load-bearing properties:

- the frame and its sidecar agree, or every value a reader reports is
  shifted by the band's width (``test_round_trip_with_a_band``);
- a palette's ``transparentRange`` reaches the sidecar only where it
  agrees with the band, since TerraViz's parser refuses the sidecar
  otherwise (``test_transparent_range_survives_only_where_it_agrees``);
- no band is exactly the old behaviour (``test_band_zero_is_the_old_encoding``).
"""

from __future__ import annotations

import argparse
import json
import math

import numpy as np
import pytest

from zyra.visualization.luma_writer import (
    MAX_DATA_MIN_LUMA,
    NO_DATA_CODE,
    build_color_scale,
    check_data_min_luma,
    normalize_to_luma,
)


def _ns(**over):
    from zyra.visualization.cli_register import register_cli

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_cli(sub)
    argv = ["heatmap"]
    for key, value in over.items():
        flag = "--" + key.replace("_", "-")
        if value is True:
            argv.append(flag)
        elif value is not None:
            argv.extend([flag, str(value)])
    return parser.parse_args(argv)


class TestEncoding:
    def test_band_moves_vmin_off_the_no_data_code(self):
        data = np.array([[np.nan, 0.0, 100.0], [50.0, -np.inf, np.inf]])
        codes = normalize_to_luma(data, vmin=0, vmax=100, data_min_luma=1)
        assert codes[0, 0] == NO_DATA_CODE  # NaN
        assert codes[0, 1] == 1  # vmin is the first data code
        assert codes[0, 2] == 255  # vmax
        assert codes[1, 0] == 1 + round(0.5 * 254)  # 128
        # Infinities are values past the ends, not missing data: they
        # clamp like any outlier and never land in the band.
        assert codes[1, 1] == 1
        assert codes[1, 2] == 255

    def test_masked_cells_are_missing_data(self):
        data = np.ma.masked_array([[1.0, 0.0]], mask=[[True, False]])
        codes = normalize_to_luma(data, vmin=0, vmax=2, data_min_luma=1)
        assert codes.tolist() == [[NO_DATA_CODE, 1]]

    def test_a_wider_band_leaves_every_code_below_it_unused(self):
        rng = np.random.default_rng(7)
        data = rng.uniform(-10, 10, size=(32, 32))
        data[::5, ::3] = np.nan
        codes = normalize_to_luma(data, vmin=-10, vmax=10, data_min_luma=12)
        present = codes[np.isfinite(data)]
        assert present.min() >= 12
        assert set(np.unique(codes[np.isnan(data)]).tolist()) == {NO_DATA_CODE}
        assert not np.any((codes > NO_DATA_CODE) & (codes < 12))

    @staticmethod
    def _old_normalize(data, *, vmin, vmax):
        """The encoder as it stood before the band, frozen (d048f52)."""
        arr = np.asarray(data)
        if np.ma.isMaskedArray(data):
            arr = np.ma.filled(data.astype("float64"), np.nan)
        arr = arr.astype("float64", copy=False)
        t = (arr - float(vmin)) / (float(vmax) - float(vmin))
        t = np.clip(t, 0.0, 1.0)
        t = np.where(np.isfinite(t), t, 0.0)
        return np.rint(t * 255.0).astype("uint8")

    @pytest.mark.parametrize("dtype", ["float64", "float32", "int16"])
    @pytest.mark.parametrize(("vmin", "vmax"), [(-3, 9), (9, -3), (0, 0.00035)])
    def test_band_zero_is_the_old_encoding(self, dtype, vmin, vmax):
        rng = np.random.default_rng(11)
        data = rng.uniform(min(vmin, vmax) - 1, max(vmin, vmax) + 1, size=(16, 24))
        if dtype == "int16":
            data = np.rint(data * 10).astype(dtype)
        else:
            data = data.astype(dtype)
            data[2, 3] = np.nan
            data[4, 5] = np.inf
            data[6, 7] = -np.inf
        # Exactly half a code: rounding has to land where it always did.
        data.flat[0] = vmin + (vmax - vmin) * (0.5 / 255)
        masked = np.ma.masked_array(data, mask=np.zeros(data.shape, bool))
        masked.mask[1, 1] = True
        for arr in (data, masked):
            old = self._old_normalize(arr, vmin=vmin, vmax=vmax)
            assert np.array_equal(old, normalize_to_luma(arr, vmin=vmin, vmax=vmax))
            assert np.array_equal(
                old, normalize_to_luma(arr, vmin=vmin, vmax=vmax, data_min_luma=0)
            )

    def test_a_descending_scale_keeps_its_direction_inside_the_band(self):
        data = np.array([[300.0, 250.0, np.nan]])
        codes = normalize_to_luma(data, vmin=300, vmax=250, data_min_luma=1)
        assert codes.tolist() == [[1, 255, NO_DATA_CODE]]

    def test_the_input_is_left_as_it_was(self):
        # The encoder works in place on its own buffer, never the caller's.
        data = np.array([[np.nan, 5.0], [10.0, -1.0]])
        before = data.copy()
        normalize_to_luma(data, vmin=0, vmax=10, data_min_luma=1)
        assert np.array_equal(data, before, equal_nan=True)

    @pytest.mark.parametrize("lo", [1, 12, 100])
    def test_round_trip_with_a_band(self, lo):
        """Decode as TerraViz's ``lumaToValue`` does with ``dataMinLuma``.

        Half a step of the band's narrower scale, which is what rounding
        to the nearest code promises.
        """
        rng = np.random.default_rng(1234)
        vmin, vmax = 0.0, 350.0
        source = rng.uniform(vmin, vmax, size=(64, 128))
        codes = normalize_to_luma(source, vmin=vmin, vmax=vmax, data_min_luma=lo)
        recovered = vmin + (codes.astype("float64") - lo) / (255 - lo) * (vmax - vmin)
        step = (vmax - vmin) / (255 - lo)
        assert float(np.max(np.abs(recovered - source))) <= step / 2 + 1e-9


class TestCheck:
    @pytest.mark.parametrize("value", [0, 1, 12, MAX_DATA_MIN_LUMA])
    def test_accepts_a_whole_number_of_codes(self, value):
        assert check_data_min_luma(value) == value

    @pytest.mark.parametrize("value", [-1, 255, 256, 1.0, 1.5, True, "1", None])
    def test_refuses_anything_else(self, value):
        with pytest.raises(ValueError, match="--data-min-luma"):
            check_data_min_luma(value)

    def test_the_encoder_refuses_a_bad_band(self):
        with pytest.raises(ValueError, match="--data-min-luma"):
            normalize_to_luma(np.zeros((2, 2)), vmin=0, vmax=1, data_min_luma=255)


class TestSidecar:
    def test_declares_the_band(self):
        scale = build_color_scale(
            None, vmin=0, vmax=350, units="mg m-2", data_min_luma=1
        )
        assert scale["dataMinLuma"] == 1

    def test_no_band_writes_no_field(self):
        # Absent, not 0: the sidecar every reader already parses.
        assert "dataMinLuma" not in build_color_scale(None, vmin=0, vmax=1)
        assert "dataMinLuma" not in build_color_scale(
            None, vmin=0, vmax=1, data_min_luma=0
        )

    def test_stops_still_span_the_scale(self):
        # The reader maps the data codes onto the stops, so the stops
        # themselves do not move with the band.
        plain = build_color_scale(None, vmin=0, vmax=10)
        banded = build_color_scale(None, vmin=0, vmax=10, data_min_luma=1)
        assert banded["stops"] == plain["stops"]

    def test_refuses_a_bad_band(self):
        with pytest.raises(ValueError, match="--data-min-luma"):
            build_color_scale(None, vmin=0, vmax=1, data_min_luma=-1)

    def test_the_smoke_palette_loses_its_transparent_range_at_band_one(self):
        pytest.importorskip("matplotlib")
        spec = {
            "type": "continuous",
            "base": "YlOrBr",
            "transparent_range": 12,
            "blend_range": 48,
            "overall_alpha": 0.95,
        }
        scale = build_color_scale(spec, vmin=0, vmax=0.00035, data_min_luma=1)
        assert scale["dataMinLuma"] == 1
        assert "transparentRange" not in scale
        # The faint band still draws as nothing: its alpha is in the stops.
        assert all(stop["rgba"][3] == 0 for stop in scale["stops"][:12])

    @pytest.mark.parametrize("transparent_range", [1, 2, 3, 12, 13, 48, 128, 240])
    @pytest.mark.parametrize("lo", [1, 2, 12, 13, 48, 254])
    def test_transparent_range_survives_only_where_it_agrees(
        self, transparent_range, lo
    ):
        """TerraViz's ``parseColorScale`` refuses a sidecar unless
        ``Math.ceil(transparentRange * 255) === dataMinLuma``."""
        pytest.importorskip("matplotlib")
        spec = {
            "type": "continuous",
            "base": "viridis",
            "transparent_range": transparent_range,
        }
        scale = build_color_scale(spec, vmin=0, vmax=1, data_min_luma=lo)
        tr = scale.get("transparentRange")
        if tr is not None:
            assert math.ceil(tr * 255) == scale["dataMinLuma"]
        else:
            fraction = round(transparent_range / 256, 6)
            assert not (0 < fraction < 1) or math.ceil(fraction * 255) != lo

    def test_an_agreeing_transparent_range_is_kept(self):
        pytest.importorskip("matplotlib")
        spec = {"type": "continuous", "base": "YlOrBr", "transparent_range": 12}
        scale = build_color_scale(spec, vmin=0, vmax=1, data_min_luma=12)
        assert scale["transparentRange"] == pytest.approx(12 / 256, abs=1e-6)
        assert scale["dataMinLuma"] == 12


class TestCli:
    def test_parser_exposes_the_flag(self):
        ns = _ns(
            input="a.tif",
            output="o.png",
            data_encoded=True,
            vmin=0,
            vmax=1,
            data_min_luma=1,
        )
        assert ns.data_min_luma == 1
        assert _ns(input="a.tif", output="o.png").data_min_luma is None

    def test_handler_writes_banded_frames_and_a_matching_sidecar(self, tmp_path):
        pytest.importorskip("PIL")
        from PIL import Image

        from zyra.visualization.cli_heatmap import handle_heatmap

        src = tmp_path / "in.npy"
        np.save(src, np.array([[np.nan, 0.0], [100.0, 50.0]]))
        out = tmp_path / "out.png"
        sidecar = tmp_path / "scale.json"
        ns = _ns(
            input=str(src),
            output=str(out),
            data_encoded=True,
            vmin=0,
            vmax=100,
            data_min_luma=1,
            color_scale_file=str(sidecar),
        )
        assert handle_heatmap(ns) == 0
        with Image.open(out) as im:
            assert np.asarray(im).tolist() == [[NO_DATA_CODE, 1], [255, 128]]
        assert json.loads(sidecar.read_text())["dataMinLuma"] == 1

    def test_batch_mode_carries_the_band_to_every_frame(self, tmp_path):
        pytest.importorskip("PIL")
        from PIL import Image

        from zyra.visualization.cli_heatmap import handle_heatmap

        inputs = []
        for i in range(2):
            path = tmp_path / f"in{i}.npy"
            np.save(path, np.array([[np.nan, float(i)]]))
            inputs.append(str(path))
        outdir = tmp_path / "frames"
        ns = _ns(
            output_dir=str(outdir), data_encoded=True, vmin=0, vmax=1, data_min_luma=1
        )
        ns.inputs = inputs
        assert handle_heatmap(ns) == 0
        for i in range(2):
            with Image.open(outdir / f"in{i}.png") as im:
                assert np.asarray(im).tolist() == [[NO_DATA_CODE, 1 if i == 0 else 255]]

    @pytest.mark.parametrize("fill", [float("nan"), -9999.0])
    def test_geotiff_nodata_lands_in_the_band_and_a_real_zero_does_not(
        self, tmp_path, fill
    ):
        """The case the band exists for: a reprojected field whose fill is
        tagged nodata beside cells that measured exactly 0. Both a NaN fill
        and a numeric sentinel (mapped to NaN by the loader)."""
        pytest.importorskip("PIL")
        rasterio = pytest.importorskip("rasterio")
        from PIL import Image
        from rasterio.crs import CRS
        from rasterio.transform import from_bounds

        from zyra.visualization.cli_heatmap import handle_heatmap

        tif = tmp_path / "field.tif"
        data = np.array([[fill, 0.0, 2.0], [0.0, 1.0, fill]], dtype="float32")
        with rasterio.open(
            tif,
            "w",
            driver="GTiff",
            width=3,
            height=2,
            count=1,
            dtype="float32",
            crs=CRS.from_epsg(4326),
            transform=from_bounds(-3, 0, 0, 2, 3, 2),
            nodata=fill,
        ) as dst:
            dst.write(data, 1)
        out = tmp_path / "out.png"
        ns = _ns(
            input=str(tif),
            output=str(out),
            data_encoded=True,
            vmin=0,
            vmax=2,
            data_min_luma=1,
        )
        assert handle_heatmap(ns) == 0
        with Image.open(out) as im:
            # North-up, as written: row 0 is the file's first row.
            assert np.asarray(im).tolist() == [
                [NO_DATA_CODE, 1, 255],
                [1, 128, NO_DATA_CODE],
            ]

    def test_a_gdal_masked_cell_is_missing_only_when_a_band_is_kept(self, tmp_path):
        """A cell invalid only by the band's GDAL mask (no nodata tag) and a
        valid cell storing the same value: with a band, the masked one is
        missing; without one, both encode as they always did."""
        pytest.importorskip("PIL")
        rasterio = pytest.importorskip("rasterio")
        from PIL import Image
        from rasterio.crs import CRS
        from rasterio.transform import from_bounds

        from zyra.visualization.cli_heatmap import handle_heatmap

        tif = tmp_path / "masked.tif"
        data = np.array([[1.0, 1.0], [2.0, 0.0]], dtype="float32")
        with rasterio.open(
            tif,
            "w",
            driver="GTiff",
            width=2,
            height=2,
            count=1,
            dtype="float32",
            crs=CRS.from_epsg(4326),
            transform=from_bounds(0, 0, 2, 2, 2, 2),
        ) as dst:
            dst.write(data, 1)
            # Row 0, column 0 is invalid by the mask alone.
            dst.write_mask(np.array([[0, 255], [255, 255]], dtype="uint8"))
        with rasterio.open(tif) as ds:
            assert ds.nodata is None
            assert ds.read_masks(1)[0, 0] == 0

        def codes(**band):
            out = tmp_path / f"out{len(band)}.png"
            ns = _ns(
                input=str(tif),
                output=str(out),
                data_encoded=True,
                vmin=0,
                vmax=2,
                **band,
            )
            assert handle_heatmap(ns) == 0
            with Image.open(out) as im:
                return np.asarray(im).tolist()

        assert codes(data_min_luma=1) == [[NO_DATA_CODE, 128], [255, 1]]
        assert codes() == [[128, 128], [255, 0]]

    def test_a_band_without_a_sidecar_warns_that_one_written_later_needs_it(
        self, tmp_path, caplog
    ):
        pytest.importorskip("PIL")
        from zyra.visualization.cli_heatmap import handle_heatmap

        src = tmp_path / "in.npy"
        np.save(src, np.zeros((2, 2)))
        ns = _ns(
            input=str(src),
            output=str(tmp_path / "o.png"),
            data_encoded=True,
            vmin=0,
            vmax=1,
            data_min_luma=1,
        )
        with caplog.at_level("WARNING"):
            assert handle_heatmap(ns) == 0
        assert "--data-min-luma 1" in caplog.text

    def test_handler_exits_2_on_a_band_without_data_encoded(self, tmp_path):
        from zyra.visualization.cli_heatmap import handle_heatmap

        src = tmp_path / "in.npy"
        np.save(src, np.zeros((2, 2)))
        out = tmp_path / "o.png"
        ns = _ns(input=str(src), output=str(out), data_min_luma=1)
        assert handle_heatmap(ns) == 2
        assert not out.exists()

    @pytest.mark.parametrize("value", [-1, 255])
    def test_handler_exits_2_on_a_bad_band_before_writing_a_frame(
        self, tmp_path, value
    ):
        from zyra.visualization.cli_heatmap import handle_heatmap

        src = tmp_path / "in.npy"
        np.save(src, np.zeros((2, 2)))
        out = tmp_path / "o.png"
        ns = _ns(
            input=str(src),
            output=str(out),
            data_encoded=True,
            vmin=0,
            vmax=1,
            data_min_luma=value,
            color_scale_file=str(tmp_path / "s.json"),
        )
        assert handle_heatmap(ns) == 2
        assert not out.exists()
        assert not (tmp_path / "s.json").exists()


class TestApiModel:
    def test_round_trips_the_band(self):
        from zyra.api.schemas.domain_args import VisualizeHeatmapArgs

        args = VisualizeHeatmapArgs(
            input="a.tif",
            output="o.png",
            data_encoded=True,
            vmin=0,
            vmax=1,
            data_min_luma=1,
        )
        assert args.data_min_luma == 1

    def test_refuses_a_band_without_data_encoded(self):
        import pydantic

        from zyra.api.schemas.domain_args import VisualizeHeatmapArgs

        with pytest.raises(pydantic.ValidationError, match="data_min_luma"):
            VisualizeHeatmapArgs(input="a.tif", output="o.png", data_min_luma=1)

    @pytest.mark.parametrize("value", [-1, 255])
    def test_refuses_a_band_out_of_range(self, value):
        import pydantic

        from zyra.api.schemas.domain_args import VisualizeHeatmapArgs

        with pytest.raises(
            pydantic.ValidationError, match="data_min_luma must be 0 to"
        ):
            VisualizeHeatmapArgs(
                input="a.tif",
                output="o.png",
                data_encoded=True,
                vmin=0,
                vmax=1,
                data_min_luma=value,
            )

    @pytest.mark.parametrize("value", [True, "1", 1.0])
    def test_refuses_what_the_cli_refuses(self, value):
        # The CLI's type=int refuses these; lax pydantic would coerce them.
        import pydantic

        from zyra.api.schemas.domain_args import VisualizeHeatmapArgs

        with pytest.raises(pydantic.ValidationError):
            VisualizeHeatmapArgs(
                input="a.tif",
                output="o.png",
                data_encoded=True,
                vmin=0,
                vmax=1,
                data_min_luma=value,
            )
