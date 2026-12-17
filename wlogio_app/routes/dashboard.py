from flask import Blueprint, render_template, redirect, url_for, flash, request, abort, jsonify
from flask_login import login_required, current_user
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from sqlalchemy.orm import selectinload

from wlogio_app import db
from wlogio_app.periods import MAX_START_DAY
from wlogio_app.badges import BADGE_ICONS, BADGE_COLORS, BADGE_LABELS
from wlogio_app.models import User, WorkEntry, MonthConfig, VacationBalance
from wlogio_app.scope import local_today, get_effective_user, set_viewing_employee, clear_viewing_employee
from wlogio_app.calculator import (
    calculate_month_summary,
    apply_deductions,
    calculate_vacation_used,
    vacation_pool,
    get_billing_period,
    get_or_create_vacation_balance,
    effective_carry,
    format_hours,
    format_currency,
    parse_breaks,
    calculate_hours,
    get_working_days_in_billing_period,
    _get_config_value,
    DEFAULT_ROUND_MINUTES,
    DEFAULT_PAID_BREAK_MINUTES,
    DEFAULT_HOURS_PER_DAY,
    DEFAULT_OVERTIME_RATE,
    DEFAULT_OFFDAY_RATE,
    DEFAULT_SICK_PAY_RATE,
    resolver_for_user,
)

dashboard_bp = Blueprint('dashboard', __name__)

MONTH_NAMES = {
    1: 'Styczeń', 2: 'Luty', 3: 'Marzec', 4: 'Kwiecień',
    5: 'Maj', 6: 'Czerwiec', 7: 'Lipiec', 8: 'Sierpień',
    9: 'Wrzesień', 10: 'Październik', 11: 'Listopad', 12: 'Grudzień'
}


def calculate_forecast(expected_hours, overtime_hours, hourly_rate, bonus,
                       overtime_rate=None, sick_adjustment=0):
    if overtime_rate is None:
        overtime_rate = DEFAULT_OVERTIME_RATE
    rate    = Decimal(str(hourly_rate))
    exp     = Decimal(str(expected_hours))
    ot      = Decimal(str(overtime_hours))
    bon     = Decimal(str(bonus or 0))
    ot_mult = Decimal(str(overtime_rate)) / Decimal('100')
    ot_value = ot * rate * ot_mult if ot >= 0 else ot * rate
    return float(exp * rate + ot_value + bon + Decimal(str(sick_adjustment or 0)))


def recalc_entry_hours(entry, round_minutes, paid_break_minutes):
    """
    Przelicza hours_billed i extra_break_minutes dla wpisu na żywo
    wg aktualnych ustawień konfiguracji miesiąca.

    Zwraca (hours_billed, extra_break_minutes) jako floaty.
    Nie modyfikuje obiektu entry — tylko zwraca wartości do wyświetlenia.

    Używane wyłącznie przez dashboard — baza danych nie jest zmieniana.
    """
    if entry.entry_type != 'work' or not entry.time_start or not entry.time_end:
        return float(entry.hours_billed), entry.extra_break_minutes

    breaks = parse_breaks(entry.breaks) if entry.breaks else []
    calc = calculate_hours(
        entry.time_start, entry.time_end, breaks,
        round_minutes=round_minutes,
        paid_break_minutes=paid_break_minutes,
    )
    return calc['hours_billed'], calc['extra_break_minutes']


class EntryView:
    """
    Lekki wrapper na WorkEntry z nadpisanymi hours_billed i extra_break_minutes
    przeliczonymi na żywo wg aktualnego config. Pozostałe atrybuty delegowane
    do oryginalnego obiektu entry.

    Dzięki temu Jinja2 i calculate_month_summary używają aktualnych wartości
    bez modyfikowania bazy danych.
    """
    def __init__(self, entry, hours_billed, extra_break_minutes):
        self._entry = entry
        self.hours_billed = hours_billed
        self.extra_break_minutes = extra_break_minutes

    def __getattr__(self, name):
        return getattr(self._entry, name)


