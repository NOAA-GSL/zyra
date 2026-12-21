# SPDX-License-Identifier: Apache-2.0
"""A job's sidecar files (a volume atlas's layout and colour scale) land in
its results beside the frames, on every job path, so an async run is as
usable as a CLI one."""

from __future__ import annotations

import json
import os
import time
import zipfile
from pathlib import Path

import pytest

import zyra.cli
from zyra.api.workers import executor as ex
from zyra.api.workers import jobs as jb


@pytest.fixture()
def results(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "results"
    monkeypatch.setenv("ZYRA_RESULTS_DIR", str(root))
    monkeypatch.setenv("ZYRA_DATA_DIR", str(tmp_path / "work"))
    return root


def _atlas_args(tmp_path: Path) -> dict[str, str]:
    return {
        "output_dir": str(tmp_path / "frames"),
        "layout_file": str(tmp_path / "layout.json"),
        "color_scale_file": str(tmp_path / "scale.json"),
    }


def _write_atlas(args: dict[str, str]) -> None:
    frames = Path(args["output_dir"])
    frames.mkdir(parents=True, exist_ok=True)
    (frames / "m.f01.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    for key, text in (
        ("layout_file", '{"version": 1}'),
        ("color_scale_file", '{"vmin": 0}'),
    ):
        Path(args[key]).parent.mkdir(parents=True, exist_ok=True)
        Path(args[key]).write_text(text)


def _manifest(job_dir: Path) -> str:
    return json.dumps(json.loads((job_dir / "manifest.json").read_text()))


def _fake_main(args: dict[str, str], code: int = 0):
    def main(argv):
        _write_atlas(args)
        return code

    return main


def test_copy_sidecars_copies_files_written_during_the_job(tmp_path, results):
    args = _atlas_args(tmp_path)
    started = time.time()
    _write_atlas(args)
    jid = jb.submit_job("visualize", "volume-atlas", {})
    copied = ex.copy_sidecars(jid, args, since=started)
    job_dir = results / jid
    assert sorted(Path(p).name for p in copied) == ["layout.json", "scale.json"]
    assert (job_dir / "layout.json").read_text() == '{"version": 1}'
    assert (job_dir / "scale.json").read_text() == '{"vmin": 0}'


def test_copy_sidecars_skips_old_missing_and_in_dir_files(tmp_path, results):
    args = _atlas_args(tmp_path)
    _write_atlas(args)
    # Written well before the job: a path argument naming an existing
    # file does not pull it into the downloadable results.
    old = time.time() - 3600
    os.utime(args["layout_file"], (old, old))
    # Inside output_dir: already in the frames' zip.
    inside = Path(args["output_dir"]) / "scale.json"
    inside.write_text("{}")
    jid = jb.submit_job("visualize", "volume-atlas", {})
    copied = ex.copy_sidecars(
        jid,
        {**args, "color_scale_file": str(inside)},
        since=time.time() - 60,
    )
    assert copied == []
    assert (
        ex.copy_sidecars(jid, {"layout_file": str(tmp_path / "nope.json")}, since=0.0)
        == []
    )


def test_copy_sidecars_keeps_both_files_of_one_name(tmp_path, results):
    a, b = tmp_path / "a" / "x.json", tmp_path / "b" / "x.json"
    for path, text in ((a, "layout"), (b, "scale")):
        path.parent.mkdir()
        path.write_text(text)
    jid = jb.submit_job("visualize", "volume-atlas", {})
    ex.copy_sidecars(
        jid, {"layout_file": str(a), "color_scale_file": str(b)}, since=0.0
    )
    job_dir = results / jid
    assert (job_dir / "x.json").read_text() == "layout"
    assert (job_dir / "color_scale_file-x.json").read_text() == "scale"


def test_copy_sidecars_never_takes_the_manifest_name(tmp_path, results):
    # write_manifest() writes manifest.json in the results dir right
    # after, which would replace a sidecar of that name and leave it out
    # of the artifact list.
    side = tmp_path / "side" / "manifest.json"
    side.parent.mkdir()
    side.write_text("layout")
    jid = jb.submit_job("visualize", "volume-atlas", {})
    copied = ex.copy_sidecars(jid, {"layout_file": str(side)}, since=0.0)
    job_dir = results / jid
    assert [Path(p).name for p in copied] == ["layout_file-manifest.json"]
    ex.write_manifest(jid)
    assert (job_dir / "layout_file-manifest.json").read_text() == "layout"
    assert "layout_file-manifest.json" in _manifest(job_dir)


def test_copy_sidecars_never_overwrites_a_prefixed_name(tmp_path, results):
    # The layout already holds the name the reserved manifest.json would
    # fall back to; the scale takes the next unused one.
    a = tmp_path / "a" / "color_scale_file-manifest.json"
    b = tmp_path / "b" / "manifest.json"
    for path, text in ((a, "layout"), (b, "scale")):
        path.parent.mkdir()
        path.write_text(text)
    jid = jb.submit_job("visualize", "volume-atlas", {})
    copied = ex.copy_sidecars(
        jid, {"layout_file": str(a), "color_scale_file": str(b)}, since=0.0
    )
    job_dir = results / jid
    assert [Path(p).name for p in copied] == [
        "color_scale_file-manifest.json",
        "color_scale_file-2-manifest.json",
    ]
    assert (job_dir / "color_scale_file-manifest.json").read_text() == "layout"
    assert (job_dir / "color_scale_file-2-manifest.json").read_text() == "scale"


def _zipped(job_dir: Path, jid: str) -> list[str]:
    with zipfile.ZipFile(job_dir / f"{jid}.zip") as zf:
        return sorted(zf.namelist())


def _relative_atlas_args() -> dict[str, str]:
    return {
        "output_dir": "frames",
        "layout_file": "layout.json",
        "color_scale_file": "out/scale.json",
    }


def test_copy_sidecars_reads_relative_paths_from_the_run_dir(tmp_path, results):
    args = _relative_atlas_args()
    run_dir = tmp_path / "run"
    _write_atlas({k: str(run_dir / v) for k, v in args.items()})
    jid = jb.submit_job("visualize", "volume-atlas", {})
    # The caller's own directory holds none of them.
    assert ex.copy_sidecars(jid, args, since=0.0) == []
    copied = ex.copy_sidecars(jid, args, since=0.0, cwd=run_dir)
    assert sorted(Path(p).name for p in copied) == ["layout.json", "scale.json"]
    # A relative sidecar inside a relative output_dir is in the zip.
    inside = {**args, "layout_file": "frames/m.f01.png"}
    fresh = jb.submit_job("visualize", "volume-atlas", {})
    assert [
        Path(p).name for p in ex.copy_sidecars(fresh, inside, since=0.0, cwd=run_dir)
    ] == ["scale.json"]


def _relative_fake_main(args: dict[str, str]):
    def main(argv):
        _write_atlas(args)  # relative: lands in the job's work dir
        return 0

    return main


def test_in_memory_job_keeps_relative_sidecars(tmp_path, results, monkeypatch):
    args = _relative_atlas_args()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(zyra.cli, "main", _relative_fake_main(args))
    jid = jb.submit_job("visualize", "volume-atlas", {})
    jb.start_job(jid, "visualize", "volume-atlas", args)
    assert (tmp_path / "work" / "layout.json").exists()
    assert not (tmp_path / "frames").exists()  # the caller's dir holds none
    job_dir = results / jid
    assert _zipped(job_dir, jid) == ["m.f01.png"]
    assert (job_dir / "layout.json").exists() and (job_dir / "scale.json").exists()
    assert "layout.json" in _manifest(job_dir)


def test_executor_job_keeps_relative_sidecars(tmp_path, results, monkeypatch):
    args = _relative_atlas_args()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ex, "cli_main", _relative_fake_main(args))
    jid = ex.submit_job("visualize", "volume-atlas", args)
    ex.start_job(jid, "visualize", "volume-atlas", args)
    assert (tmp_path / "work" / "layout.json").exists()
    assert not (tmp_path / "frames").exists()  # the caller's dir holds none
    job_dir = results / jid
    assert _zipped(job_dir, jid) == ["m.f01.png"]
    assert ex.get_job(jid)["output_file"] == str(job_dir / f"{jid}.zip")
    assert (job_dir / "layout.json").exists() and (job_dir / "scale.json").exists()
    assert "layout.json" in _manifest(job_dir)


