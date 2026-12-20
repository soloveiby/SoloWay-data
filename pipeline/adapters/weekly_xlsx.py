"""Weekly Excel grids with explicit dates, groups in columns and shared folders."""
from __future__ import annotations

import hashlib
import io
import json
import re
import urllib.request
import zipfile
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

from adapters.gsheet_term import read_xlsx

CLOCK = r"(?<![\d.])([01]?\d|2[0-3])[:.]([0-5]\d)(?![\d.])"
SLOT = re.compile(CLOCK)
START = re.compile(rf"^\s*{CLOCK}\s*(?:[-–—]\s*{CLOCK}\s*)?")
DAY = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(20\d{2})\b")
GROUP = re.compile(r"^\s*(\d+)\s*гр(?:\.|уппа\b)\s*(.*)$", re.I)
KIND = re.compile(r"\((лек\.?|лаб\.?|практ?\.?|сем\.?|выездной сем\.?|уср|контрольная работа|зач[её]т|консультация)\)", re.I)
TYPES = {"лек": "LECTURE", "лаб": "LAB", "прак": "PRACTICE", "практ": "PRACTICE", "сем": "SEMINAR", "выездной сем": "SEMINAR"}
ROOM = re.compile(r"(?<!\w)ауд\.?\s*[:№]?\s*(\d+[а-яёa-z]?(?:/\d+[а-яёa-z]?)?)", re.I)
TEACHER = re.compile(r"(?<!\w)[А-ЯЁ][а-яё]+(?:[- ][А-ЯЁ][а-яё]+)*\s*[А-ЯЁ][а-яё]{0,2}\.\s*[А-ЯЁ]\.")
FULL_NAME = re.compile(r"\b[А-ЯЁ][а-яё-]+\s+[А-ЯЁ][а-яё-]+\s+[А-ЯЁ][а-яё]+(?:ович|евич|овна|евна|ична)\b")
URL = re.compile(r"https?://\S+")
SUBGROUP = re.compile(r"(?<!\w)(?:п\s*/\s*гр\.?\s*([А-ЯA-Z\d]+)|([1-9]/[1-9])\s*гр\.?)", re.I)
MD = r"\d{1,2}\.\d{1,2}(?![\d.])"
PERIOD = re.compile(rf"({MD})(?:\s*[-–—]\s*({MD}))?")
SHORT_DATES = re.compile(r"(?<![\d.])((?:\d{1,2}\s*,\s*)+)(\d{1,2})\.(\d{1,2})(?![\d.])")
PARENS = re.compile(r"\(([^()]*)\)")
CANCEL = re.compile(r"^(?:снять|отмена|отменено|не будет)\s*((?:" + MD + r")(?:\s*[-–—,]\s*(?:" + MD + r"))*)?\s*", re.I)
CLASS_HOUR = re.compile(r"информац(?:ионный)?\.?\s*час|кураторский час", re.I)
POSITION = re.compile(r"\s*(?:ст\.\s*преп\.|преп\.\s*стаж\.|доц\.?|проф\.?|преп\.?|асс\.?)\s*$", re.I)
MAX_ARCHIVE = 8 * 1024 * 1024
MAX_SHEET = 2 * 1024 * 1024
MAX_WORKBOOK_XML = 24 * 1024 * 1024
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря")


@dataclass(frozen=True)
class Lesson:
    start: int
    end: int
    title: str
    kind: str
    teachers: tuple[str, ...] = ()
    rooms: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    details: tuple[str, ...] = ()
    cancelled: bool = False


def clock(hour: str, minute: str) -> int:
    return int(hour) * 60 + int(minute)


def time_label(minute: int) -> str:
    return f"{minute // 60:02}:{minute % 60:02}"


def monday_of(day: date) -> date:
    return day - timedelta(days=day.weekday())


def tidy(text: str) -> str:
    return " ".join(text.split()).strip(" ,;–—-")


def unique(items):
    return tuple(dict.fromkeys(items))