def build_months_data(user_id, date_from=None, date_to=None, include_empty_current=True,
                      inherit_config=False):
    """
    Buduje listę danych miesięcy rozliczeniowych (dokładnie te same obliczenia
    co panel pracy) — opcjonalnie ograniczoną do wpisów w zakresie dat
    [date_from, date_to]. Współdzielone przez dashboard i eksport, żeby nie
    duplikować logiki liczenia godzin/wynagrodzenia.

    Zwraca (months_data, current_key).
    """
    today = date.today()
    resolver = resolver_for_user(user_id)
    current_billing_year, current_billing_month = resolver.key_for(today)

    query = WorkEntry.query.filter_by(user_id=user_id)
    if date_from is not None:
        query = query.filter(WorkEntry.date >= date_from)
    if date_to is not None:
        query = query.filter(WorkEntry.date <= date_to)

    all_entries = (
        query
        .order_by(
            WorkEntry.billing_year.desc(),
            WorkEntry.billing_month.desc(),
            WorkEntry.date.asc()
        )
        .all()
    )

    periods = defaultdict(list)
    for entry in all_entries:
        periods[(entry.billing_year, entry.billing_month)].append(entry)

    configs = {
        (c.billing_year, c.billing_month): c
        # potrącenia ładowane jednym zapytaniem (zamiast osobnego na każdy miesiąc)
        for c in MonthConfig.query.filter_by(user_id=user_id)
                 .options(selectinload(MonthConfig.deductions)).all()
    }

    sorted_keys = sorted(periods.keys(), key=lambda x: (x[0], x[1]), reverse=True)

    current_key = (current_billing_year, current_billing_month)
    if include_empty_current and current_key not in periods:
        periods[current_key] = []
        if current_key not in sorted_keys:
            sorted_keys.append(current_key)
            # bieżący (pusty) okres musi trafić na swoje miejsce chronologiczne — inaczej przy
            # dniach w przyszłym okresie rok bieżący rozpada się na dwie osobne grupy
            sorted_keys.sort(reverse=True)

    # Brakujące dni robocze (patrz niżej): liczone dopiero od pierwszego dnia z jakimkolwiek wpisem
    # na koncie — dni sprzed rozpoczęcia korzystania z aplikacji nie są „niedodanymi”.
    _first_entry = (db.session.query(db.func.min(WorkEntry.date))
                    .filter(WorkEntry.user_id == user_id).scalar())
    _missing_today = local_today()
    _holiday_cache = {}

    months_data = []
    for key in sorted_keys:
        year, month = key
        entries = periods[key]
        config  = configs.get(key)

        # inherit_config: bieżący okres bez własnych ustawień liczy się wg ustawień ostatniego
        # wcześniejszego okresu (stawka, godziny, dni robocze) — bez premii, bo ta jest jednorazowa.
        inherited = False
        if config is None and inherit_config and key == current_key:
            earlier = [k for k in configs if k < key]
            if earlier:
                config = configs[max(earlier)]
                inherited = True

        hourly_rate    = float(config.hourly_rate) if config else 0.0
        bonus          = float(config.bonus) if config and config.bonus and not inherited else 0.0

        # Pobierz parametry z config
        round_minutes      = int(_get_config_value(config, 'round_minutes',      DEFAULT_ROUND_MINUTES))
        paid_break_minutes = int(_get_config_value(config, 'paid_break_minutes', DEFAULT_PAID_BREAK_MINUTES))
        hours_per_day      = float(_get_config_value(config, 'hours_per_day',    DEFAULT_HOURS_PER_DAY))
        overtime_rate      = int(_get_config_value(config, 'overtime_rate',      DEFAULT_OVERTIME_RATE))
        offday_rate        = int(_get_config_value(config, 'offday_rate',        DEFAULT_OFFDAY_RATE))
        sick_pay_percent   = float(_get_config_value(config, 'sick_pay_percent', DEFAULT_SICK_PAY_RATE))
        work_days          = _get_config_value(config, 'work_days', None)

        # Liczba dni roboczych z uwzględnieniem nowych ustawień
        from wlogio_app.calculator import _parse_work_days
        work_days_list = _parse_work_days(work_days) if work_days else [0,1,2,3,4]
        from datetime import timedelta
        period_range = resolver.range(year, month)
        working_days = 0
        if period_range:
            cur = period_range[0]
            while cur <= period_range[1]:
                if cur.weekday() in work_days_list:
                    working_days += 1
                cur += timedelta(days=1)

        expected_hours = working_days * hours_per_day

        # Wynagrodzenie stałe: stawka = wynagrodzenie / wymagane godziny miesiąca
        if config and config.fixed_salary is not None and expected_hours > 0:
            hourly_rate = float(config.fixed_salary) / expected_hours

        # Przelicz hours_billed i extra_break_minutes na żywo dla każdego wpisu
        entry_views = []
        for entry in entries:
            hb, ebm = recalc_entry_hours(entry, round_minutes, paid_break_minutes)
            entry_views.append(EntryView(entry, hb, ebm))

        summary = calculate_month_summary(
            entry_views, hourly_rate, expected_hours, bonus,
            hours_per_day=hours_per_day,
            overtime_rate=overtime_rate,
            work_days=work_days,
            offday_rate=offday_rate,
            sick_pay_rate=sick_pay_percent,
        )

        # Dni robocze (wg ustawień miesiąca) z przeszłości bez żadnego wpisu w panelu liczą się jako
        # niedobór: każdy zmniejsza nadgodziny o normę dobową, a przez nadgodziny — prognozę.
        # Pomijane: dzisiejszy i przyszłe dni, dni sprzed pierwszego wpisu na koncie, święta
        # (państwowe i firmowe) oraz dni spoza zakresu date_from/date_to.
        missing_days = 0
        if period_range and _first_entry:
            _have = {v.date for v in entry_views}
            _lo = max(period_range[0], _first_entry, date_from or period_range[0])
            _hi = min(period_range[1], _missing_today - timedelta(days=1), date_to or period_range[1])
            _cur = _lo
            while _cur <= _hi:
                if _cur.weekday() in work_days_list and _cur not in _have:
                    if _cur.year not in _holiday_cache:
                        from wlogio_app.holidays import holidays_for
                        _holiday_cache[_cur.year] = holidays_for(user_id, _cur.year)
                    if _cur not in _holiday_cache[_cur.year]:
                        missing_days += 1
                _cur += timedelta(days=1)
        summary['missing_days']  = missing_days
        summary['missing_hours'] = missing_days * hours_per_day
        summary['overtime_hours'] = summary['overtime_hours'] - summary['missing_hours']

        # Potrącenia: wynagrodzenie (z premią) pomniejszone o potrącenia ustawione w miesiącu.
        # net_salary to kwota „na rękę” używana w całej aplikacji; total_with_bonus zostaje
        # kwotą przed potrąceniami.
        deductions = list(config.deductions) if config else []
        ded = apply_deductions(summary['total_with_bonus'], deductions)
        summary['deductions_total']  = ded['total']
        summary['deduction_steps']   = ded['steps']
        summary['net_salary']        = ded['net']
        # bez jednorazowej premii (miesiąc w trakcie) — używane w analizie narastającej
        summary['net_salary_no_bonus'] = apply_deductions(summary['actual_salary'], deductions)['net']

        # Wynagrodzenie z dni już przepracowanych (do dziś włącznie) — bez przyszłych urlopów/świąt.
        # Tylko dla bieżącego okresu; reszta miesięcy go nie potrzebuje.
        earned_to_date = None
        if key == current_key:
            _today = local_today()
            past_views = [v for v in entry_views if v.date <= _today]
            earned_to_date = calculate_month_summary(
                past_views, hourly_rate, expected_hours, bonus,
                hours_per_day=hours_per_day,
                overtime_rate=overtime_rate,
                work_days=work_days,
                offday_rate=offday_rate,
                sick_pay_rate=sick_pay_percent,
            )['actual_salary']
            earned_to_date = apply_deductions(earned_to_date, deductions)['net']

        forecast = calculate_forecast(
            expected_hours,
            summary['overtime_hours'],
            hourly_rate,
            bonus,
            overtime_rate=overtime_rate,
            sick_adjustment=summary['sick_adjustment'],
        )
        _fc = apply_deductions(forecast, deductions)
        forecast = _fc['net']

        months_data.append({
            'year':          year,
            'month':         month,
            'month_name':    MONTH_NAMES.get(month, str(month)),
            'is_current':    key == current_key,
            'entries':       entry_views,
            'config':        config,
            'summary':       summary,
            'hourly_rate':   hourly_rate,
            'hourly_rate_display': round(hourly_rate, 2),
            'fixed_salary':  float(config.fixed_salary) if config and config.fixed_salary is not None else None,
            'working_days':  working_days,
            'forecast':      forecast,
            'forecast_deductions': _fc['total'],
            'earned_to_date': earned_to_date,
            'hours_per_day': hours_per_day,
            'sick_pay_percent': sick_pay_percent,
        })

    return months_data, current_key


