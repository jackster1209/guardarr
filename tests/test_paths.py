from dataclasses import replace
import os
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

from app.config import PathMap, Settings
from app.services.paths import PathError, inspect_sources, map_storage


@pytest.fixture
def tree(tmp_path):
    completed = tmp_path / "completed"
    job = completed / "guardarr" / "job"
    job.mkdir(parents=True)
    target = tmp_path / ".ids"
    target.mkdir()
    video = target / "media.mkv"
    video.touch()
    cfg = Settings(completed_root=completed, target_root=target, path_maps=(
        PathMap("/remote/finished", completed, "/sonarr/finished"),
        PathMap("/remote", tmp_path, "/sonarr"),
    ))
    return cfg, job, video


def link(path, target, directory=False):
    try:
        path.symlink_to(target, target_is_directory=directory)
    except OSError as error:
        pytest.skip(f"Symlink creation unavailable ({error.winerror if hasattr(error, 'winerror') else error.errno})")


def test_mapping_boundary_longest_and_traversal(tree):
    cfg, job, _ = tree
    assert map_storage("/remote/finished/guardarr/job", cfg) == (job, "/sonarr/finished/guardarr/job")
    assert map_storage("/remote/finished-again/guardarr/job", cfg)[1] == "/sonarr/finished-again/guardarr/job"
    for path in ("/remote/finished/guardarr/../tv", "relative", "/remote//finished", "//remote"):
        with pytest.raises(PathError):
            map_storage(path, cfg)
    for path in ("/remote/finished/tv/job", "/remote/finished/guardarr", "/unexpected/guardarr/job"):
        _, issue = inspect_sources(path, cfg)
        assert issue


def test_valid_broken_changed_pointer_samples_escapes_unavailable(tree, tmp_path):
    cfg, job, video = tree
    source = job / "episode.mkv"
    link(source, video)
    link(job / "broken.mkv", video.with_name("missing.mkv"))
    link(job / "escape.mkv", tmp_path / "unrelated.mkv")
    link(job / "directory", video.parent, directory=True)
    (job / "sample.mkv").touch()
    (_, reason) = inspect_sources("/remote/finished/guardarr/missing", cfg)
    assert "unavailable" in reason
    rows, issue = inspect_sources("/remote/finished/guardarr/job", cfg)
    assert not issue
    found = {row.relative: row for row in rows}
    assert found["episode.mkv"].identity
    assert found["sample.mkv"].ignored
    assert "unavailable" in found["broken.mkv"].issue
    assert "outside" in found["escape.mkv"].issue
    assert found["directory"].issue
    assert all(not name.startswith("directory/") for name in found)
    video.write_bytes(b"tiny synthetic fixture")
    revised, _ = inspect_sources("/remote/finished/guardarr/job", cfg)
    assert found["episode.mkv"].identity != next(row.identity for row in revised if row.relative == "episode.mkv")
    unavailable = replace(cfg, target_root=tmp_path / ".unmounted")
    checked, _ = inspect_sources("/remote/finished/guardarr/job", unavailable)
    assert not next(row.identity for row in checked if row.relative == "episode.mkv")


def test_job_directory_symlink_escape(tree):
    cfg, job, _ = tree
    link(job.parent / "other-job", job, directory=True)
    rows, issue = inspect_sources("/remote/finished/guardarr/other-job", cfg)
    assert not rows and "symlink" in issue


def test_pointer_validation_using_mock_link_metadata(tree, monkeypatch):
    cfg, job, video = tree
    links = {
        job / "valid.mkv": str(video),
        job / "dangling.mkv": str(video.with_name("missing.mkv")),
        job / "traversal.mkv": str(video.parent / "child" / ".." / video.name),
        job / "outside.mkv": str(job / "somewhere.mkv"),
    }
    for item in links:
        item.touch()
    original = Path.lstat

    def lstat(path):
        if path in links:
            return SimpleNamespace(st_mode=stat.S_IFLNK, st_dev=0, st_ino=1, st_size=10,
                                   st_mtime_ns=10, st_ctime_ns=10)
        return original(path)

    def reject_open(*args, **kwargs):
        raise AssertionError("Pointer validation opened a file")

    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(Path, "open", reject_open)
    monkeypatch.setattr(os, "readlink", lambda path: links[path])
    rows, issue = inspect_sources("/remote/finished/guardarr/job", cfg)
    assert not issue
    found = {row.relative: row for row in rows}
    assert found["valid.mkv"].identity
    assert "unavailable" in found["dangling.mkv"].issue
    assert "traversal" in found["traversal.mkv"].issue
    assert "outside" in found["outside.mkv"].issue
