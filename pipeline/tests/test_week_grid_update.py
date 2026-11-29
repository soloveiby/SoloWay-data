import io
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import run  # noqa: E402


@pytest.mark.parametrize("failure", ["timeout", "invalid_pdf"])
def test_failed_fir_update_preserves_files_and_allows_other_sources(tmp_path, monkeypatch, capsys, failure):
    sources = tmp_path / "sources"
    cfg = json.loads((run.ROOT / "sources/bsu-fir.json").read_text(encoding="utf-8"))
    cfg["files"] = ["IR", "IL"]
    run.dump(sources / "bsu-fir.json", cfg)
    run.dump(sources / "bsu-rct-mag.json", {
        "id": "bsu-rct-mag",
        "adapter": "gsheet_term",
        "courses": [{"course": "1", "name": "1 курс", "sheets": [{"id": "schedule", "sheet": "1 курс расписание"}]}],
    })
    state = tmp_path / "state/bsu-fir"
    meta = {"lastOk": "2026-11-27T10:33:32.094926+00:00"}
    run.dump(state / "meta.json", meta)
    (state / "pdf").mkdir()
    (state / "pdf/IR.pdf").write_bytes(b"cached PDF")
    out = tmp_path / "feeds/bsu-fir"
    run.dump(out / "index.json", {"updatedAt": "2026-11-27T10:33:32Z", "courses": [{"id": "bsu-fir/1"}]})
    run.dump(out / "1.json", {"weeks": [{"title": "Опубликованное расписание"}]})
    old_files = {path: path.read_bytes() for directory in (state, out) for path in directory.rglob("*") if path.is_file()}
    requests = []

    def urlopen(request, *, timeout):
        requests.append((request.full_url, timeout))
        if request.full_url == cfg["page"]:
            return io.BytesIO(b'<a href="/images/timetable/magistr_test.pdf">Test</a>')
        if request.full_url.startswith(cfg["base"]):
            if failure == "timeout" and request.full_url.endswith("IL_timetable.pdf"):
                raise TimeoutError("timed out")
            return io.BytesIO(b"invalid PDF")
        return io.BytesIO((HERE / "fixtures/rct_mag.xlsx").read_bytes())

    monkeypatch.setattr(run, "ROOT", tmp_path)
    monkeypatch.setattr(run.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(run._time, "sleep", lambda _: None)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(sys, "argv", ["run.py", "--except=bseu"])

    with pytest.raises(SystemExit) as result:
        run.main()

    assert result.value.code == 0
    warning = capsys.readouterr().out
    assert "::warning::bsu-fir:" in warning
    assert "Последняя успешная загрузка: 27.11.2026 10:33 UTC" in warning
    assert {path: path.read_bytes() for directory in (state, out) for path in directory.rglob("*") if path.is_file()} == old_files
    assert json.loads((tmp_path / "feeds/bsu-rct-mag/1.json").read_text(encoding="utf-8"))["weeks"]
    assert all(timeout == 15 for url, timeout in requests if url.startswith(cfg["base"]))
    if failure == "timeout":
        assert sum(url.endswith("IL_timetable.pdf") for url, _ in requests) == 2
