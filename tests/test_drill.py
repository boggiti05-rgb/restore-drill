from pathlib import Path

import pytest

import drill
from drill import DrillFailed, Result, check, write_metrics


class FakeCopy:
    bin, root = Path("/bin"), Path("/tmp")

    def __init__(self, newest):
        self.newest = newest

    def query(self, sql, db):
        if isinstance(self.newest, Exception):
            raise self.newest
        return self.newest


@pytest.fixture(autouse=True)
def amcheck_passes(monkeypatch):
    monkeypatch.setattr(drill, "run", lambda *a, **k: "")


@pytest.mark.parametrize(("age", "problems"), [(299, 0), (301, 1)])
def test_age_limit(age, problems):
    assert len(list(check(FakeCopy(str(10_000 - age)), "db", Result("s"), 10_000, 300))) == problems


def test_no_age_limit_when_restoring_to_a_point_in_time():
    assert not list(check(FakeCopy("0"), "db", Result("s"), 10_000, None))


@pytest.mark.parametrize("newest", ["", DrillFailed("relation does not exist")])
def test_no_heartbeat_is_a_failure_not_a_pass(newest):
    assert list(check(FakeCopy(newest), "db", Result("s"), 10_000, 300))


def test_a_failure_keeps_the_last_success(tmp_path):
    path = tmp_path / "drill.prom"
    write_metrics(Result("main", ok=True, restore_seconds=40, replay_seconds=2, data_age_seconds=9), path)
    success = [ln for ln in path.read_text().splitlines() if "last_success" in ln]
    write_metrics(Result("main", ok=False, problems=["gone"]), path)
    after = path.read_text()
    assert success[0] in after
    assert 'restore_drill_ok{stanza="main"} 0' in after
    assert 'restore_drill_rto_seconds{stanza="main"} 42.0' in after


def test_refuses_root(monkeypatch, capsys):
    monkeypatch.setattr("os.geteuid", lambda: 0)
    monkeypatch.setattr("sys.argv", ["drill.py", "--stanza", "main"])
    with pytest.raises(SystemExit):
        drill.main()
    assert "not root" in capsys.readouterr().err
