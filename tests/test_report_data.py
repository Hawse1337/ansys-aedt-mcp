"""Use the installed PyAEDT CSV writer with an offline solution-data fixture."""
import csv
import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest

from aedt_guard.report_data import export_report_data, validate_report_request


SOLUTION = "Setup1 : Sweep"


class ReportSetup:
    name = "Gain / Elevation"
    payload = b'"Freq [GHz]","dB(S(1,1)) []"\r\n5,-14\r\n7,-16\r\n'

    def GetModule(self, module):
        assert module == "ReportSetup"
        return self

    def GetAllReportNames(self):
        return [self.name]

    def ExportToFile(self, name, path, number_format):
        assert name == self.name and not number_format
        assert Path(path).name == "report.csv"
        if self.payload is not None:
            Path(path).write_bytes(self.payload)


class NativeSolution:
    """Data normally provided by GetSolutionDataPerVariation."""
    def GetDesignVariableNames(self):
        return []

    def GetDataExpressions(self):
        return ["S(1,1)", "dB(S(1,1))"]

    def GetSweepNames(self):
        return ["Freq"]

    def GetSweepValues(self, name, convert):
        return [5, 6]

    def GetSweepUnits(self, name):
        return "GHz"

    def GetDataUnits(self, name):
        return "" if name == "S(1,1)" else "dB"

    def GetRealDataValues(self, name, convert):
        return [0.1, 0.3] if name == "S(1,1)" else [-13, -12]

    def IsDataComplex(self, name):
        return name == "S(1,1)"

    def GetImagDataValues(self, name, convert):
        return [-0.2, 0.4]


def test_real_pyaedt_writer_preserves_imaginary_parts_and_headers(tmp_path):
    from ansys.aedt.core.visualization.post.post_common_3d import PostProcessor3D
    from ansys.aedt.core.visualization.post.solution_data import SolutionData

    data = SolutionData([NativeSolution()])

    def query(**kwargs):
        inspect.signature(PostProcessor3D.get_solution_data).bind(object(), **kwargs)
        assert kwargs["setup_sweep_name"] == SOLUTION
        kwargs["variations"]["Phase"] = "All"
        return data

    variations = {"Freq": ["All"]}
    app = SimpleNamespace(existing_analysis_sweeps=[SOLUTION], post=SimpleNamespace(get_solution_data=query))
    result = export_report_data(app, output_dir=tmp_path, solution=SOLUTION, variations=variations,
                                expressions=data.expressions, primary_sweep_variable="Freq")
    assert variations == result["variations"] == {"Freq": ["All"]}
    assert result["rows"] == 2 and result["new_solve"] is False
    assert "is_real_only" not in vars(data)
    with Path(result["files"][0]).open(encoding="utf-8", newline="") as stream:
        header, first, second = csv.reader(stream)
    assert header == ["Freq [GHz]", "S(1,1) (Real)", "S(1,1) (Imag)",
                      "dB(S(1,1)) (Real) [dB]", "dB(S(1,1)) (Imag) [dB]"]
    assert list(map(float, first)) == [5, 0.1, -0.2, -13, 0]
    assert list(map(float, second)) == [6, 0.3, 0.4, -12, 0]


def test_farfield_multi_axis_table(tmp_path):
    class FarField:
        primary_sweep = "Theta"
        expressions = ["GainTotal"]

        def export_data_to_csv(self, path, delimiter):
            assert delimiter == ";"
            Path(path).write_text(
                "Freq [GHz];Phi [deg];Theta [deg];GainTotal (Real);GainTotal (Imag)\n"
                "14;0;0;3;0\n14;0;90;4;0\n16;0;0;5;0\n16;0;90;6;0\n", encoding="ascii",
            )
            return True

    def query(**kwargs):
        assert kwargs["report_category"] == "Far Fields" and kwargs["context"] == "Sphere"
        return FarField()

    app = SimpleNamespace(existing_analysis_sweeps=[SOLUTION], post=SimpleNamespace(get_solution_data=query))
    result = export_report_data(
        app, output_dir=tmp_path, solution=SOLUTION, expressions=["GainTotal"],
        report_category="Far Fields", context="Sphere", primary_sweep_variable="Theta",
        variations={"Freq": ["14GHz", "16GHz"], "Phi": ["0deg"], "Theta": ["All"]},
    )
    assert result["rows"] == 4 and result["files"] == [str(tmp_path / "solution.csv")]


