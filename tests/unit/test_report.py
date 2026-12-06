"""Rendering tests: content is shown in full and columns fit their content."""

import re
from types import SimpleNamespace

from ckad import report


def _plain(text: str) -> str:
    return re.sub(r"\033\[[0-9;]*m", "", text)


class TestCheckResults:
    def test_prints_the_full_command(self, capsys):
        cmd = "kubectl get pods -o jsonpath='{.items[*].metadata.name}' " + "x" * 80
        result = SimpleNamespace(
            ok=False, status="fail",
            check=SimpleNamespace(cmd=cmd, assertions=["rc"]),
            reason="failed", output="",
        )
        report.check_results(False, [result])
        assert cmd in _plain(capsys.readouterr().out)


class TestSessionTable:
    def test_mode_column_fits_interactive(self, capsys):
        sessions = [{
            "id": "20250101-000000", "mode": "interactive", "domain": "all",
            "status": "completed",
            "exercises": [{"result": "passed", "elapsed": 1.0}],
        }]
        report.session_table(sessions)
        lines = _plain(capsys.readouterr().out).splitlines()
        header = next(line for line in lines if "MODE" in line)
        row = next(line for line in lines if "interactive" in line)
        assert row.index("interactive") == header.index("MODE")


class TestMockResultTable:
    def test_domain_column_fits_long_names(self, capsys):
        long_name = "Application Design and Build"
        result = SimpleNamespace(
            passed=True, score=50.0, strict_score=50.0, elapsed=0.0,
            ran_out_of_time=False, tasks=[], attempted=0,
            by_domain=lambda: {
                long_name: {"earned": 50.0, "available": 50.0, "tasks": 1},
                "Services & Networking": {"earned": 0.0, "available": 50.0, "tasks": 1},
            },
        )
        report.mock_result(result)
        lines = _plain(capsys.readouterr().out).splitlines()
        header = next(line for line in lines if "earned" in line)
        earned_end = header.index("earned") + len("earned")
        row = next(line for line in lines if long_name in line)
        assert row.index("%") + 1 == earned_end
        assert long_name in row


def test_prompt_mock_shows_task_references(capsys, make_exercise):
    from ckad.mock import Task

    doc = "https://kubernetes.io/docs/concepts/services-networking/service/"
    task = Task(make_exercise(docs=(doc,)), weight=10)
    report.mock_task(task, 1, 1, "lab", 60)
    output = capsys.readouterr().out
    assert "Quick Reference:" in output
    assert doc in output
    assert doc in report.mock_task_text(task, 1, 1, "lab")

def test_fmt_path_uses_tilde_under_home(tmp_path, monkeypatch):
    from pathlib import Path
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    assert report.fmt_path(tmp_path / ".ckad" / "work") == "~/.ckad/work"
    assert report.fmt_path(Path("/etc/hosts")) == "/etc/hosts"
