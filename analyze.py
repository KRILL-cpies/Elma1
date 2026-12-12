import argparse
import csv
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from pathlib import Path
from statistics import median


ROOT = Path(__file__).resolve().parent
CUTOFF = datetime.fromisoformat("2026-07-01T00:00:00+03:00")
CHECK = "Проверка заявки"
APPROVE = "Согласование руководителем"
REWORK = "Доработка заявки"
BUDGET = "Согласование бюджета"
LEGAL = "Проверка договора"
FULFILL = "Исполнение заявки"
AUDIT = "Внеплановая проверка"
ROLES = {
    CHECK: "specialist",
    APPROVE: "manager",
    REWORK: "requester",
    BUDGET: "finance",
    LEGAL: "legal",
    FULFILL: "procurement",
    AUDIT: "auditor",
}


def describe(event):
    return f"{event['ActivityName']} (EventIndex {event['EventIndex']})"


def working_hours(start, end):
    seconds = 0
    day = start.date()
    while day <= end.date():
        if day.weekday() < 5:
            opening = datetime.combine(day, time(9), start.tzinfo)
            closing = datetime.combine(day, time(18), start.tzinfo)
            overlap = min(end, closing) - max(start, opening)
            seconds += max(0, overlap.total_seconds())
        day += timedelta(days=1)
    return seconds / 3600


def load(input_path):
    cases = defaultdict(list)
    event_ids = set()
    with input_path.open(encoding="utf-8-sig", newline="") as file:
        for event in csv.DictReader(file):
            event["EventIndex"] = int(event["EventIndex"])
            event["t"] = datetime.fromisoformat(event["Timestamp"])
            assert event["EventId"] not in event_ids
            event_ids.add(event["EventId"])
            cases[event["ProcessInstanceId"]].append(event)
    return dict(cases)


def describe_cutoff(cases):
    late = [e for events in cases.values() for e in events if e["t"] >= CUTOFF]
    open_cases = Counter()
    for events in cases.values():
        prefix = sorted((e for e in events if e["t"] < CUTOFF), key=lambda e: e["EventIndex"])
        if prefix and prefix[-1]["EventType"] != "process_completed":
            last = prefix[-1]
            task = last["ActivityName"] if last["EventType"] == "task_created" else "между задачами"
            open_cases[last["RequestType"], task] += 1
    print("После номинального среза", len(late), "событий в",
          len({e["ProcessInstanceId"] for e in late}), "заявках",
          "по типам", dict(Counter(e["EventType"] for e in late)),
          "до", max((e["Timestamp"] for e in late), default="нет событий"))
    print("Открытые на номинальном срезе", dict(open_cases))


def inspect_log(cases):
    groups = defaultdict(list)
    case_tasks = {}
    task_ids = set()
    case_times = defaultdict(list)
    routes = Counter()
    roles = defaultdict(set)
    event_counts = Counter()
    for pid, events in cases.items():
        events.sort(key=lambda e: e["EventIndex"])
        assert [e["EventIndex"] for e in events] == list(range(1, len(events) + 1))
        assert [e["t"] for e in events] == sorted(e["t"] for e in events)
        assert [e["EventType"] for e in events[:2]] == [
            "process_started", "automatic_completed",
        ]
        assert Counter(e["EventType"] for e in events)["process_started"] == 1
        assert Counter(e["EventType"] for e in events)["automatic_completed"] == 1
        for field in ("RequestType", "Amount", "TemplateVersion"):
            assert len({e[field] for e in events}) == 1
        seen = {}
        closed = {}
        for event in events:
            kind = event["EventType"]
            event_counts[kind] += 1
            if event["UserId"]:
                roles[event["Role"]].add(event["UserId"])
            task_id = event["TaskId"]
            if kind == "task_created":
                assert task_id and task_id not in task_ids
                assert not event["UserId"] and not event["Role"]
                task_ids.add(task_id)
                seen[task_id] = event
            if kind == "task_completed":
                assert task_id in seen and task_id not in closed
                start = seen[task_id]
                assert start["ActivityId"] == event["ActivityId"]
                assert start["ActivityName"] == event["ActivityName"]
                closed[task_id] = event
                hours = working_hours(start["t"], event["t"])
                groups[(event["RequestType"], event["ActivityName"])].append(hours)
        finished = events[-1]["EventType"] == "process_completed"
        assert sum(e["EventType"] == "process_completed" for e in events) == int(finished)
        assert len(seen) - len(closed) in ((0,) if finished else (0, 1))
        outcome = events[-1]["Result"] if finished else "open"
        kind = events[0]["RequestType"]
        if finished:
            start, end = events[0]["t"], events[-1]["t"]
            case_times[kind, outcome].append(
                (working_hours(start, end), (end - start).total_seconds() / 3600)
            )
        route = tuple((e["ActivityName"], e["Result"]) for e in closed.values())
        routes[kind, outcome, route] += 1
        case_tasks[pid] = (seen, closed)
    print("События", dict(event_counts))
    print("Уникальные UserId по ролям", {r: len(ids) for r, ids in roles.items()})
    for key, times in sorted(case_times.items()):
        print("Процессы", *key, len(times), "медианы, рабочие и календарные часы",
              *(round(median(values), 2) for values in zip(*times)))
    for key, hours in sorted(groups.items()):
        print("Задания", *key, len(hours), f"медиана {median(hours):.3f} ч")
    for (kind, outcome, route), count in routes.most_common():
        print("Маршрут", kind, outcome, count, route)
    return groups, case_tasks