def get_company_employees(company_id):
    return (
        User.query
        .filter_by(company_id=company_id, account_type='employee')
        .order_by(User.name)
        .all()
    )


def get_employee_month_stats(user_id):
    """
    Skrót bieżącego okresu rozliczeniowego pracownika do karty na liście:
    stawka godzinowa, prognoza wynagrodzenia (te same obliczenia co panel
    pracy) oraz przepracowane dni / dni robocze w okresie.
    """
    # Okres rozliczeniowy trwa ok. miesiąca — wystarczy zawęzić wpisy do
    # ostatnich ~2 miesięcy zamiast ładować całą historię każdego pracownika.
    months_data, current_key = build_months_data(
        user_id, date_from=date.today() - timedelta(days=62), inherit_config=True
    )
    current = next((m for m in months_data if m['is_current']), None)
    if current is None:
        return None
    return {
        'hourly_rate':  current['hourly_rate'],
        'forecast':     current['forecast'],
        'earned':       current['earned_to_date'],
        'worked_days':  current['summary']['work_days'],
        'working_days': current['working_days'],
    }


# Sekcje listy pracowników: (klucz, nagłówek, kolor kropki)
EMPLOYEE_GROUPS = [
    ('working', 'W pracy', '#16C72E'),
    ('break', 'Na przerwie', '#FA930D'),
    ('missing', 'Brak godziny zakończenia', '#E63946'),
    ('vacation', 'Na urlopie', '#0565FE'),
    ('sick', 'Na zwolnieniu lekarskim', '#E63946'),
    ('idle', 'Nieobecni', '#9ca3af'),
]