def test_saved_report_exact_match_and_no_overwrite(tmp_path):
    report = ReportSetup()
    app = SimpleNamespace(odesign=report)
    with pytest.raises(ValueError, match="No saved report"):
        export_report_data(app, output_dir=tmp_path, report_name=report.name.lower())
    result = export_report_data(app, output_dir=tmp_path, report_name=report.name)
    assert result["rows"] == 2
    assert result["files"] == [str(tmp_path / "report.csv")]
    with pytest.raises(FileExistsError):
        export_report_data(app, output_dir=tmp_path, report_name=report.name)
    assert (tmp_path / "report.csv").read_bytes() == report.payload


def test_native_bom_and_single_report_name(tmp_path):
    report = ReportSetup()
    report.payload = b"\xef\xbb\xbf" + report.payload
    report.GetAllReportNames = lambda: report.name
    app = SimpleNamespace(odesign=report)
    with pytest.raises(ValueError, match="No saved report"):
        export_report_data(app, output_dir=tmp_path, report_name="Gain")
    assert export_report_data(app, output_dir=tmp_path, report_name=report.name)["rows"] == 2
    assert (tmp_path / "report.csv").read_bytes() == report.payload


@pytest.mark.parametrize("payload", [None, b"", b"X,Y\n", b"X,Y\n1\n", b"X,Y\n1,\n"])
def test_missing_or_malformed_native_output(tmp_path, payload):
    report = ReportSetup()
    report.payload = payload
    with pytest.raises(ValueError):
        export_report_data(SimpleNamespace(odesign=report), output_dir=tmp_path, report_name=report.name)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("extra", [
    {"report_name": "A", "expressions": ["B"]}, {"report_name": ""}, {"report_name": "A", "solution": "B"},
    {"report_name": None}, {"expressions": [""]}, {"expressions": ["A", "A"]}, {"expressions": []},
    {"domain": "Other"}, {"context": {"override": True}}, {"variations": {"Freq": "All"}},
    {"variations": {"Freq": []}}, {"primary_sweep_variable": "Freq\n"}, {"solution": None},
])
def test_bad_request(extra):
    with pytest.raises(ValueError):
        validate_report_request(**({"solution": SOLUTION, "expressions": ["A"]} | extra
                                   if "report_name" not in extra else extra))


@pytest.mark.parametrize("fault", ["wrong_solution", "no_data", "missing_trace", "wrong_sweep",
                                   "export_failed", "no_imag", "nan"])
def test_unavailable_solution_never_publishes(tmp_path, fault):
    def write(path, delimiter):
        if fault == "export_failed":
            return False
        text = "Freq;X (Real)\n1;0\n" if fault == "no_imag" else "Freq;X (Real);X (Imag)\n1;0;nan\n"
        Path(path).write_text(text, encoding="ascii")
        return True

    def query(**kwargs):
        if fault == "no_data":
            return False
        return SimpleNamespace(expressions=["Y" if fault == "missing_trace" else "X"],
                               primary_sweep="Theta" if fault == "wrong_sweep" else "Freq",
                               export_data_to_csv=write)

    app = SimpleNamespace(existing_analysis_sweeps=[] if fault == "wrong_solution" else [SOLUTION],
                          post=SimpleNamespace(get_solution_data=query))
    with pytest.raises(ValueError):
        export_report_data(app, output_dir=tmp_path, solution=SOLUTION,
                           expressions=["X"], primary_sweep_variable="Freq")
    assert not list(tmp_path.iterdir())
