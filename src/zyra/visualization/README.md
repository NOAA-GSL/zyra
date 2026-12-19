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
  must have a scale from 0 and an amount per volume of air; a mixing ratio
  (`ug/kg`, `ppb`) is refused, as TerraViz's publish step would refuse it.
- The box defaults to the source's extent rounded out to whole degrees; the
  dataset's bounding box must equal the layout's, so publish it from there.
- The frames directory should hold nothing else: the publisher uploads
  every frame in it, sorted by name, so names must sort into time order.
- Needs eccodes (GRIB2 decoding), scipy (regridding) and Pillow: the
  `processing` and `visualization` extras.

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
fetching about 146 MB a forecast hour. The 2D companion TerraViz shows beside
the volume comes from the existing path (`process convert-format` of
`COLMD:entire atmosphere`, `process reproject`, `heatmap --data-encoded`).