# Badge'y dnia, które wrzucają pracownika do sekcji „Na urlopie” (każdy rodzaj nieobecności
# poza zwolnieniem i świętem) oraz krótki opis rodzaju pod imieniem.
VACATION_BADGES = ('U', 'N', 'B', 'O', 'D', 'S')
LEAVE_TEXT = {
    'U': 'Wypoczynkowy', 'N': 'Na żądanie', 'B': 'Bezpłatny', 'O': 'Opiekuńczy',
    'D': 'Opieka nad dzieckiem', 'S': 'Siła wyższa', 'Z': 'Zwolnienie lekarskie',
}


def _login_from_name(name):
    """'Jan Kowalski' -> 'jan.kowalski' (małe litery, bez polskich znaków i spacji)."""
    import re, unicodedata
    s = (name or '').lower().replace('ł', 'l')
    s = unicodedata.normalize('NFD', s)
    s = ''.join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r'\s+', '.', s.strip())
    return re.sub(r'\.+', '.', re.sub(r'[^a-z0-9.-]', '', s))


def _today_break_entry_id(user_id):
    """Id dzisiejszego wpisu pracy, jeśli użytkownik jest teraz na przerwie (badge pracy robi się wtedy pomarańczowy)."""
    from wlogio_app.routes.welcome import get_today_entry, compute_status
    entry = get_today_entry(user_id)
    if entry is not None and compute_status(entry) == 'break':
        return entry.id
    return None


def _leave_end(user_id, entry_type, start, holidays_cache):
    """
    Ostatni dzień ciągłego urlopu/zwolnienia tego samego rodzaju, liczony od `start`.
    Weekendy i święta pomiędzy dniami nieobecności nie przerywają serii.
    """
    from datetime import timedelta
    from wlogio_app.holidays import holidays_for
    rows = (WorkEntry.query
            .filter(WorkEntry.user_id == user_id, WorkEntry.date > start,
                    WorkEntry.date <= start + timedelta(days=400))
            .all())
    types = {r.date: r.entry_type for r in rows}
    end, day = start, start
    for _ in range(400):
        day += timedelta(days=1)
        t = types.get(day)
        if t == entry_type:
            end = day
            continue
        if day.year not in holidays_cache:
            holidays_cache[day.year] = holidays_for(user_id, day.year)
        if t == 'holiday' or (t is None and (day.weekday() >= 5 or day in holidays_cache[day.year])):
            continue
        break
    return end


def _absent_since(user_id, today):
    """Data ostatniego dnia pracy pracownika (None = brak historii pracy)."""
    return (db.session.query(db.func.max(WorkEntry.date))
            .filter(WorkEntry.user_id == user_id, WorkEntry.entry_type == 'work',
                    WorkEntry.time_start.isnot(None), WorkEntry.date <= today).scalar())