def date_near(value: str, day: date) -> date | None:
    d, m = map(int, value.split("."))
    candidates = []
    for year in (day.year - 1, day.year, day.year + 1):
        try:
            candidates.append(date(year, m, d))
        except ValueError:
            continue
    return min(candidates, key=lambda value: abs(value - day), default=None)


def scheduled_on(value: str, day: date) -> bool:
    value = SHORT_DATES.sub(lambda m: ", ".join(f"{d}.{m[3]}" for d in re.findall(r"\d+", m[1]) + [m[2]]), value)
    bound = re.fullmatch(rf"\s*(с|по)\s+({MD})\.?\s*", value, re.I)
    if bound:
        edge = date_near(bound[2], day)
        return bool(edge and (day >= edge if bound[1].lower() == "с" else day <= edge))
    for match in PERIOD.finditer(value):
        start = date_near(match[1], day)
        end = date_near(match[2], day) if match[2] else start
        if start and end and start <= day <= end:
            return True
    return False


def dated_suffix(value: str) -> bool:
    """Explicit date lists/ranges and short qualifiers, without mistaking addresses for dates."""
    value = SHORT_DATES.sub(lambda m: f"{m[2]}.{m[3]}", value.strip())
    if re.fullmatch(rf"(?:с|по)\s+{MD}\.?", value, re.I):
        return True
    if not PERIOD.match(value):
        return False
    suffix = PERIOD.sub("", value).strip(" ,.;")
    return not suffix or bool(re.fullmatch(r"(?:послед\w*|начало|доп\.?|уср|каждую неделю)", suffix, re.I))


def fields(text: str) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    teachers = unique(tidy(name.group()) for pattern in (TEACHER, FULL_NAME) for name in pattern.finditer(text))
    rooms = unique(m[1].lower() for m in ROOM.finditer(text))
    if not rooms and (URL.search(text) or re.search(r"\bДО\b", text)):
        rooms = ("Дистанционно",)
    tags = unique("подгруппа " + m[1].upper() if m[1] else m[2] + " группы" for m in SUBGROUP.finditer(text))
    return teachers, rooms, tags


def class_hours(text: str, day: date, slot: tuple[int, int]) -> list[Lesson]:
    times = list(SLOT.finditer(text))
    teachers, rooms, _ = fields(text)
    lessons = []
    for i, match in enumerate(times):
        body = text[match.end():times[i + 1].start() if i + 1 < len(times) else len(text)]
        kind = CLASS_HOUR.search(body)
        if not kind:
            continue
        order = re.search(r"\b(I{1,3}|IV|V)\s+[а-яё]+", body, re.I)
        if order and ("I", "II", "III", "IV", "V").index(order[1].upper()) != (day.day - 1) // 7:
            continue
        start = clock(*match.groups())
        end = clock(*times[i + 1].groups()) if i + 1 < len(times) else slot[1]
        end = min(start + 20, end) if end > start else start + 20
        title = "Кураторский час" if kind[0].lower().startswith("куратор") else "Информационный час"
        lessons.append(Lesson(start, end, title, "OTHER", teachers if title.startswith("Кураторский") else (), rooms, details=(tidy(text),)))
    return lessons


def segment_cell(text: str) -> list[str]:
    segments = []
    for line in filter(None, (line.strip() for line in text.splitlines())):
        if not segments or KIND.search(line) or CLASS_HOUR.search(line):
            segments.append(line)
        else:
            segments[-1] += " " + line
    return segments


