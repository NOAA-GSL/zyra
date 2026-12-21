# Visualization

Commands
- `heatmap` — Render a 2D heatmap from NetCDF or NumPy arrays.
- `contour` — Render contour or filled-contour plots.
- `timeseries` — Plot time series.
- `vector` — Render vector/wind plots from U/V components.
- `animate` — Render animations from frames or datasets.
- `compose-video` — Compose image sequences into a video.
- `interactive` — Generate interactive maps.
- `volume-atlas` — Pack a model's 3D field into TerraViz volume atlas frames plus their layout sidecar.

Common options (subset)
- `--input` / `--inputs` — single or batch inputs
- `--output` / `--output-dir` — output path or directory for batches
- Dimensions & style: `--width`, `--height`, `--dpi`, `--cmap`, `--colorbar`
- Map features: `--basemap`, `--extent`, `--features coastline,borders,gridlines`
- CRS & reprojection: `--crs`, `--reproject`
- Tiles: `--map-type tile`, `--tile-source`, `--tile-zoom`

Examples
- Heatmap: `zyra visualize heatmap --input data.nc --var T --extent -180 180 -90 90 --output heatmap.png`
- Vector: `zyra visualize vector --input data.nc --u U --v V --output wind.png`
- Animation: `zyra visualize animate --inputs frames/*.png --fps 24 --output anim.mp4`
- Compose video: `zyra visualize compose-video --frames ./frames -o out.mp4`
- Science On a Sphere video: `zyra visualize compose-video --frames ./frames --preset sos -o dataset.mp4`

Presets (`compose-video`)
- `--preset sos` pins the NOAA Science On a Sphere spec: 4096x2048
  equirectangular (frames are scaled preserving aspect ratio and padded),
  30 fps, H.264 `yuv420p`, and `+faststart` for streaming playback.
- A preset supplies defaults, not a cage: explicit flags such as `--fps`
  or `--size WIDTHxHEIGHT` override individual preset values.

Data-encoded heatmap (`heatmap --data-encoded`)
- Writes the value instead of a picture: an 8-bit grayscale PNG per input at
  the source grid, its luma the value normalised against the fixed
  `--vmin`/`--vmax`, and with `--color-scale-file` the palette + scale sidecar
  a TerraViz node colours it with (`--cmap-file` for the palette).
- Missing data (NaN, a masked cell, a GeoTIFF's nodata value) is written as
  code 0. With no band that is also `--vmin`, so a reader cannot tell "no
  data here" from "the bottom of the scale" and says both. `--data-min-luma 1`
  keeps code 0 for missing data alone: `--vmin` is code 1, `--vmax` 255, and
  the sidecar declares `dataMinLuma: 1`, at the cost of one code of
  resolution. A palette's `transparent_range` is then left out of the
  sidecar unless it ends exactly at the band (a reader requires the two to
  agree); its transparent low end is still in the stops' alpha, so faint
  values still draw as nothing. A reader then reports those faint values as
  numbers over a cell it draws as empty, where without the band it said
  "less than" the first value drawn. This is the rule `volume-atlas`
  follows. A cell a GeoTIFF's GDAL mask marks invalid counts as missing
  too when a band is kept.
- The band is exact in the PNGs. A lossy video encode can move code 0 up a
  code or two along the edge of a missing area (and a code 1 down to 0), so
  check the band in the decoded video before relying on it there.
- A band needs missing data to reach the heatmap as missing. `process
  reproject` fills cells outside the source with the source's own nodata
  value, or with 0 when it has none; a cell filled with 0 arrives as a
  measured 0. Pass `--dst-nodata nan` (float sources) or any tagged value
  the data never takes (`--dst-nodata -9999`): the heatmap reads a
  GeoTIFF's tagged nodata as missing.

Volume atlas (`volume-atlas`)
- Writes what a TerraViz 3D volume needs: one or more grayscale atlas frames
  per timestep (every level of the field as a tile, plus a static
  surface-elevation tile), the layout sidecar that says where each tile sits
  and how high it is, and the same palette + scale sidecar
  `heatmap --data-encoded` writes. The wire shapes are TerraViz's
  `docs/protocol/VOLUME.md`.
- Inputs are GRIB2, one per timestep in time order. Records are found by
  their `.idx` labels (`MASSDEN:12 hybrid level`), so a URL is fetched by
  byte range (only the field, its geopotential height on every level, and
  the surface height cross the network) and a local file needs its `.idx`
  beside it.
- Each level gets a geometric height above ground from the model's own
  geopotential height; columns are regridded nearest-neighbour onto the
  volume's box and interpolated linearly onto `--heights` (never above the
  model top, which is left transparent).
- `--vmin`/`--vmax` are required and fixed, as for data-encoded frames. A
  volume whose opacity follows its value (`--extinction value`, the default)
  must have a scale from 0 and `--units` naming an amount per volume of air;
  a mixing ratio (`ug/kg`, `ppb`) is refused, as TerraViz's publish step
  would refuse it. `--extinction palette` (a field that is not an amount,
  such as temperature) needs neither; its opacity is the palette's alpha, so
  without `--cmap-file` the plain ramp fades in from transparent at `--vmin`
  to opaque at `--vmax` rather than drawing the box as a solid block. A
  palette you give keeps its own alpha.