def get_employee_work_flags(employee_ids):
    """
    Znaczniki do obramowania kart pracowników na liście:
    - missing_end: pracownik ma minione dni (data < dziś) z godziną rozpoczęcia
      pracy, ale bez godziny zakończenia (czerwone obramowanie),
    - in_work: pracownik jest teraz w pracy — status 'working' lub 'break'
      wg tej samej logiki co Terminal (zielone obramowanie karty),
    - status: 'working' | 'break' | 'idle' — kolor obramowania zdjęcia,
    - badge: aktualny badge pracownika (P/W/U/N/B/H/Z/O/S/D albo None) —
      liczony tą samą funkcją co w Terminalu,
    - break_minutes: suma przerw z dzisiejszego dnia w minutach (0 = brak przerwy),
    - group: sekcja listy — 'working' | 'break' | 'missing' | 'vacation' | 'sick' | 'idle'
      (praca/przerwa mają pierwszeństwo przed brakiem godziny zakończenia),
    - status_text: krótki opis pod imieniem (rodzaj nieobecności, „Brak aktywności” itd.).
    """
    if not employee_ids:
        return {}

    # Import lokalny — welcome.py to osobny moduł terminala.
    from wlogio_app.routes.welcome import (
        get_today_entry, compute_status, compute_badge, parse_open_breaks, now_minutes, to_min,
    )

    def _fmt_minutes(total):
        h, m = divmod(int(total), 60)
        return f'{h} h {m:02d} min' if h else f'{m} min'

    def _today_times(entry):
        """(początek, koniec, tekst przerwy, minuty przerwy) dzisiejszego wpisu pracy."""
        if entry is None or entry.entry_type != 'work':
            return '', '', '—', 0
        start = entry.time_start.strftime('%H:%M') if entry.time_start else ''
        end = entry.time_end.strftime('%H:%M') if entry.time_end else ''
        total, running = 0, False
        for bs, be in parse_open_breaks(entry.breaks):
            bs_m = to_min(bs)
            if be is None:
                running = True
                total += max(0, now_minutes() - bs_m)
            else:
                be_m = to_min(be)
                total += (be_m - bs_m) % (24 * 60)
        if not total and not running:
            return start, end, '—', 0
        return start, end, _fmt_minutes(total) + (' (trwa)' if running else ''), int(total)

    today = local_today()
    missing_end_ids = {
        row[0] for row in db.session.query(WorkEntry.user_id)
        .filter(
            WorkEntry.user_id.in_(employee_ids),
            WorkEntry.entry_type == 'work',
            WorkEntry.time_start.isnot(None),
            WorkEntry.time_end.is_(None),
            WorkEntry.date < today,
        )
        .distinct()
        .all()
    }

    flags = {}
    for uid in employee_ids:
        hol_cache = {}
        entry  = get_today_entry(uid)
        status = compute_status(entry)
        t_start, t_end, t_break, t_break_min = _today_times(entry)
        missing = uid in missing_end_ids
        badge = compute_badge(entry, status)
        # Podczas przerwy badge pracy zostaje (P/W) — lista rysuje go na pomarańczowo
        if status == 'break' and entry is not None and entry.entry_type == 'work':
            badge = 'P' if entry.is_remote else 'W'
        if status in ('working', 'break'):
            group = status
        elif missing:
            group = 'missing'
        elif badge in VACATION_BADGES:
            group = 'vacation'
        elif badge == 'Z':
            group = 'sick'
        else:
            group = 'idle'
        if status == 'working':
            text = f'W pracy od {t_start}' if t_start else 'W pracy'
        elif status == 'break':
            text = 'Na przerwie'
        elif missing:
            text = 'Brak zakończenia pracy'
        elif badge in LEAVE_TEXT and entry is not None:
            end = _leave_end(uid, entry.entry_type, entry.date, hol_cache)
            text = f"{LEAVE_TEXT[badge]} do {end.strftime('%d.%m.%Y')}"
        elif badge in BADGE_LABELS:
            text = BADGE_LABELS[badge]
        elif t_end:
            text = f'Zakończono o {t_end}'
        else:
            since = _absent_since(uid, today) if entry is None else None
            text = f"Nieobecny od {since.strftime('%d.%m.%Y')}" if since else 'Brak aktywności'
        flags[uid] = {
            'time_start':    t_start,
            'time_end':      t_end,
            'break_text':    t_break,
            'break_minutes': t_break_min,
            'missing_end':   missing,
            'in_work':       status in ('working', 'break'),
            'status':        status,
            'badge':         badge,
            'group':         group,
            'status_text':   text,
        }
    return flags