def detect(cases, groups, case_tasks):
    anomalies = []
    baselines = {key: median(hours) for key, hours in groups.items()}
    for pid, events in sorted(cases.items()):
        def flag(category, message):
            anomalies.append((pid, category, message))

        seen, closed = case_tasks[pid]
        kind = events[0]["RequestType"]
        outcome = events[-1]["Result"] if events[-1]["EventType"] == "process_completed" else "open"
        main = [e for e in closed.values() if e["ActivityName"] != AUDIT]
        audits = [e for e in closed.values() if e["ActivityName"] == AUDIT]
        returns = [e for e in main if e["ActivityName"] == APPROVE and e["Result"] == "return"]
        repeats = [second for first, second in zip(main, main[1:])
                   if first["ActivityName"] == second["ActivityName"] == CHECK]
        if repeats:
            details = ", ".join(describe(e) for e in repeats)
            flag("Повтор без возврата",
                 f"{details}: непосредственно перед повтором уже закрыта проверка. "
                 "Между проверками нет решения return и доработки. TaskId различаются.")
        if len(returns) >= 2:
            indexes = ", ".join(str(e["EventIndex"]) for e in returns)
            flag("Многократная доработка",
                 f"Руководитель вернул заявку {len(returns)} раз, EventIndex {indexes}. "
                 "В журнале обычны 0 или 1 возврат. Циклы допустимы, проверьте причину повторов.")
        if audits:
            details = ", ".join(describe(e) for e in audits)
            flag("Внеплановый контроль",
                 f"{details}: задания закрыл auditor с accept. "
                 "Проверки добавлены после решения руководителя и после бюджета. "
                 "Нужна бизнес-причина дополнительного контроля.")
        if outcome == "fulfilled":
            required = [CHECK, APPROVE, BUDGET]
            if kind == "contract":
                required.append(LEGAL)
            required.append(FULFILL)
            accepted = {name: [e for e in main if e["ActivityName"] == name
                               and e["Result"] == "accept"] for name in required}
            missing = [name for name in required if not accepted[name]]
            if missing:
                details = ", ".join(missing)
                flag("Пропуск обязательного этапа",
                     f"Заявка {kind} завершена с fulfilled (EventIndex {events[-1]['EventIndex']}). "
                     f"Нет закрытия с accept для этапа «{details}».")
            reversals = [(before, after) for first_idx, first in enumerate(required)
                         for second in required[first_idx + 1:]
                         if accepted[first] and accepted[second]
                         for before, after in [(accepted[first][0], accepted[second][0])]
                         if before["EventIndex"] > after["EventIndex"]]
            if reversals:
                details = ", ".join(f"{describe(after)} раньше «{describe(before)}»"
                                    for before, after in reversals)
                flag("Нарушение порядка", f"Обязательные этапы закрыты в обратном порядке: {details}.")

        wrong_roles = []
        short = []
        long = []
        for task_id, end in closed.items():
            name = end["ActivityName"]
            start = seen[task_id]
            seconds = (end["t"] - start["t"]).total_seconds()
            hours = working_hours(start["t"], end["t"])
            baseline = baselines[kind, name]
            if end["Role"] != ROLES[name]:
                details = f"{describe(end)}: роль {end['Role']} вместо {ROLES[name]}, результат {end['Result']}."
                if end["UserId"] == events[0]["UserId"]:
                    details += " Исполнитель и инициатор совпадают по UserId."
                wrong_roles.append(details)
            if seconds < 60:
                short.append(f"{describe(end)}: {seconds:.0f} с при медиане {baseline * 60:.1f} мин")
            if hours > 5 * baseline and len(groups[kind, name]) >= 20:
                long.append(f"{describe(end)}: {hours:.2f} раб. ч, {seconds / 3600:.2f} календ. ч "
                            f"при медиане {baseline:.2f} раб. ч")
        if wrong_roles:
            flag("Несоответствие роли", " ".join(wrong_roles))
        if short:
            flag("Сверхбыстрое закрытие", f"{kind}. " + ". ".join(short) + ".")
        if long:
            flag("Длительное закрытое задание", f"{kind}. " + ". ".join(long) + ".")
        for task_id in seen.keys() - closed.keys():
            start = seen[task_id]
            key = kind, start["ActivityName"]
            if not groups[key]:
                continue
            upper = max(groups[key])
            hours = working_hours(start["t"], CUTOFF)
            if hours > upper:
                calendar = (CUTOFF - start["t"]).total_seconds() / 3600
                flag("Длительное открытое задание",
                     f"{describe(start)} создано {start['Timestamp']} и открыто на срезе. "
                     f"Нижняя граница {hours:.2f} раб. ч ({calendar:.2f} календ. ч), "
                     f"максимум закрытых заданий этого этапа для {kind} {upper:.2f} раб. ч.")
    return anomalies