def _write_relative_output(argv):
    Path("heat.png").write_bytes(b"\x89PNG\r\n\x1a\n")  # in the job's work dir
    return 0


def test_in_memory_job_keeps_a_relative_output_file(tmp_path, results, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(zyra.cli, "main", _write_relative_output)
    jid = jb.submit_job("visualize", "heatmap", {})
    jb.start_job(jid, "visualize", "heatmap", {"output": "heat.png"})
    assert jb.get_job(jid)["output_file"] == str(results / jid / "heat.png")
    assert (results / jid / "heat.png").exists()


def test_executor_job_keeps_a_relative_output_file(tmp_path, results, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ex, "cli_main", _write_relative_output)
    args = {"output": "heat.png"}
    jid = ex.submit_job("visualize", "heatmap", args)
    ex.start_job(jid, "visualize", "heatmap", args)
    assert ex.get_job(jid)["output_file"] == str(results / jid / "heat.png")
    assert (results / jid / "heat.png").exists()


def test_in_memory_job_keeps_its_sidecars(tmp_path, results, monkeypatch):
    args = _atlas_args(tmp_path)
    monkeypatch.setattr(zyra.cli, "main", _fake_main(args))
    jid = jb.submit_job("visualize", "volume-atlas", {})
    jb.start_job(jid, "visualize", "volume-atlas", args)
    job_dir = results / jid
    assert (job_dir / "layout.json").exists() and (job_dir / "scale.json").exists()
    manifest = _manifest(job_dir)
    assert "layout.json" in manifest and "scale.json" in manifest


def test_worker_job_keeps_its_sidecars(tmp_path, results, monkeypatch):
    args = _atlas_args(tmp_path)
    monkeypatch.setattr(zyra.cli, "main", _fake_main(args))
    jid = jb.submit_job("visualize", "volume-atlas", {})
    out = jb.run_cli_job("visualize", "volume-atlas", args, job_id=jid)
    assert out["exit_code"] == 0
    job_dir = results / jid
    assert (job_dir / "layout.json").exists() and (job_dir / "scale.json").exists()
    assert "layout.json" in _manifest(job_dir)


def test_executor_job_keeps_its_sidecars(tmp_path, results, monkeypatch):
    args = _atlas_args(tmp_path)

    def run_cli(stage, command, a):
        _write_atlas(a)
        return ex.RunResult(stdout="", stderr="", exit_code=0)

    monkeypatch.setattr(ex, "run_cli", run_cli)
    jid = ex.submit_job("visualize", "volume-atlas", args)
    ex.start_job(jid, "visualize", "volume-atlas", args)
    job_dir = results / jid
    assert (job_dir / "layout.json").exists() and (job_dir / "scale.json").exists()
    assert "layout.json" in _manifest(job_dir)


def test_a_failed_job_keeps_no_sidecars(tmp_path, results, monkeypatch):
    args = _atlas_args(tmp_path)
    monkeypatch.setattr(zyra.cli, "main", _fake_main(args, code=2))
    jid = jb.submit_job("visualize", "volume-atlas", {})
    jb.start_job(jid, "visualize", "volume-atlas", args)
    job_dir = results / jid
    assert not (job_dir / "layout.json").exists()
    assert not (job_dir / "scale.json").exists()