def get_last_employee_defaults(company_id):
    """
    Konfiguracja i bilans urlopowy ostatnio dodanego pracownika danej firmy
    — używane jako wartości domyślne przy dodawaniu kolejnego pracownika.
    """
    last_employee = (
        User.query
        .filter_by(company_id=company_id, account_type='employee')
        .order_by(User.id.desc())
        .first()
    )
    if not last_employee:
        return None, None

    last_config = (
        MonthConfig.query
        .filter_by(user_id=last_employee.id)
        .order_by(MonthConfig.billing_year.desc(), MonthConfig.billing_month.desc())
        .first()
    )
    last_balance = (
        VacationBalance.query
        .filter_by(user_id=last_employee.id)
        .order_by(VacationBalance.year.desc())
        .first()
    )
    return last_config, last_balance


@dashboard_bp.route('/')
@login_required
def index():
    if current_user.is_company:
        # ?list=1 — powrót z "Moje konto"/ustawień pracownika: zawsze lista pracowników
        if request.args.get('list'):
            clear_viewing_employee()
        target = get_effective_user()
        if target is None:
            employees = get_company_employees(current_user.id)
            stats = {e.id: get_employee_month_stats(e.id) for e in employees}
            flags = get_employee_work_flags([e.id for e in employees])
            return render_template('dashboard/employees.html', employees=employees,
                                   stats=stats, flags=flags, format_currency=format_currency,
                                   badge_icons=BADGE_ICONS, badge_colors=BADGE_COLORS,
                                   employee_count=len(employees),
                                   employee_limit=current_user.employee_limit,
                                   emp_groups=EMPLOYEE_GROUPS)
    else:
        target = current_user

    months_data, current_key = build_months_data(target.id)

    today = date.today()
    current_year = today.year
    pool    = vacation_pool(target.id, current_year, db.session)
    balance = pool['balance']
    used    = calculate_vacation_used(target.id, current_year, db.session)

    vacation_info = {
        'total':               pool['total'],
        'carry':               pool['carry'],
        'carry_expired':       pool['carry_expired'],
        'on_demand_total':     balance.on_demand_total,
        'remote_total':        balance.remote_total,
        'used_vacation':       used['used_vacation'],
        'used_on_demand':      used['used_on_demand'],
        'used_remote':         used['used_remote'],
        'remaining_vacation':  pool['remaining'],
        'remaining_on_demand': balance.on_demand_total - used['used_on_demand'],
        'remaining_remote':    balance.remote_total - used['used_remote'],
        'care_leave_total':       balance.care_leave_total,
        'force_majeure_total':    balance.force_majeure_total,
        'child_care_total':       balance.child_care_total,
        'used_care_leave':        used['used_care_leave'],
        'used_force_majeure':     used['used_force_majeure'],
        'used_child_care':        used['used_child_care'],
        'remaining_care_leave':    balance.care_leave_total - used['used_care_leave'],
        'remaining_force_majeure': balance.force_majeure_total - used['used_force_majeure'],
        'remaining_child_care':    balance.child_care_total - used['used_child_care'],
    }

    return render_template(
        'dashboard/index.html',
        months_data=months_data,
        current_key=current_key,
        vacation_info=vacation_info,
        hidden_types=target.hidden_types,
        balance=balance,
        format_hours=format_hours,
        format_currency=format_currency,
        MONTH_NAMES=MONTH_NAMES,
        viewing_employee=(target if current_user.is_company else None),
        employee_today=local_today(),
        hide_amounts=current_user.amounts_hidden,
        break_entry_id=_today_break_entry_id(target.id),
    )


@dashboard_bp.route('/employees/flags')
@login_required
def employees_flags():
    """
    JSON z aktualnymi znacznikami obramowań kart pracowników (czerwone/zielone)
    — odpytywany cyklicznie przez listę pracowników, żeby obramowania
    aktualizowały się bez przeładowania strony.
    """
    if not current_user.is_company:
        abort(403)
    employees = get_company_employees(current_user.id)
    flags = get_employee_work_flags([e.id for e in employees])
    response = jsonify({str(uid): f for uid, f in flags.items()})
    response.headers['Cache-Control'] = 'no-store'
    return response