def parse_cell(text: str, day: date, slot: tuple[int, int]) -> list[Lesson]:
    lessons = []
    for segment in segment_cell(text):
        raw = tidy(segment)
        if not raw or re.fullmatch(r"[-–—]+", raw):
            continue
        if CLASS_HOUR.search(raw) and SLOT.search(raw) and not KIND.search(raw):
            lessons.extend(class_hours(raw, day, slot))
            continue
        start, end = slot
        empty = CANCEL.match(raw)
        cancelled = bool(empty and (not empty[1] or scheduled_on(empty[1], day)))
        body = raw[empty.end():] if empty else raw
        periods = [p[1] for p in PARENS.finditer(body) if dated_suffix(p[1])]
        if periods and not any(scheduled_on(p, day) for p in periods):
            continue
        when = START.match(body)
        if when:
            start = clock(when[1], when[2])
            end = clock(when[3], when[4]) if when[3] else end if start < end else start + slot[1] - slot[0]
            body = body[when.end():]
        if not start < end < 24 * 60:
            continue
        mark = KIND.search(body)
        if mark:
            title = tidy(body[:mark.start()])
            kind = TYPES.get(mark[1].lower().rstrip("."), "OTHER")
            extra = body[mark.end():]
        else:
            boundaries = [m.start() for exp in (TEACHER, FULL_NAME, ROOM, SUBGROUP, URL) if (m := exp.search(body))]
            boundary = min(boundaries, default=len(body))
            title = tidy(POSITION.sub("", body[:boundary]))
            kind, extra = "OTHER", body[boundary:]
        if not title:
            continue
        teachers, rooms, tags = fields(extra)
        numbered = list(SUBGROUP.finditer(extra))
        parts = [extra[m.start(): numbered[i + 1].start() if i + 1 < len(numbered) else len(extra)]
                 for i, m in enumerate(numbered)] if len(numbered) > 1 else []
        if parts and all(any(fields(part)[:2]) for part in parts):
            for part in parts:
                own_teachers, own_rooms, own_tags = fields(part)
                lessons.append(Lesson(start, end, title, kind, own_teachers, own_rooms, own_tags, (raw,), cancelled))
        else:
            lessons.append(Lesson(start, end, title, kind, teachers, rooms, tags, (raw,), cancelled))
    return lessons


def join_labs(lessons: list[Lesson], slots: list[tuple[int, int]]) -> list[Lesson]:
    """Extend laboratory blocks repeated in neighbouring timetable rows."""
    slot_pairs = {(a[1], b[0]) for a, b in zip(slots, slots[1:])}
    result = []
    for lesson in sorted(lessons, key=lambda item: item.start):
        if lesson.kind == "LAB":
            for i in range(len(result) - 1, -1, -1):
                previous = result[i]
                continues = previous.start == lesson.start or (previous.end, lesson.start) in slot_pairs
                same = replace(previous, start=lesson.start, end=lesson.end, details=lesson.details) == lesson
                if continues and same:
                    result[i] = replace(previous, end=max(previous.end, lesson.end), details=unique(previous.details + lesson.details))
                    break
            else:
                result.append(lesson)
        else:
            result.append(lesson)
    return sorted(result, key=lambda x: (x.start, x.end, x.title, x.tags))


def as_dict(lesson: Lesson) -> dict:
    return {"start": time_label(lesson.start), "end": time_label(lesson.end), "title": lesson.title,
            "type": lesson.kind, "teachers": list(lesson.teachers), "rooms": list(lesson.rooms),
            "tags": list(lesson.tags), "details": list(lesson.details), "cancelled": lesson.cancelled}


