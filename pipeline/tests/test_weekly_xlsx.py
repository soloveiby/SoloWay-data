import io
import json
import zipfile
import sys
from pathlib import Path
from datetime import date, timedelta

import pytest
from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from adapters import weekly_xlsx as weekly  # noqa: E402


def workbook(monday, title):
    book = Workbook()
    sheet = book.active
    sheet.append(["Расписание"])
    sheet.append(["День недели", "Время занятий", "Химия"])
    sheet.append([None, None, "1 гр.", "2 гр."])
    sheet.append([None, None, "Дисциплина"])
    sheet.append([f"ПОНЕДЕЛЬНИК {monday:%d.%m.%Y}", "8:30 9:50", f"{title} (лаб.) п/гр.А Иванов И.И. ауд.105"])
    sheet.append([None, "10:10–11:30"])
    sheet.merge_cells("C5:D6")
    sheet.merge_cells("A5:A6")
    data = io.BytesIO()
    book.save(data)
    return data.getvalue()


def archive(file, data):
    with zipfile.ZipFile(file, "w") as z:
        z.writestr("folder/Расписание недели.xlsx", data)
        z.writestr("Русский язык 1 курс.xlsx", "ignored")


def test_shared_merged_laboratory():
    monday = date(2026, 11, 23)
    weeks = weekly.parse_book(workbook(monday, "Неорганическая химия"))
    feed, order = weekly.build_feed(weeks, ["1", "2"])
    day = feed["weeks"][0]["days"][0]
    assert order == ["1", "2"]
    for group in ("0", "1"):
        [lesson] = day["lessons"][group]
        assert (lesson["start"], lesson["end"], lesson["type"]) == ("08:30", "11:30", "LAB")
        assert lesson["teachers"] == ["Иванов И.И."]
        assert lesson["rooms"] == ["105"]
        assert lesson["tags"] == ["подгруппа А"]
        assert lesson["sharedWith"] == [0, 1]


def test_dates_cancellations_and_parallel_halves():
    day = date(2026, 11, 18)
    slot = (510, 590)
    assert weekly.parse_cell("Право (сем.) ауд.601 (25.11)", day, slot) == []
    assert weekly.parse_cell("Право (сем.) ауд.601 (18,25.11)", day, slot)
    [canceled] = weekly.parse_cell("снять 18.11 Право (сем.) ауд.601", day, slot)
    assert canceled.cancelled and canceled.title == "Право"
    [earlier] = weekly.parse_cell("8:15 Иностранный язык (англ.) доц. Черенда А.Э. ауд.704", day, slot)
    assert (earlier.start, earlier.end) == (495, 590)
    assert earlier.title == "Иностранный язык (англ.)"
    lessons = weekly.parse_cell("Иностранный язык (прак.) 1/2гр. Иванов И.И. ауд.101, 1/2гр. Петров П.П. ауд.102", day, slot)
    assert [row.rooms for row in lessons] == [("101",), ("102",)]


def test_removed_weeks_are_kept_and_bad_archive_preserves_feed(tmp_path):
    now = weekly.datetime.now(weekly.timezone.utc).date()
    previous = weekly.monday_of(now) - timedelta(days=7)
    current = previous + timedelta(days=7)
    config = {"id": "test", "everyHours": 1, "folders": [{"id": "main", "courses": [
        {"id": "1", "name": "1 курс", "file": r"Расписание недели\.xlsx"},
    ]}]}
    folder = tmp_path / "main.zip"
    archive(folder, workbook(previous, "Первая неделя"))
    weekly.update(config, tmp_path, archive_dir=tmp_path)
    archive(folder, workbook(current, "Вторая неделя"))
    weekly.update(config, tmp_path, archive_dir=tmp_path)
    path = tmp_path / "feeds/test/1.json"
    payload = path.read_bytes()
    result = json.loads(payload)
    assert [w["days"][0]["date"] for w in result["weeks"]] == [previous.isoformat(), current.isoformat()]
    assert weekly.update(config, tmp_path, archive_dir=tmp_path) == []
    folder.write_bytes(b"HTML error instead of zip")
    with pytest.raises(zipfile.BadZipFile):
        weekly.update(config, tmp_path, archive_dir=tmp_path)
    assert path.read_bytes() == payload


def test_folder_links_use_visible_course_and_reject_ambiguity(monkeypatch):
    cfg = {"page": "https://example.org/", "folders": [{"id": "1", "label": "1 курс"}]}
    page = """<a href="https://example.net/scl/fo/x">1 курс</a>
              <a href="https://www.dropbox.com/scl/fo/one?dl=0&amp;extra=ok"><span>1&nbsp;курс</span></a>
              <a href="https://www.dropbox.com/scl/fo/other">Расписание экзаменов</a>"""
    monkeypatch.setattr(weekly, "download", lambda _: page.encode())
    assert weekly.folder_urls(cfg) == {"1": "https://www.dropbox.com/scl/fo/one?dl=1&extra=ok"}
    page += '<a href="https://www.dropbox.com/scl/fo/two">1 курс</a>'
    with pytest.raises(ValueError, match="однозначной"):
        weekly.folder_urls(cfg)
    page = ""
    with pytest.raises(ValueError, match="однозначной"):
        weekly.folder_urls(cfg)