def count_company_employees(company_id):
    return User.query.filter_by(company_id=company_id, account_type='employee').count()


@dashboard_bp.route('/employees/new', methods=['GET', 'POST'])
@login_required
def employee_new():
    if not current_user.is_company:
        abort(403)

    # Limit puli pracowników wg wielkości firmy (mała 10 / średnia 50 / duża 100)
    if count_company_employees(current_user.id) >= current_user.employee_limit:
        flash(f'Osiągnięto limit pracowników dla konta: {current_user.account_type_label} '
              f'({current_user.employee_limit}).', 'error')
        return redirect(url_for('dashboard.index', list=1))

    last_config, last_balance = get_last_employee_defaults(current_user.id)

    if request.method == 'POST':
        name  = request.form.get('name', '').strip()
        login = request.form.get('login', '').strip().lower()
        password  = request.form.get('password', '')
        password2 = request.form.get('password2', '')

        if not login and name:
            login = _login_from_name(name)      # imie.nazwisko
        if not name or not login or not password:
            flash('Imię i nazwisko, login i hasło są wymagane.', 'error')
            return redirect(url_for('dashboard.employee_new'))
        if len(name.split()) < 2:
            flash('Podaj imię i nazwisko pracownika (oba człony).', 'error')
            return redirect(url_for('dashboard.employee_new'))
        if password != password2:
            flash('Hasła nie są identyczne.', 'error')
            return redirect(url_for('dashboard.employee_new'))
        if len(password) < 6:
            flash('Hasło musi mieć minimum 6 znaków.', 'error')
            return redirect(url_for('dashboard.employee_new'))
        if User.query.filter_by(login=login).first():
            flash('Ten login jest już zajęty.', 'error')
            return redirect(url_for('dashboard.employee_new'))

        try:
            employee = User(
                name=name,
                login=login,
                account_type='employee',
                company_id=current_user.id,
            )
            employee.set_password(password)
            employee.generate_pin()
            db.session.add(employee)
            db.session.flush()  # żeby mieć employee.id

            today = date.today()
            start_day = max(1, min(int(request.form.get('billing_start_day', 1)), MAX_START_DAY))
            billing_year, billing_month = get_billing_period(today, start_day)

            hourly_rate = Decimal(request.form.get('hourly_rate', '0').replace(',', '.'))
            work_days_selected = request.form.getlist('work_days')
            work_days = ','.join(sorted(work_days_selected)) if work_days_selected else '0,1,2,3,4'
            hours_per_day = Decimal(request.form.get('hours_per_day', '8').replace(',', '.'))
            config = MonthConfig(
                user_id=employee.id,
                billing_year=billing_year,
                billing_month=billing_month,
                hourly_rate=hourly_rate,
                bonus=Decimal('0'),
                billing_start_day=start_day,
                round_minutes=int(request.form.get('round_minutes', 15)),
                overtime_rate=int(request.form.get('overtime_rate', 100)),
                work_days=work_days,
                offday_rate=int(request.form.get('offday_rate', 100)),
                hours_per_day=hours_per_day,
                paid_break_minutes=int(request.form.get('paid_break_minutes', 15)),
            )
            working_days = get_working_days_in_billing_period(
                billing_year, billing_month,
                start_day=config.billing_start_day,
                work_days=[int(d) for d in work_days.split(',')],
            )
            config.expected_hours = Decimal(str(float(hours_per_day) * working_days))
            db.session.add(config)

            balance = VacationBalance(
                user_id=employee.id,
                year=today.year,
                vacation_total=int(request.form.get('vacation_total', 26)),
                on_demand_total=int(request.form.get('on_demand_total', 4)),
                remote_total=int(request.form.get('remote_total', 0)),
                care_leave_total=int(request.form.get('care_leave_total', 5)),
                force_majeure_total=int(request.form.get('force_majeure_total', 2)),
                child_care_total=int(request.form.get('child_care_total', 2)),
            )
            db.session.add(balance)

            db.session.commit()
        except Exception as e:
            db.session.rollback()
            flash(f'Błąd: {e}', 'error')
            return redirect(url_for('dashboard.employee_new'))

        set_viewing_employee(employee.id)
        flash(f'Dodano pracownika: {employee.name}.', 'success')
        return redirect(url_for('dashboard.index'))

    work_days_set = set(str(d) for d in last_config.work_days_list()) if last_config else {'0', '1', '2', '3', '4'}

    return render_template(
        'dashboard/employee_form.html',
        last_config=last_config,
        last_balance=last_balance,
        work_days_set=work_days_set,
    )


