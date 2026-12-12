"""Offline field export must never open the original AEDT archive."""
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from aedt_guard import field_snapshot as snapshots


@pytest.fixture
def archive(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    project = source / "test.01.aedt"
    project.write_bytes(b"synthetic project")
    results = project.with_suffix(".aedtresults")
    (results / "design" / "empty").mkdir(parents=True)
    (results / "design" / "fields.bin").write_bytes(b"data")
    (results / "info.bin").write_bytes(b"info")
    output = tmp_path / "export"
    output.mkdir()
    return project, results, output


def test_complete_independent_copy_with_json_provenance(archive):
    project, results, output = archive
    old = 1640000000000000000
    for path in (project, results / "info.bin", results / "design", results):
        os.utime(path, ns=(old, old))
    expected = hashlib.sha256(project.read_bytes()).hexdigest()
    clone, receipt = snapshots.snapshot_project(str(project), output, expected.upper())
    assert clone == output / "snapshot" / project.name
    assert clone.read_bytes() == project.read_bytes()
    assert not clone.samefile(project)
    assert receipt["is_snapshot"] is True
    assert receipt["source_project"] == str(project)
    assert receipt["snapshot_project"] == str(clone)
    assert receipt["source_project_sha256"] == receipt["snapshot_project_sha256"] == expected
    assert receipt["results_file_count"] == 2 and receipt["results_bytes"] == 8
    assert len(receipt["results_sha256"]) == 64
    copied = clone.with_suffix(".aedtresults")
    for path in (clone, copied / "info.bin", copied / "design", copied):
        assert path.stat().st_mtime_ns == old
    assert (copied / "design" / "empty").is_dir()
    assert (copied / "info.bin").read_bytes() == b"info"
    assert (copied / "design" / "fields.bin").read_bytes() == b"data"
    clone.write_bytes(b"changed by AEDT")
    (copied / "info.bin").write_bytes(b"changed too")
    assert (results / "info.bin").read_bytes() == b"info"
    snapshots.verify_snapshot_source(json.loads(json.dumps(receipt)))


def test_output_creation_requires_existing_parent_and_fresh_name(tmp_path):
    output = tmp_path / "fields"
    assert snapshots.create_output_directory(str(output)) == output
    assert output.is_dir()
    with pytest.raises(FileExistsError):
        snapshots.create_output_directory(str(output))
    with pytest.raises(FileNotFoundError):
        snapshots.create_output_directory(str(tmp_path / "missing" / "new"))
    assert not (tmp_path / "missing").exists()
    with pytest.raises(ValueError):
        snapshots.create_output_directory(str(output / ".." / "escaped"))
    assert not (tmp_path / "escaped").exists()
    other_results = tmp_path / "another.AEDTRESULTS"
    other_results.mkdir()
    with pytest.raises(ValueError):
        snapshots.create_output_directory(str(other_results / "new"))
    assert not (other_results / "new").exists()


@pytest.mark.parametrize("suffix", [".aedt", ".AEDT.LOCK", ".aedt.auto", ".aedtresults", ".aedt.bak"])
def test_output_cannot_occupy_project_or_sidecar_name(tmp_path, suffix):
    output = tmp_path / ("project" + suffix)
    with pytest.raises(ValueError):
        snapshots.create_output_directory(str(output))
    assert not output.exists()


def _lock(body):
    return f"$begin 'ConnectionParameters'\r\n{body}\r\n$end 'ConnectionParameters'\r\n".encode()


def test_unchanged_abandoned_lock_is_neither_removed_nor_cloned(archive, monkeypatch):
    project, _, output = archive
    lock = project.with_suffix(".aedt.lock")
    raw = _lock("\tDesktopProcessID=6676\n$begin 'Marshall'\nProcID=6676\n$end 'Marshall'")
    lock.write_bytes(raw)
    monkeypatch.setattr(snapshots.psutil, "pid_exists", lambda pid: pid != 6676)
    clone, receipt = snapshots.snapshot_project(str(project), output)
    assert lock.read_bytes() == raw
    assert not clone.with_suffix(".aedt.lock").exists()
    assert receipt["source_lock"]["status"] == "stale"
    assert receipt["source_lock"]["desktop_process_id"] == 6676
    assert receipt["source_lock"]["sha256"] == hashlib.sha256(raw).hexdigest()
    snapshots.verify_snapshot_source(json.loads(json.dumps(receipt)))
    lock.rename(lock.with_suffix(".old"))
    lock.write_bytes(raw)
    with pytest.raises(ValueError, match="lock changed"):
        snapshots.verify_snapshot_source(receipt)


@pytest.mark.parametrize("data", [
    b"DesktopProcessID=1234", _lock("PID=1234"), _lock("DesktopProcessID=0"),
    _lock("DesktopProcessID=12a"), _lock("DesktopProcessID=1234\nDesktopProcessID=1234"),
    _lock("DesktopProcessID=1234\nProcID=1235"),
    _lock("$begin 'Stub'\nDesktopProcessID=1234\n$end 'Stub'"),
    _lock("DesktopProcessID=1234\n$begin 'Stub'"), _lock("DesktopProcessID=1234") + b"bad",
])
def test_ambiguous_lock_never_authorizes_copy(archive, monkeypatch, data):
    project, _, output = archive
    lock = project.with_suffix(".aedt.lock")
    lock.write_bytes(data)
    monkeypatch.setattr(snapshots.psutil, "pid_exists", lambda _: False)
    with pytest.raises(ValueError, match="locked"):
        snapshots.snapshot_project(str(project), output)
    assert lock.read_bytes() == data
    assert not any(output.iterdir())


@pytest.mark.parametrize("alive", [True, None, PermissionError()])
def test_live_or_unverifiable_lock_owner_blocks_copy(archive, monkeypatch, alive):
    project, _, output = archive
    project.with_suffix(".aedt.lock").write_bytes(_lock("DesktopProcessID=1234"))

    def owner_check(pid):
        if isinstance(alive, Exception):
            raise alive
        return alive

    monkeypatch.setattr(snapshots.psutil, "pid_exists", owner_check)
    with pytest.raises(ValueError, match="locked"):
        snapshots.snapshot_project(str(project), output)
    assert not any(output.iterdir())


@pytest.mark.parametrize("invalid", [
    "relative", "traversal", "extension", "empty", "no_results", "empty_results",
    "locked", "inside_results", "occupied", "hash", "space", "hard_link",
])
def test_invalid_inputs_never_publish_a_clone(archive, monkeypatch, invalid):
    project, results, output = archive
    expected = None
    if invalid == "relative":
        project = Path(project.name)
    elif invalid == "traversal":
        project = results / ".." / project.name
    elif invalid == "extension":
        project = results / "info.bin"
    elif invalid == "empty":
        project.write_bytes(b"")
    elif invalid == "no_results":
        results.rename(results.parent / "other")
    elif invalid == "empty_results":
        (results / "info.bin").unlink()
        (results / "design" / "fields.bin").write_bytes(b"")
    elif invalid == "locked":
        project.with_suffix(".aedt.lock").touch()
    elif invalid == "inside_results":
        output = results / "design" / "empty"
    elif invalid == "occupied":
        (output / "keep").write_bytes(b"untouched")
    elif invalid == "hash":
        expected = "0" * 64
    elif invalid == "space":
        monkeypatch.setattr(snapshots.shutil, "disk_usage", lambda _: SimpleNamespace(free=2))
    elif invalid == "hard_link":
        (results / "duplicate").hardlink_to(project)
    with pytest.raises((ValueError, OSError)):
        snapshots.snapshot_project(str(project), output, expected)
    assert not (output / "snapshot").exists()
    if invalid == "occupied":
        assert (output / "keep").read_bytes() == b"untouched"


@pytest.mark.parametrize("where", ["source_parent", "nested", "output"])
def test_reject_directory_redirects(archive, where):
    project, results, output = archive
    if where == "source_parent":
        link, target = output.parent / "alias", project.parent
        project = link / project.name
    elif where == "nested":
        link, target = results / "outside", output
    else:
        link, target = output.parent / "alias", output
        output = link
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="reparse"):
        snapshots.snapshot_project(str(project), output)
    with pytest.raises(ValueError, match="reparse"):
        snapshots.create_output_directory(str(link / "new"))
    assert not (target / "new").exists()
    assert not (output / "snapshot").exists()


