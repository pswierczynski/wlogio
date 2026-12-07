"""
holidays.py - polskie święta ustawowo wolne od pracy oraz automatyczne dodawanie ich
do miesiąca rozliczeniowego (przy pierwszym wpisie w nowym miesiącu).
"""
from datetime import date, timedelta
from decimal import Decimal

from wlogio_app import db


def easter(year):
    """Niedziela Wielkanocna (algorytm Gaussa/Meeusa)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def polish_holidays(year):
    """{data: nazwa} świąt ustawowo wolnych od pracy w Polsce."""
    e = easter(year)
    h = {
        date(year, 1, 1): 'Nowy Rok',
        date(year, 1, 6): 'Trzech Króli',
        e: 'Wielkanoc',
        e + timedelta(days=1): 'Poniedziałek Wielkanocny',
        date(year, 5, 1): 'Święto Pracy',
        date(year, 5, 3): 'Święto Konstytucji 3 Maja',
        e + timedelta(days=49): 'Zielone Świątki',
        e + timedelta(days=60): 'Boże Ciało',
        date(year, 8, 15): 'Wniebowzięcie NMP',
        date(year, 11, 1): 'Wszystkich Świętych',
        date(year, 11, 11): 'Narodowe Święto Niepodległości',
        date(year, 12, 24): 'Wigilia',
        date(year, 12, 25): 'Boże Narodzenie',
        date(year, 12, 26): 'Drugi dzień Świąt',
    }
    if year < 2025:  # Wigilia jest dniem wolnym dopiero od 2025 r.
        h.pop(date(year, 12, 24), None)
    return h


CUSTOM_HOLIDAY_DEFAULT_NAME = 'Dzień wolny firmy'


def company_id_for(user_id):
    """Firma, której kalendarz świąt obowiązuje dane konto (pracownik → jego firma, firma → ona sama)."""
    from wlogio_app.models import User
    u = db.session.get(User, user_id) if user_id else None
    if not u:
        return None
    if u.account_type == 'employee':
        return u.company_id
    if u.account_type == 'company':
        return u.id
    return None


def holidays_for(user_id, year):
    """{data: nazwa} świąt obowiązujących dane konto w roku: państwowe + ustawienia firmy
    (dodatkowe dni wolne, wyłączone święta)."""
    from wlogio_app.models import CompanyHoliday
    h = polish_holidays(year)
    cid = company_id_for(user_id)
    if cid:
        rows = CompanyHoliday.query.filter(
            CompanyHoliday.company_id == cid,
            CompanyHoliday.date >= date(year, 1, 1), CompanyHoliday.date <= date(year, 12, 31)).all()
        for r in rows:
            if r.kind == 'skip':
                h.pop(r.date, None)
            else:
                h[r.date] = r.name or CUSTOM_HOLIDAY_DEFAULT_NAME
    return h


def sync_holiday_entries(company_id, day, is_holiday):
    """
    Dopasowuje wpisy 'holiday' wszystkich pracowników firmy do stanu dnia `day`.
    is_holiday=True: dodaje wpis święta (8 h płatne) tam, gdzie dzień jest roboczy, miesiąc ma już
    wpisy i dzień nie ma żadnego wpisu (istniejące wpisy zostają bez zmian).
    is_holiday=False: usuwa wpisy 'holiday' z tego dnia. Nie robi commita.
    Pracownik z pustym miesiącem dostanie święto przy pierwszym wpisie (seed_month_holidays).
    """
    from wlogio_app.models import User, WorkEntry, MonthConfig
    from wlogio_app.calculator import billing_key_for_date, latest_config_before

    employees = User.query.filter_by(company_id=company_id, account_type='employee').all()
    changed = 0
    for emp in employees:
        existing = WorkEntry.query.filter_by(user_id=emp.id, date=day).first()
        if not is_holiday:
            if existing and existing.entry_type == 'holiday':
                db.session.delete(existing)
                changed += 1
            continue
        if existing:
            continue
        by, bm = billing_key_for_date(emp.id, day)
        if month_is_empty(emp.id, by, bm):
            continue
        cfg = (MonthConfig.query.filter_by(user_id=emp.id, billing_year=by, billing_month=bm).first()
               or latest_config_before(emp.id, by, bm))
        work_days = cfg.work_days_list() if cfg else [0, 1, 2, 3, 4]
        if day.weekday() not in work_days:
            continue
        db.session.add(WorkEntry(
            user_id=emp.id, date=day, billing_year=by, billing_month=bm,
            entry_type='holiday', hours_worked=Decimal('8'), hours_billed=Decimal('8')))
        changed += 1
    return changed


def seed_month_holidays(user_id, billing_year, billing_month, config):
    """
    Dodaje wpisy 'holiday' (8 h płatne) dla świąt wypadających w dniach roboczych
    miesiąca rozliczeniowego (wg dni pracy z konfiguracji miesiąca).
    Dni, które już mają jakikolwiek wpis (np. praca w święto), pozostają bez zmian.
    Nie robi commita — robi to wywołujący.
    """
    from wlogio_app.models import WorkEntry
    from wlogio_app.calculator import get_billing_period_range

    rng = get_billing_period_range(user_id, billing_year, billing_month, config.billing_start_day)
    if not rng:
        return 0
    d_from, d_to = rng
    work_days = config.work_days_list()
    taken = {e.date for e in WorkEntry.query.filter(
        WorkEntry.user_id == user_id, WorkEntry.date >= d_from, WorkEntry.date <= d_to)}

    added = 0
    for year in {d_from.year, d_to.year}:
        for day, _name in sorted(holidays_for(user_id, year).items()):
            if not (d_from <= day <= d_to) or day in taken or day.weekday() not in work_days:
                continue
            db.session.add(WorkEntry(
                user_id=user_id, date=day,
                billing_year=billing_year, billing_month=billing_month,
                entry_type='holiday',
                hours_worked=Decimal('8'), hours_billed=Decimal('8'),
            ))
            added += 1
    return added


def month_is_empty(user_id, billing_year, billing_month):
    """True, jeśli konto nie ma jeszcze żadnego wpisu w tym miesiącu rozliczeniowym."""
    from wlogio_app.models import WorkEntry
    return WorkEntry.query.filter_by(
        user_id=user_id, billing_year=billing_year, billing_month=billing_month).first() is None