def parse_book(data: bytes) -> dict[str, dict]:
    weeks: dict[str, dict] = {}
    for rows in read_xlsx(data).values():
        head = next((i for i, row in enumerate(rows) if row and tidy(row[0]).lower() == "день недели"), None)
        if head is None or head + 1 >= len(rows):
            continue
        groups = {}
        columns = []
        for column, label in enumerate(rows[head + 1][2:], 2):
            match = GROUP.fullmatch(label)
            if not match:
                continue
            number = match[1]
            name = "Группа " + number + (" " + tidy(match[2]) if match[2] else "")
            group = {"name": name, "specialty": tidy(rows[head][column]), "code": "", "profiles": []}
            groups.setdefault(number, group)
            columns.append((column, number))
        current = None
        days: dict[date, dict[str, list[Lesson]]] = {}
        day_slots: dict[date, list[tuple[int, int]]] = {}
        for row in rows[head + 2:]:
            if len(row) < 2:
                continue
            label = DAY.search(row[0])
            if label:
                current = date(int(label[3]), int(label[2]), int(label[1]))
            times = SLOT.findall(row[1])
            if current is None or len(times) != 2:
                continue
            slot = tuple(clock(*value) for value in times)
            if slot[0] >= slot[1]:
                continue
            day_slots.setdefault(current, []).append(slot)
            day = days.setdefault(current, defaultdict(list))
            for column, number in columns:
                if column < len(row) and row[column].strip():
                    day[number].extend(parse_cell(row[column], current, slot))
        if not groups or not any(any(lessons.values()) for lessons in days.values()):
            continue
        for day, lessons in days.items():
            key = monday_of(day).isoformat()
            week = weeks.setdefault(key, {"groups": {}, "days": {}})
            week["groups"].update(groups)
            week["days"][day.isoformat()] = {
                number: [as_dict(l) for l in join_labs(list(dict.fromkeys(items)), sorted(set(day_slots[day])))]
                for number, items in lessons.items() if items
            }
    return weeks


def week_title(monday: date) -> str:
    last = monday + timedelta(days=5)
    if monday.month == last.month:
        return f"{monday.day}–{last.day} {MONTHS[last.month - 1]}"
    return f"{monday.day} {MONTHS[monday.month - 1]} – {last.day} {MONTHS[last.month - 1]}"


def build_feed(weeks: dict[str, dict], order: list[str]) -> tuple[dict, list[str]]:
    groups = {}
    for week in weeks.values():
        groups.update(week["groups"])
    ids = [key for key in order if key in groups] + [key for key in groups if key not in order]
    indexes = {key: i for i, key in enumerate(ids)}
    entries = [{"index": indexes[key], **groups[key]} for key in ids]
    result = []
    for start, week in sorted(weeks.items()):
        days = []
        for day, values in sorted(week["days"].items()):
            shared = defaultdict(list)
            for key, lessons in values.items():
                for item in lessons:
                    shared[json.dumps({k: v for k, v in item.items() if k != "details"}, sort_keys=True)].append(indexes[key])
            mapped = {str(indexes[key]): [{**item, "sharedWith": list(dict.fromkeys(shared[
                json.dumps({k: v for k, v in item.items() if k != "details"}, sort_keys=True)]))}
                for item in lessons] for key, lessons in values.items()}
            days.append({"date": day, "lessons": mapped})
        result.append({"title": week_title(date.fromisoformat(start)), "groups": entries, "days": days})
    return {"format": "soloweek-schedule", "version": 1, "weeks": result}, ids


class FolderLinks(HTMLParser):
    """Собираем публичные папки по видимому тексту ссылки, включая вложенные span."""

    def __init__(self):
        super().__init__()
        self.links = defaultdict(set)
        self.url = None
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.url = dict(attrs).get("href")
            self.text = []

    def handle_data(self, data):
        if self.url:
            self.text.append(data)

    def handle_endtag(self, tag):
        if tag != "a" or not self.url:
            return
        url = urlsplit(self.url)
        self.url = None
        if url.scheme != "https" or url.netloc not in ("www.dropbox.com", "dropbox.com") or not url.path.startswith("/scl/fo/"):
            return
        query = dict(parse_qsl(url.query))
        query["dl"] = "1"
        label = " ".join("".join(self.text).split()).casefold()
        self.links[label].add(url._replace(query=urlencode(query), fragment="").geturl())


def folder_urls(config):
    # Сервер также поддерживает локальные конфиги с прямыми ссылками.
    if "page" not in config:
        return {folder["id"]: folder["url"] for folder in config["folders"]}
    parser = FolderLinks()
    parser.feed(download(config["page"]).decode("utf-8"))
    parser.close()
    urls = {}
    for folder in config["folders"]:
        matches = parser.links[folder["label"].casefold()]
        if len(matches) != 1:
            raise ValueError(f"нет однозначной ссылки на папку {folder['label']}")
        urls[folder["id"]] = next(iter(matches))
    return urls