- Values above `--vmax` clip to the top of the palette, which then stands
  for a range rather than a value. The run reports the share of in-domain
  texels above `--vmax`, per level and overall, and warns when it passes 1%.
  Choose `--vmax` from more than one event: 335 ug m-3 in the example is the
  99.9th percentile of one smoke event (7 June 2023), not an operational
  ceiling.
- Code 0 means no data: a texel outside the model's domain, a height above
  the model's top, or a column with no usable level there (an isobaric level
  under a mountain). Data starts at code 1, which is `--vmin`, and runs to
  255 at `--vmax`; the colour scale says so with `dataMinLuma: 1`, so a
  reader can say "no data" where it would otherwise say "no smoke". That
  costs one code: 254 steps between `--vmin` and `--vmax`. A palette's
  `transparent_range` is left out of the volume's colour scale (a reader
  requires it to agree with `dataMinLuma`); its transparent low end is still
  in the stops' alpha, so faint smoke still draws as nothing. A level with
  no value in more than half its columns is refused, so a target height
  above the model's top is an error, not an empty tile; so is a run in which
  no texel of any level codes above `--vmin` (usually `--scale-factor` or
  `--units` against the field's real units).
- The column is sampled at `--heights` only. A layer thinner than the gap
  between two target heights (a few hundred metres near the ground, 2 km
  above 6 km with the defaults) can fall between them and come back fainter
  or not at all, since the reader interpolates between tiles, not between
  the model's levels.
- Regridding is nearest-neighbour, not an average: a texel coarser than the
  model's grid shows one source column, not the mean of those it covers.
  The run reports the texel's size (`texel_km`) and how deep the lowest model
  level sits (`lowest_level_m`, median and 99th percentile); below that
  level the column holds its value, or takes `--near-surface` where that
  record differs. The near-surface record is used only in the columns whose
  lowest usable level is above it (elsewhere the level is held down), and a
  run in which it is above that level in every column is refused.
- Each input's records, the surface height's included, must share one valid
  time, and the inputs' valid times must rise evenly in input order (a
  volume plays at one rate). The run's summary lists them as `valid_times`.
- The surface tile is the model's ground height; outside the model's domain
  it takes the nearest in-domain height, so the domain's edge has no cliff.
- The box defaults to the source's extent rounded out to whole degrees; the
  dataset's bounding box must equal the layout's, so publish it from there.
- The frames directory should hold nothing else: the publisher uploads
  every frame in it, sorted by name, so names must sort into time order. A
  sidecar path that is also a frame's is refused (the sidecars are written
  last and would replace that frame).
- `--frame 8192x4096` is written for producers that need it, but a TerraViz
  node's transcode encodes only 4096x2048 today; use the default to publish.
- Needs eccodes (GRIB2 decoding), scipy (regridding) and Pillow: the
  `processing` and `visualization` extras. The eccodes Python bindings come
  with `cfgrib`; they also need the ecCodes C library, from the system
  (`libeccodes`) or from `pip install eccodeslib`. Each is checked before
  anything is fetched.
- Through the API (`POST /visualize`, tool `volume-atlas`) the request is
  checked by the same rules as the CLI. A run takes up to half a minute a
  forecast hour, so send `options: {"mode": "async"}` for more than a few
  hours and follow the job. A successful job's results hold the frames'
  zip and both sidecars. Relative paths are taken from the API's work
  directory (`ZYRA_DATA_DIR`), and a sidecar named `manifest.json` is kept
  under a prefixed name, since the job's own manifest takes that name.

Example (HRRR smoke, two forecast hours):

```
zyra visualize volume-atlas \
  --inputs https://noaa-hrrr-bdp-pds.s3.amazonaws.com/hrrr.20230607/conus/hrrr.t15z.wrfnatf01.grib2 \
           https://noaa-hrrr-bdp-pds.s3.amazonaws.com/hrrr.20230607/conus/hrrr.t15z.wrfnatf02.grib2 \
  --var MASSDEN --near-surface "MASSDEN:8 m above ground" \
  --scale-factor 1e9 --units "ug m-3" --vmin 0 --vmax 335 \
  --extent -134 -60 21 53 \
  --output-dir atlas --layout-file volume-layout.json --color-scale-file volume-scale.json
```

That run writes two 4096x2048 frames of a 4x4 grid (15 levels from the ground
to 12 km plus the surface tile, each 1008x496 inside an 8 px gutter), after
fetching about 146 MB a forecast hour in 15 to 30 s (most of it the fetch).
Each texel is about 6.5 km east-west by 7.2 km north-south, a little over
twice HRRR's 3 km. The 2D companion TerraViz shows beside the volume comes
from the existing path (`process convert-format` of `COLMD:entire atmosphere`,
`process reproject --dst-nodata nan`, `heatmap --data-encoded
--data-min-luma 1 --color-scale-file <sidecar>`, publishing the sidecar
with the frames), so outside HRRR's domain reads as no data in both.
