# SPDX-License-Identifier: Apache-2.0
"""A job's sidecar files (a volume atlas's layout and colour scale) land in
its results beside the frames, on every job path, so an async run is as
usable as a CLI one."""

from __future__ import annotations

import json
import os
import time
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
    Path(args["layout_file"]).write_text('{"version": 1}')
    Path(args["color_scale_file"]).write_text('{"vmin": 0}')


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