def download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "SoloWay-schedule-bot"})
    with urllib.request.urlopen(request, timeout=18) as response:
        data = response.read(MAX_ARCHIVE + 1)
    if len(data) > MAX_ARCHIVE:
        raise ValueError("архив расписаний слишком большой")
    return data


def json_file(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def dump(path: Path, value: dict) -> bool:
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"
    if path.is_file() and path.read_text(encoding="utf-8") == payload:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(path)
    return True


def read_folder(data: bytes, courses: list[dict]) -> dict:
    result = {c["id"]: {} for c in courses}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for entry in sorted(archive.infolist(), key=lambda x: x.date_time):
            if entry.is_dir():
                continue
            name = Path(entry.filename).name
            course = next((c for c in courses if re.fullmatch(c["file"], name, re.I)), None)
            if not course:
                continue
            if entry.file_size > MAX_SHEET:
                raise ValueError("таблица расписания слишком большая")
            workbook = archive.read(entry)
            with zipfile.ZipFile(io.BytesIO(workbook)) as xlsx:
                if sum(item.file_size for item in xlsx.infolist()) > MAX_WORKBOOK_XML:
                    raise ValueError("распакованная таблица расписания слишком большая")
            weeks = parse_book(workbook)
            if not weeks:
                raise ValueError(f"не распознана сетка {name}")
            result[course["id"]].update(weeks)
    missing = [cid for cid, weeks in result.items() if not weeks]
    if missing:
        raise ValueError("в папке отсутствуют недельные таблицы: " + ", ".join(missing))
    return result


def update(config: dict, root: Path, offline: bool = False, force: bool = False, archive_dir: Path | None = None) -> list[str]:
    sid = config["id"]
    state = root / "state" / sid
    meta_path = state / "meta.json"
    meta = json_file(meta_path)
    now = datetime.now(timezone.utc)
    last = meta.get("lastOk")
    if last and not (offline or force or archive_dir) and now - datetime.fromisoformat(last) < timedelta(hours=config["everyHours"]):
        return []

    incoming: dict[str, dict] = {}
    fingerprints = {}
    if not offline:
        urls = {} if archive_dir else folder_urls(config)
        for folder in config["folders"]:
            data = (archive_dir / (folder["id"] + ".zip")).read_bytes() if archive_dir else download(urls[folder["id"]])
            fingerprints[folder["id"]] = hashlib.sha256(data).hexdigest()
            incoming.update(read_folder(data, folder["courses"]))

    prepared = []
    for folder in config["folders"]:
        for course in folder["courses"]:
            cid = course["id"]
            history = state / (cid + ".json")
            old = json_file(history)
            weeks = {**old.get("weeks", {}), **incoming.get(cid, {})}
            cut = (now.date() - timedelta(days=config.get("keepDays", 150))).isoformat()
            weeks = {key: week for key, week in weeks.items() if key >= cut}
            if not weeks:
                raise ValueError(f"нет сохранённого расписания курса {cid}")
            feed, order = build_feed(dict(sorted(weeks.items())), old.get("order", []))
            prepared.append((course, history, {"weeks": weeks, "order": order}, feed))

    out = root / "feeds" / sid
    log, courses = [], []
    for course, history, cache, feed in prepared:
        cid = course["id"]
        if dump(out / (cid + ".json"), feed):
            log.append(f"{sid}: {course['name']} — файл обновлён")
        dump(history, cache)
        courses.append({"id": f"{sid}/{cid}", "name": course["name"], "groups": len(feed["weeks"][-1]["groups"])})
    index_path = out / "index.json"
    index = {"format": "soloweek-feed", "version": 1, "id": sid, "courses": courses}
    prior = json_file(index_path)
    index["updatedAt"] = prior.get("updatedAt") if not log and prior.get("courses") == courses else now.strftime("%Y-%m-%dT%H:%M:%SZ")
    dump(index_path, index)
    if not offline and not archive_dir:
        dump(meta_path, {"lastOk": datetime.now(timezone.utc).isoformat(), "archives": fingerprints})
    return log
