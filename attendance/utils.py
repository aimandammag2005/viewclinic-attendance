from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Iterable

ARABIC_DAYS = {
    1: "الاثنين",
    2: "الثلاثاء",
    3: "الأربعاء",
    4: "الخميس",
    5: "الجمعة",
    6: "السبت",
    7: "الأحد",
}

ARABIC_MONTHS = [
    "يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
    "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر",
]

ROLE_LABELS = {
    "admin": "مدير النظام",
    "hr": "الموارد البشرية",
    "manager": "مدير فرع/قسم",
    "employee": "موظف",
    "auditor": "مدقق",
}

STATUS_LABELS = {
    "present": "حاضر",
    "late": "متأخر",
    "absent": "غائب",
    "leave": "إجازة",
    "holiday": "عطلة رسمية",
    "off": "يوم راحة",
    "incomplete": "بانتظار الانصراف",
    "pending": "لم يبدأ الدوام",
    "approved": "معتمد",
    "rejected": "مرفوض",
    "cancelled": "ملغي",
    "active": "نشط",
    "archived": "مؤرشف",
    "verified": "موثّق",
    "fallback": "مسار بديل",
    "manual": "إدخال يدوي",
    "failed": "فشل التحقق",
    "in": "حضور",
    "out": "انصراف",
}

STATUS_TONES = {
    "present": "success",
    "late": "warning",
    "absent": "danger",
    "leave": "info",
    "holiday": "info",
    "off": "muted",
    "incomplete": "warning",
    "pending": "muted",
    "approved": "success",
    "rejected": "danger",
    "cancelled": "muted",
    "active": "success",
    "archived": "muted",
    "verified": "success",
    "fallback": "warning",
    "manual": "info",
    "failed": "danger",
}

METHOD_LABELS = {
    "face": "التعرف على الوجه",
    "pin": "رمز PIN",
    "web": "تسجيل عبر الحساب",
    "kiosk": "جهاز حضور",
    "qr": "رمز QR",
    "manual": "إدخال يدوي",
    "correction": "تصحيح معتمد",
    "password": "كلمة المرور",
    "device": "جهاز مسجل",
}

SOURCE_LABELS = {
    "web": "الويب",
    "mobile": "تطبيق الهاتف",
    "kiosk": "جهاز الحضور",
    "qr": "رمز QR",
    "face": "كاميرا الوجه",
    "manual": "إدخال يدوي",
    "correction": "تصحيح معتمد",
    "system": "النظام",
}


def now() -> datetime:
    return datetime.now().replace(microsecond=0)


def now_str() -> str:
    return now().strftime("%Y-%m-%d %H:%M:%S")


def today() -> date:
    return date.today()


def today_str() -> str:
    return today().isoformat()


def parse_date(value: str | None, default: date | None = None) -> date | None:
    if not value:
        return default
    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return default


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%H:%M"):
        try:
            return datetime.strptime(str(value), fmt)
        except (ValueError, TypeError):
            continue
    try:
        return datetime.fromisoformat(str(value))
    except (ValueError, TypeError):
        return None


def fmt_date(value: str | date | None) -> str:
    d = parse_date(value) if not isinstance(value, date) else value
    if not d:
        return "—"
    return f"{d.day} {ARABIC_MONTHS[d.month - 1]} {d.year}"


def fmt_short_date(value: str | date | None) -> str:
    d = parse_date(value) if not isinstance(value, date) else value
    if not d:
        return "—"
    return d.strftime("%Y-%m-%d")


def fmt_time(value: str | datetime | None) -> str:
    if not value:
        return "—"
    if isinstance(value, datetime):
        return value.strftime("%H:%M")
    raw = str(value)
    dt = parse_dt(raw)
    if dt:
        return dt.strftime("%H:%M")
    return raw[:5]


def fmt_dt(value: str | None) -> str:
    dt = parse_dt(value)
    if not dt:
        return "—"
    return f"{fmt_date(dt.date())} - {dt.strftime('%H:%M')}"


def fmt_minutes(minutes: int | float | None, short: bool = False) -> str:
    if minutes is None:
        return "—"
    total = int(round(minutes))
    sign = "-" if total < 0 else ""
    total = abs(total)
    hours, mins = divmod(total, 60)
    if short:
        return f"{sign}{hours:02d}:{mins:02d}"
    if hours and mins:
        return f"{sign}{hours} س {mins} د"
    if hours:
        return f"{sign}{hours} س"
    return f"{sign}{mins} د"


def fmt_hours(minutes: int | float | None) -> str:
    if minutes is None:
        return "0.0"
    return f"{float(minutes) / 60:.1f}"


def day_name(value: str | date) -> str:
    d = parse_date(value) if not isinstance(value, date) else value
    return ARABIC_DAYS.get(d.isoweekday(), "") if d else ""


def workdays_list(csv_value: str | None) -> list[int]:
    if not csv_value:
        return [7, 1, 2, 3, 4]
    result = []
    for part in str(csv_value).replace(" ", "").split(","):
        try:
            num = int(part)
        except ValueError:
            continue
        if 1 <= num <= 7 and num not in result:
            result.append(num)
    return sorted(result) or [7, 1, 2, 3, 4]


def workdays_labels(csv_value: str | None) -> str:
    return "، ".join(ARABIC_DAYS[d] for d in workdays_list(csv_value))


def is_workday(workdays: str | None, d: date) -> bool:
    return d.isoweekday() in workdays_list(workdays)


def combine(d: date, hhmm: str) -> datetime:
    """Combine a date with HH:MM, returning a datetime."""
    hh, mm = (str(hhmm)[:5].split(":") + ["0"])[:2]
    return datetime(d.year, d.month, d.day, int(hh), int(mm))


def shift_bounds(d: date, start_time: str, end_time: str) -> tuple[datetime, datetime]:
    start = combine(d, start_time)
    end = combine(d, end_time)
    if end <= start:
        end += timedelta(days=1)
    return start, end


def count_working_days(start: date, end: date, workdays: str) -> int:
    if end < start:
        return 0
    total = 0
    cursor = start
    while cursor <= end:
        if is_workday(workdays, cursor):
            total += 1
        cursor += timedelta(days=1)
    return total


def month_bounds(d: date | None = None) -> tuple[date, date]:
    d = d or today()
    start = d.replace(day=1)
    if start.month == 12:
        nxt = start.replace(year=start.year + 1, month=1)
    else:
        nxt = start.replace(month=start.month + 1)
    return start, nxt - timedelta(days=1)


def date_range(start: date, end: date) -> Iterable[date]:
    cursor = start
    while cursor <= end:
        yield cursor
        cursor += timedelta(days=1)


def parse_bool(value) -> bool:
    return str(value).lower() in {"1", "true", "on", "yes"}


def safe_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def initials(name: str | None) -> str:
    if not name:
        return "؟"
    parts = [p for p in str(name).split() if p]
    return "".join(p[0] for p in parts[:2])
