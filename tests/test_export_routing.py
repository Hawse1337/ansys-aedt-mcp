"""Export suggestions are hints to call typed tools, never authorization of Python."""
import os
from pathlib import Path
from textwrap import dedent

import pytest

from aedt_guard.export_routing import suggest_export_tool


def _suggest(root, source):
    candidate = root / "arbitrary_name.py"
    candidate.write_text(dedent(source), encoding="utf-8-sig")
    return suggest_export_tool(str(candidate))


@pytest.mark.parametrize("call,kind", [
    ("app.export_touchstone(setup='S1', sweep='Sweep')", "touchstone"),
    ("app.export_profile('S1')", "profile"),
    ("app.export_mesh_stats('S1')", "mesh"),
    ("app.export_convergence('S1')", "convergence"),
    ("app.export_parametric_results('Sweep', path)", "parametric"),
    ("app.export_variables_to_csv(path)", "variables"),
    ("app.export_design_preview_to_jpg(path)", "preview"),
    ("app.export_3d_model('name', directory, '.SAT')", "sat"),
    ("app.export_3d_model(file_format='.stp')", "step"),
    ("app.configurations.export_config(path)", "config"),
    ("app.post.export_model_picture(full_name=path)", "model_image"),
    ("app.post.export_field_plot('Mag_E')", "field_plot"),
    ("app.post.export_field_jpg(path, 'Mag_E')", "field_image"),
    ("app.post.export_report_to_csv(folder, 'S11')", "report_data"),
    ("app.post.export_report_to_file(folder, 'S11', '.csv')", "report_data"),
    ("app.post.get_solution_data(expressions=['S(1,1)']).export_data_to_csv(path)", "solution_data"),
    ("app.export_farfield_report(cuts=['sphere_grid'])", "farfield"),
])
def test_typed_export_suggestion(tmp_path, call, kind):
    result = _suggest(tmp_path, f"def run(app): return {call}")
    assert result["next_tool"] == "export_saved_results" and result["kind"] == kind
    assert set(result) == {"next_tool", "kind", "guidance"}


def test_report_image_route(tmp_path):
    result = _suggest(tmp_path, "def run(app): return app.post.export_report_to_jpg(folder, name)")
    assert result["next_tool"] == "export_report_image" and result["kind"] is None


def test_read_only_batch_includes_each_kind(tmp_path):
    result = _suggest(tmp_path, """
        def run(app):
            app.export_touchstone()
            app.post.export_model_picture(full_name=path)
            app.post.export_field_file('E')
    """)
    assert result["next_tool"] == "export_saved_results" and result["kind"] is None
    assert all(key in result["guidance"] for key in ("touchstone", "model_image", "export_saved_fields"))


def test_field_sampling_with_snapshot_and_helper_calls(tmp_path):
    # Both looped calculator operations and direct calls can sample saved fields.
    result = _suggest(tmp_path, """
        import hashlib
        import json
        import shutil
        from pathlib import Path

        def extract(reporter, path, pts, solution, variation, opts):
            reporter.CalcStack("clear")
            for method, argument in ((reporter.EnterQty, "E"), (reporter.CalcOp, "Real")):
                method(argument)
            reporter.CalcOp("ScalarZ")
            reporter.ExportToFile(path, pts, solution, variation, opts)
            return dict(new_solve=False)

        def run(project, outdir, port):
            from ansys.aedt.core import Hfss
            out = Path(outdir).resolve(strict=True)
            snapshot = out / "snapshot"
            snapshot.mkdir()
            clone = snapshot / project.name
            shutil.copy2(project, clone)
            app = Hfss(project=str(clone), port=port, new_desktop=False, close_on_exit=False)
            report = app.odesign.GetModule("FieldsReporter")
            data = extract(report, path, pts, solution, variation, opts)
            data.update(npoints=3)
            with (out / "field-export.json").open("x", encoding="utf-8") as file:
                json.dump(data, file)
    """)
    assert result["next_tool"] == "export_saved_fields" and result["kind"] is None
    assert not (tmp_path / "snapshot").exists()


@pytest.mark.parametrize("operation", [
    "app.analyze()",
    "app.odesign.Analyze('Main')",
    "app.save_project()",
    "app.modeler.create_box(a, b)",
    "app.create_setup('new')",
    "app.setups[0].add_sweep()",
    "app.setups[0].props['Freq'] = '12GHz'",
    "app['x'] = '10mm'",
    "app.design_name = 'other'",
    "app.export_touchstone_on_completion(True)",
    "app.post.create_report(expressions='S(1,1)')",
    "app.arbitrary_custom_operation()",
    "app.update()",
    "getattr(app, method)()",
    "app.__dict__['x'] = 1",
    "exec(user_source)",
    "import subprocess",
    "path.unlink()",
    "path.write_text('overwrite')",
    "path.open('w')",
    "shutil.copy2(source, project)",
    "shutil.rmtree(folder)",
    "app.post.export_field_file('unsupported_quantity')",
])
def test_mixed_or_unknown_operations_keep_normal_review(tmp_path, operation):
    assert _suggest(tmp_path, f"""
        def run(app):
            {operation}
            return app.export_touchstone()
    """) is None


@pytest.mark.parametrize("source", [
    'def run(): return "app.export_touchstone()"',
    "def run(app): pass  # export_field_file()",
    "def run(app): app.export_3d_model(file_format='.unsupported')",
    "def run(app): app.export_3d_model(file_format=variable)",
    "def run(app): app.ExportToFile(path)",
    "def run(app): app.export_unrecognized()",
    "def helper(app): app.export_touchstone()\ndef run(app): pass",
    "def helper(app): app.save_project()\ndef run(app): helper(app); app.export_touchstone()",
    "def run(app): app.export_touchstone()\nraise SystemExit()",
    "def run(",
    "@unexpected\ndef run(app): app.export_touchstone()",
])
def test_no_guessing_from_names_or_unreachable_helpers(tmp_path, source):
    assert _suggest(tmp_path, source) is None


def test_source_is_never_executed(tmp_path):
    marker = tmp_path / "unexpected.txt"
    source = f"from pathlib import Path\nPath({str(marker)!r}).touch()\ndef run(app): app.export_touchstone()"
    assert _suggest(tmp_path, source) is None
    assert not marker.exists()


def test_nonlocal_and_special_paths_rejected_before_open(tmp_path, monkeypatch):
    candidate = tmp_path / "large.py"
    candidate.write_bytes(b" " * (256 * 1024 + 1))
    monkeypatch.setattr(Path, "open", lambda *a, **k: pytest.fail("unexpected file read"))
    for path in (candidate, tmp_path / "missing.py", tmp_path / "other.txt",
                 "relative.py", r"\\server\share\input.py", tmp_path / ".." / candidate.name):
        assert suggest_export_tool(str(path)) is None


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_source_links_are_not_candidates(tmp_path, link):
    original = tmp_path / "original.py"
    original.write_text("def run(app): app.export_touchstone()", encoding="utf-8")
    alias = tmp_path / "alias.py"
    try:
        if link == "symlink":
            alias.symlink_to(original)
        else:
            os.link(original, alias)
    except OSError as exc:
        pytest.skip(str(exc))
    assert suggest_export_tool(str(alias)) is None