@dashboard_bp.route('/employees/<int:employee_id>/select', methods=['POST'])
@login_required
def employee_select(employee_id):
    if not current_user.is_company:
        abort(403)
    employee = User.query.filter_by(
        id=employee_id, company_id=current_user.id, account_type='employee'
    ).first_or_404()
    set_viewing_employee(employee.id)
    return redirect(url_for('dashboard.index'))


@dashboard_bp.route('/employees/exit', methods=['POST'])
@login_required
def employee_exit():
    if not current_user.is_company:
        abort(403)
    clear_viewing_employee()
    return redirect(url_for('dashboard.index'))


@dashboard_bp.route('/employees/<int:employee_id>/delete', methods=['POST'])
@login_required
def employee_delete(employee_id):
    if not current_user.is_company:
        abort(403)
    employee = User.query.filter_by(
        id=employee_id, company_id=current_user.id, account_type='employee'
    ).first_or_404()

    # Dodatkowe potwierdzenie — usunięcie wymaga podania PIN-u pracownika.
    pin = request.form.get('pin', '')
    if not employee.pin or pin != employee.pin:
        flash('Nieprawidłowy PIN — pracownik nie został usunięty.', 'error')
        return redirect(url_for('dashboard.employee_profile', employee_id=employee.id))

    name = employee.name
    db.session.delete(employee)
    db.session.commit()
    clear_viewing_employee()

    flash(f'Usunięto pracownika: {name}.', 'success')
    return redirect(url_for('dashboard.index', list=1))


@dashboard_bp.route('/employees/<int:employee_id>/settings')
@login_required
def employee_settings(employee_id):
    """
    Ustawienia pracy konkretnego pracownika: bilans urlopowy oraz
    konfiguracje miesięcy (stawki, premie, dni robocze). Wybiera pracownika
    w sesji, bo podstrony edycji (bilans/miesiąc) korzystają z wybranego.
    """
    if not current_user.is_company:
        abort(403)
    employee = User.query.filter_by(
        id=employee_id, company_id=current_user.id, account_type='employee'
    ).first_or_404()
    set_viewing_employee(employee.id)

    from wlogio_app.routes.settings import MONTH_NAMES
    configs = (
        MonthConfig.query
        .filter_by(user_id=employee.id)
        .options(selectinload(MonthConfig.deductions))
        .order_by(MonthConfig.billing_year.desc(), MonthConfig.billing_month.desc())
        .all()
    )
    balance = get_or_create_vacation_balance(employee.id, db.session)
    vacation_total_now = effective_carry(balance, db.session) + balance.vacation_total - balance.carry_over
    _today = local_today()
    _cur = resolver_for_user(employee.id).key_for(_today)
    return render_template(
        'settings/index.html',
        configs=configs, balance=balance, vacation_total_now=vacation_total_now, MONTH_NAMES=MONTH_NAMES,
        current_year=_cur[0], current_month=_cur[1], today=_today,
        company_placeholder=False, settings_employee=employee,
        settings_home=url_for('dashboard.employee_settings', employee_id=employee.id),
    )


@dashboard_bp.route('/employees/<int:employee_id>/profile', methods=['GET', 'POST'])
@login_required
def employee_profile(employee_id):
    """
    Ustawienia konkretnego pracownika (zdjęcie, PIN, imię, hasło) — osobno
    od "Moje konto" w nawigacji, które dotyczy zawsze zalogowanego konta.
    """
    if not current_user.is_company:
        abort(403)
    employee = User.query.filter_by(
        id=employee_id, company_id=current_user.id, account_type='employee'
    ).first_or_404()

    if request.method == 'POST':
        from wlogio_app.routes.settings import apply_profile_action
        apply_profile_action(employee, is_self=False)
        return redirect(url_for('dashboard.employee_profile', employee_id=employee.id))

    return render_template(
        'settings/profile.html',
        profile_user=employee,
        is_self=False,
        back_url=url_for('dashboard.index', list=1),
    )