def defaults():
    return next((p for p in (ROOT / "students.csv", ROOT.parent / "students.csv")
                 if p.is_file()), ROOT / "students.csv")


def calculate(input_path):
    all_cases = load(input_path)
    describe_cutoff(all_cases)
    cases = {pid: [e for e in events if e["t"] < CUTOFF]
             for pid, events in all_cases.items()}
    cases = {pid: events for pid, events in cases.items() if events}
    groups, case_tasks = inspect_log(cases)
    anomalies = detect(cases, groups, case_tasks)
    assert len(anomalies) == len({row[:2] for row in anomalies})
    assert all(pid in cases for pid, _, _ in anomalies)
    return anomalies


def main():
    parser = argparse.ArgumentParser(description="Анализ заявок на закупку на дату среза")
    parser.add_argument("--input", type=Path, default=defaults(), help="исходный students.csv")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--verify", type=Path, help="сверить пересчёт с указанным CSV без записи")
    actions.add_argument("--output", type=Path, help="куда записать новый CSV")
    args = parser.parse_args()
    if not args.input.is_file():
        parser.error("Укажите путь к исходному students.csv из задания через --input.")
    header = ["ProcessInstanceId", "AnomalyType", "Explanation"]
    anomalies = calculate(args.input)
    print("Кандидаты", len(anomalies), "признаков на",
          len({pid for pid, _, _ in anomalies}), "заявках")
    print(Counter(category for _, category, _ in anomalies))
    if args.verify:
        with args.verify.open(encoding="utf-8-sig", newline="") as file:
            reader = csv.reader(file)
            if next(reader, None) != header or list(map(tuple, reader)) != anomalies:
                parser.exit(1, "Пересчёт не совпал с CSV.\n")
        print("Пересчёт совпал с CSV, включая все объяснения.")
        return
    output = args.output or (ROOT / "anomalies.recomputed.csv")
    if output.resolve() == args.input.resolve():
        parser.error("Путь для результата не должен совпадать с исходным CSV.")
    try:
        with output.open("x", encoding="utf-8", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(header)
            writer.writerows(anomalies)
    except FileExistsError:
        parser.error("Такой файл уже есть: используйте --verify или укажите другой --output.")
    print("Результат:", output)


if __name__ == "__main__":
    main()