@pytest.mark.parametrize("what", ["project", "result", "added", "lock"])
def test_source_rechecked_after_export(archive, what):
    project, results, output = archive
    _, receipt = snapshots.snapshot_project(str(project), output)
    if what == "project":
        project.write_bytes(b"replaced")
    elif what == "result":
        (results / "info.bin").write_bytes(b"new info")
    elif what == "added":
        (results / "new.bin").touch()
    elif what == "lock":
        project.with_suffix(".aedt.lock").touch()
    with pytest.raises(ValueError, match="changed|locked"):
        snapshots.verify_snapshot_source(receipt)


@pytest.mark.parametrize("change", ["bad_copy", "source_write"])
def test_abort_partial_copy_and_leave_foreign_files_alone(archive, monkeypatch, change):
    project, results, output = archive
    original = snapshots._digest

    def interrupt(path, expected, destination=None):
        digest = original(path, expected, destination)
        if path.name == "fields.bin" and destination is not None:
            (output / "keep").write_bytes(b"another writer")
            if change == "bad_copy":
                destination.write(b"bad")
            else:
                (results / "additional").touch()
        return digest

    monkeypatch.setattr(snapshots, "_digest", interrupt)
    with pytest.raises(ValueError, match="verification failed|changed"):
        snapshots.snapshot_project(str(project), output)
    assert not (output / "snapshot").exists()
    assert (output / "keep").read_bytes() == b"another writer"
