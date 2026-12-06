"""
calculator.py - logika obliczeń czasu pracy i wynagrodzenia

Parametry konfiguracji miesiąca (MonthConfig) wpływające na obliczenia:
- billing_start_day : pierwszy dzień okresu rozliczeniowego (default 1); koniec jest wyliczany (patrz periods.py)
- round_minutes     : zaokrąglenie godzin (1, 5, 10, 15, 30 — default 15)
- paid_break_minutes: płatna przerwa odliczana od sumy przerw (default 15)
- overtime_rate     : % stawki godzinowej za nadgodziny (default 100)
- work_days         : CSV dni tygodnia traktowanych jako robocze (default '0,1,2,3,4')
- offday_rate       : % stawki za pracę w dni poza roboczymi (default 100)
- hours_per_day     : norma godzinowa dnia roboczego (default 8)
"""

from datetime import datetime, date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from wlogio_app.periods import PeriodResolver, DEFAULT_START_DAY

BREAK_MINUTES = 15
ROUND_TO = Decimal('0.25')

DEFAULT_BILLING_START_DAY  = DEFAULT_START_DAY
DEFAULT_ROUND_MINUTES      = 15
DEFAULT_PAID_BREAK_MINUTES = 15
DEFAULT_OVERTIME_RATE      = 100
DEFAULT_WORK_DAYS          = [0, 1, 2, 3, 4]
DEFAULT_OFFDAY_RATE        = 100
DEFAULT_SICK_PAY_RATE      = 100
DEFAULT_HOURS_PER_DAY      = 8.0


def _round_to_minutes(hours_worked, round_minutes):
    if round_minutes <= 0:
        round_minutes = 15
    factor = 60 / round_minutes
    return round(hours_worked * factor) / factor


def _parse_work_days(work_days_val):
    if isinstance(work_days_val, list):
        return work_days_val
    if not work_days_val:
        return DEFAULT_WORK_DAYS[:]
    try:
        return [int(d.strip()) for d in str(work_days_val).split(',') if d.strip()]
    except ValueError:
        return DEFAULT_WORK_DAYS[:]


def _get_config_value(config, attr, default):
    if config is None:
        return default
    val = getattr(config, attr, None)
    if val is None:
        return default
    return val


def get_billing_period(entry_date, start_day=None):
    """
    Klucz (rok, miesiąc) okresu rozliczeniowego dla daty przy stałym pierwszym dniu okresu
    (bez konfiguracji konta). Dla konkretnego konta używaj billing_key_for_date(user_id, data),
    które uwzględnia ustawienia miesięcy i zmiany okresu w czasie.
    """
    default = DEFAULT_BILLING_START_DAY if start_day is None else start_day
    return PeriodResolver({}, default=default).key_for(entry_date)


def get_billing_period_dates(billing_year, billing_month, start_day=None):
    """Zakres dat (od, do) okresu przy stałym pierwszym dniu (dzień końcowy jest wyliczany)."""
    default = DEFAULT_BILLING_START_DAY if start_day is None else start_day
    r = PeriodResolver({}, default=default).range(billing_year, billing_month)
    return r


def resolver_for_user(user_id, overrides=None):
    """PeriodResolver zbudowany z pierwszych dni zapisanych w ustawieniach miesięcy konta.
    overrides: {(rok, miesiąc): pierwszy_dzień} — wartości jeszcze niezapisane (np. nowy miesiąc)."""
    from wlogio_app.models import MonthConfig
    rows = (MonthConfig.query.with_entities(
                MonthConfig.billing_year, MonthConfig.billing_month, MonthConfig.billing_start_day)
            .filter_by(user_id=user_id).all()) if user_id else []
    return PeriodResolver({(y, m): sd for y, m, sd in rows if sd}, overrides)


def billing_key_for_date(user_id, entry_date):
    """Okres rozliczeniowy (rok, miesiąc), do którego należy data wpisu danego konta."""
    return resolver_for_user(user_id).key_for(entry_date)


def get_billing_period_range(user_id, billing_year, billing_month, start_day=None):
    """Zakres dat (od, do) okresu konta; start_day nadpisuje wartość z ustawień (podgląd/nowy miesiąc)."""
    overrides = {(billing_year, billing_month): start_day} if start_day is not None else None
    return resolver_for_user(user_id, overrides).range(billing_year, billing_month)


def latest_config_before(user_id, billing_year, billing_month):
    """Ostatnia konfiguracja miesiąca wcześniejsza niż dany okres (źródło kopiowania ustawień)."""
    from wlogio_app.models import MonthConfig
    return (MonthConfig.query.filter_by(user_id=user_id)
            .filter((MonthConfig.billing_year < billing_year) |
                    ((MonthConfig.billing_year == billing_year) & (MonthConfig.billing_month < billing_month)))
            .order_by(MonthConfig.billing_year.desc(), MonthConfig.billing_month.desc())
            .first())


def _count_working_days(date_range, work_days):
    if not date_range:
        return 0
    work_days_list = _parse_work_days(work_days) if work_days is not None else DEFAULT_WORK_DAYS[:]
    date_from, date_to = date_range
    n, cur = 0, date_from
    while cur <= date_to:
        if cur.weekday() in work_days_list:
            n += 1
        cur += timedelta(days=1)
    return n


def get_working_days_in_billing_period(billing_year, billing_month, start_day=None,
                                        work_days=None, user_id=None):
    """Liczba dni roboczych okresu. Z user_id okres uwzględnia sąsiednie okresy konta."""
    if user_id:
        rng = get_billing_period_range(user_id, billing_year, billing_month, start_day)
    else:
        rng = get_billing_period_dates(billing_year, billing_month, start_day)
    return _count_working_days(rng, work_days)


def get_working_days_in_billing_period_from_config(billing_year, billing_month, config=None):
    start_day = _get_config_value(config, 'billing_start_day', DEFAULT_BILLING_START_DAY)
    work_days = _get_config_value(config, 'work_days',         None)
    user_id   = getattr(config, 'user_id', None)
    return get_working_days_in_billing_period(
        billing_year, billing_month, start_day, work_days, user_id=user_id
    )


def parse_breaks(breaks_str):
    if not breaks_str or not breaks_str.strip():
        return []
    result = []
    for segment in breaks_str.split(';'):
        segment = segment.strip()
        if not segment or '-' not in segment:
            continue
        try:
            start_str, end_str = segment.split('-', 1)
            start_t = datetime.strptime(start_str.strip(), '%H:%M').time()
            end_t   = datetime.strptime(end_str.strip(),   '%H:%M').time()
            result.append((start_t, end_t))
        except ValueError:
            continue
    return result


def format_breaks(breaks_list):
    if not breaks_list:
        return None
    segments = []
    for start_t, end_t in breaks_list:
        segments.append(f'{start_t.strftime("%H:%M")}-{end_t.strftime("%H:%M")}')
    return ';'.join(segments)


def _to_min(t):
    if t is None:
        return None
    return t.hour * 60 + t.minute


def calculate_hours(time_start, time_end, breaks=None,
                    round_minutes=None, paid_break_minutes=None):
    if round_minutes is None:
        round_minutes = DEFAULT_ROUND_MINUTES
    if paid_break_minutes is None:
        paid_break_minutes = DEFAULT_PAID_BREAK_MINUTES

    start_min = _to_min(time_start)
    end_min   = _to_min(time_end)
    if end_min < start_min:
        end_min += 24 * 60
    raw_minutes = end_min - start_min

    breaks = breaks or []
    total_break_minutes = 0
    for bs, be in breaks:
        bs_min = _to_min(bs)
        be_min = _to_min(be)
        if be_min < bs_min:
            be_min += 24 * 60
        total_break_minutes += max(0, be_min - bs_min)

    extra_break_minutes = max(0, total_break_minutes - paid_break_minutes)
    net_minutes  = raw_minutes - extra_break_minutes
    hours_worked = net_minutes / 60.0
    hours_billed = _round_to_minutes(hours_worked, round_minutes)

    return {
        'raw_minutes':         raw_minutes,
        'break_minutes':       total_break_minutes,
        'extra_break_minutes': extra_break_minutes,
        'net_minutes':         net_minutes,
        'hours_worked':        round(hours_worked, 4),
        'hours_billed':        hours_billed,
    }


def calculate_month_summary(entries, hourly_rate, expected_hours, bonus=0,
                             hours_per_day=None, overtime_rate=None,
                             work_days=None, offday_rate=None, sick_pay_rate=None):
    if sick_pay_rate is None:
        sick_pay_rate = DEFAULT_SICK_PAY_RATE
    if hours_per_day is None:
        hours_per_day = DEFAULT_HOURS_PER_DAY
    if overtime_rate is None:
        overtime_rate = DEFAULT_OVERTIME_RATE
    if offday_rate is None:
        offday_rate = DEFAULT_OFFDAY_RATE

    work_days_list = _parse_work_days(work_days) if work_days is not None \
                     else DEFAULT_WORK_DAYS[:]

    rate     = Decimal(str(hourly_rate))
    expected = Decimal(str(expected_hours)) if expected_hours else Decimal('0')
    hpd      = Decimal(str(hours_per_day))
    ot_rate  = Decimal(str(overtime_rate)) / Decimal('100')
    od_rate  = Decimal(str(offday_rate))   / Decimal('100')
    sick_rate = Decimal(str(sick_pay_rate)) / Decimal('100')
    sick_adjustment = Decimal('0')   # różnica względem 100% stawki (<= 0 gdy stawka < 100%)

    total_billed    = Decimal('0')
    overtime        = Decimal('0')
    actual_salary   = Decimal('0')
    work_days_count = 0
    vacation_days   = 0
    on_demand_days  = 0
    unpaid_days     = 0
    holiday_days    = 0
    sick_days       = 0
    remote_days     = 0
    care_leave_days    = 0
    force_majeure_days = 0
    child_care_days    = 0

    for entry in entries:
        # Dzień pracy rozpoczęty, ale bez godziny zakończenia — nie liczymy
        # godzin, nadgodzin, wynagrodzenia ani dni, dopóki nie ma końca.
        if entry.entry_type == 'work' and entry.time_start and not entry.time_end:
            continue

        billed = Decimal(str(entry.hours_billed))

        if entry.entry_type == 'unpaid':
            unpaid_days     += 1
            work_days_count += 1
            vacation_days   += 1
            continue

        total_billed += billed

        if entry.entry_type == 'work':
            work_days_count += 1
            is_offday = entry.date.weekday() not in work_days_list
            if is_offday:
                actual_salary += billed * rate * od_rate
            else:
                normal_h   = min(billed, hpd)
                overtime_h = max(Decimal('0'), billed - hpd)
                overtime  += (billed - hpd)
                actual_salary += normal_h * rate + overtime_h * rate * ot_rate
            if entry.is_remote:
                remote_days += 1
        elif entry.entry_type == 'vacation':
            vacation_days   += 1
            work_days_count += 1
            actual_salary   += billed * rate
        elif entry.entry_type == 'on_demand':
            on_demand_days  += 1
            vacation_days   += 1
            work_days_count += 1
            actual_salary   += billed * rate
        elif entry.entry_type == 'holiday':
            holiday_days    += 1
            work_days_count += 1
            actual_salary   += billed * rate
        elif entry.entry_type == 'sick_leave':
            sick_days       += 1
            work_days_count += 1
            actual_salary   += billed * rate * sick_rate
            sick_adjustment += billed * rate * (sick_rate - Decimal('1'))
        elif entry.entry_type == 'care_leave':
            care_leave_days += 1
            work_days_count += 1
            actual_salary   += billed * rate
        elif entry.entry_type == 'force_majeure':
            force_majeure_days += 1
            work_days_count    += 1
            actual_salary       += billed * rate
        elif entry.entry_type == 'child_care':
            child_care_days += 1
            work_days_count += 1
            actual_salary   += billed * rate

    total_with_bonus = actual_salary + Decimal(str(bonus or 0))

    return {
        'total_hours':      float(total_billed),
        'expected_hours':   float(expected),
        'overtime_hours':   float(overtime),
        'actual_salary':    float(actual_salary),
        'sick_adjustment':  float(sick_adjustment),
        'bonus':            float(bonus or 0),
        'total_with_bonus': float(total_with_bonus),
        'work_days':        work_days_count,
        'vacation_days':    vacation_days,
        'on_demand_days':   on_demand_days,
        'unpaid_days':      unpaid_days,
        'holiday_days':     holiday_days,
        'sick_days':        sick_days,
        'remote_days':      remote_days,
        'care_leave_days':    care_leave_days,
        'force_majeure_days': force_majeure_days,
        'child_care_days':    child_care_days,
    }


def apply_deductions(gross, deductions):
    """
    Potrącenia liczone kolejno, od góry listy. Potrącenie stałe odejmuje kwotę,
    procentowe — procent od kwoty pozostałej po potrąceniach położonych wyżej
    (późniejsze potrącenia nie wchodzą do jego podstawy). Kwota potrącenia nie może
    przekroczyć tego, co zostało, więc wynik nigdy nie jest ujemny.

    Przykład: 1000 zł, 10 zł, 15%, 20 zł -> 1000 - 10 = 990; 15% z 990 = 148,50;
    990 - 148,50 - 20 = 821,50.

    Zwraca {'net', 'total', 'steps': [{'name', 'kind', 'value', 'amount'}]} (floaty).
    """
    cent = Decimal('0.01')
    running = Decimal(str(gross or 0))
    steps = []
    for d in (deductions or []):
        kind = d['kind'] if isinstance(d, dict) else d.kind
        name = d['name'] if isinstance(d, dict) else d.name
        value = Decimal(str(d['value'] if isinstance(d, dict) else d.value or 0))
        if kind == 'percent':
            amount = (max(running, Decimal('0')) * value / Decimal('100')).quantize(cent, rounding=ROUND_HALF_UP)
        else:
            amount = value
        amount = min(max(amount, Decimal('0')), max(running, Decimal('0')))
        running -= amount
        steps.append({'name': name, 'kind': kind, 'value': float(value), 'amount': float(amount)})
    net = max(running, Decimal('0'))
    return {'net': float(net), 'total': sum(s['amount'] for s in steps), 'steps': steps}


def calculate_vacation_used(user_id, year, db_session):
    from wlogio_app.models import WorkEntry
    from sqlalchemy import extract, or_

    entries = db_session.query(WorkEntry).filter(
        WorkEntry.user_id == user_id,
        or_(extract('year', WorkEntry.date) == year, WorkEntry.pool_year == year),
        WorkEntry.entry_type.in_([
            'vacation', 'on_demand', 'work',
            'care_leave', 'force_majeure', 'child_care',
        ])
    ).all()
    # urlop wypoczynkowy liczy się wg roku puli (zapożyczenie), pozostałe rodzaje wg daty
    entries = [e for e in entries
               if (pool_year_of(e) if e.entry_type in ('vacation', 'on_demand') else e.date.year) == year]

    used_vacation  = sum(1 for e in entries if e.entry_type == 'vacation')
    used_on_demand = sum(1 for e in entries if e.entry_type == 'on_demand')
    used_remote    = sum(1 for e in entries if e.entry_type == 'work' and e.is_remote)

    # Osobne, roczne pule — nie pomniejszają puli urlopu wypoczynkowego
    used_care_leave    = sum(1 for e in entries if e.entry_type == 'care_leave')
    used_force_majeure = sum(1 for e in entries if e.entry_type == 'force_majeure')
    used_child_care    = sum(1 for e in entries if e.entry_type == 'child_care')

    return {
        'used_vacation':      used_vacation + used_on_demand,
        'used_on_demand':     used_on_demand,
        'used_remote':        used_remote,
        'used_care_leave':    used_care_leave,
        'used_force_majeure': used_force_majeure,
        'used_child_care':    used_child_care,
    }


def get_next_vacation_number(user_id, year, db_session):
    from wlogio_app.models import WorkEntry
    from sqlalchemy import extract

    count = db_session.query(WorkEntry).filter(
        WorkEntry.user_id == user_id,
        extract('year', WorkEntry.date) == year,
        WorkEntry.entry_type.in_(['vacation', 'on_demand'])
    ).count()
    return count + 1


def get_next_remote_number(user_id, year, db_session):
    from wlogio_app.models import WorkEntry
    from sqlalchemy import extract

    count = db_session.query(WorkEntry).filter(
        WorkEntry.user_id == user_id,
        extract('year', WorkEntry.date) == year,
        WorkEntry.entry_type == 'work',
        WorkEntry.is_remote == True
    ).count()
    return count + 1


VACATION_DEFAULTS = dict(vacation_total=26, on_demand_total=4, remote_total=24,
                         care_leave_total=5, force_majeure_total=2, child_care_total=2)
_LIMIT_FIELDS = ('on_demand_total', 'remote_total', 'care_leave_total',
                 'force_majeure_total', 'child_care_total')


def _year_has_entries(user_id, year, db_session):
    from wlogio_app.models import WorkEntry
    return db_session.query(WorkEntry.id).filter(
        WorkEntry.user_id == user_id,
        WorkEntry.date >= date(year, 1, 1), WorkEntry.date <= date(year, 12, 31)
    ).first() is not None


def pool_year_of(entry):
    """Rok puli urlopowej, z której pobrano dzień: pool_year (zapożyczenie) lub rok daty wpisu."""
    return entry.pool_year or entry.date.year


def _vacation_used_until(user_id, year, db_session, until=None):
    """Dni urlopu wypoczynkowego (wraz z 'na żądanie') pobrane z puli roku, opcjonalnie do daty włącznie."""
    from wlogio_app.models import WorkEntry
    from sqlalchemy import extract, or_
    rows = db_session.query(WorkEntry).filter(
        WorkEntry.user_id == user_id,
        WorkEntry.entry_type.in_(['vacation', 'on_demand']),
        or_(extract('year', WorkEntry.date) == year, WorkEntry.pool_year == year)).all()
    return sum(1 for e in rows if pool_year_of(e) == year and (until is None or e.date <= until))


def effective_carry(balance, db_session, today=None):
    """Przeniesienie, które nadal obowiązuje: po 30 września zostaje tylko część już wykorzystana."""
    today = today or date.today()
    cutoff = date(balance.year, 9, 30)
    if today <= cutoff or balance.carry_over <= 0:
        return balance.carry_over
    return min(balance.carry_over, _vacation_used_until(balance.user_id, balance.year, db_session, cutoff))


def _carry_into(user_id, year, db_session):
    """Zaległy urlop z roku year-1. Bez wiersza lub bez żadnych wpisów w tamtym roku — 0 (start od zera).
    Liczone z rocznego wymiaru poprzedniego roku (bez jego przeniesienia, które mogło wygasnąć) —
    zaległości nie kumulują się z roku na rok."""
    from wlogio_app.models import VacationBalance
    prev = db_session.query(VacationBalance).filter_by(user_id=user_id, year=year - 1).first()
    if not prev or not _year_has_entries(user_id, year - 1, db_session):
        return 0
    base_prev = prev.vacation_total - prev.carry_over
    used_prev = _vacation_used_until(user_id, year - 1, db_session)
    return max(0, base_prev + effective_carry(prev, db_session) - used_prev)


def get_or_create_vacation_balance(user_id, db_session, year=None):
    """Wiersz puli urlopowej na rok (domyślnie bieżący). Tworzy go z kopią wymiarów z ostatniego
    wcześniejszego roku; przeniesienie jest przeliczane przy każdym odczycie."""
    from wlogio_app.models import VacationBalance
    year = year or date.today().year
    carry = _carry_into(user_id, year, db_session)
    balance = db_session.query(VacationBalance).filter_by(user_id=user_id, year=year).first()

    if balance:
        if balance.carry_over != carry:
            balance.vacation_total = max(0, balance.vacation_total + carry - balance.carry_over)
            balance.carry_over = carry
            db_session.commit()
        return balance

    last = (db_session.query(VacationBalance)
            .filter(VacationBalance.user_id == user_id, VacationBalance.year < year)
            .order_by(VacationBalance.year.desc()).first())
    vals = dict(VACATION_DEFAULTS)
    if last:
        vals['vacation_total'] = max(0, last.vacation_total - last.carry_over)
        for f in _LIMIT_FIELDS:
            vals[f] = getattr(last, f)
    vals['vacation_total'] += carry
    balance = VacationBalance(user_id=user_id, year=year, carry_over=carry, **vals)
    db_session.add(balance)
    db_session.commit()
    return balance


class VacationPlanner:
    """Przydział dni zakresu do pul urlopowych bez zapisu do bazy.
    Uwzględnia, że dni dodane w roku N zmniejszają przeniesienie do N+1 (liczone tak jak _carry_into)."""

    def __init__(self, user_id, db_session):
        self.uid, self.db = user_id, db_session
        self.extra = []              # (data, rok puli) dni dodane w tej symulacji
        self._rows, self._used, self._used_sep, self._has, self._bases = {}, {}, {}, {}, {}

    def _row(self, year):
        from wlogio_app.models import VacationBalance
        if year not in self._rows:
            self._rows[year] = self.db.query(VacationBalance).filter_by(user_id=self.uid, year=year).first()
        return self._rows[year]

    def _base(self, year):
        if year not in self._bases:
            from wlogio_app.models import VacationBalance
            row = self._row(year)
            if row:
                self._bases[year] = row.vacation_total - row.carry_over
            else:
                last = (self.db.query(VacationBalance)
                        .filter(VacationBalance.user_id == self.uid, VacationBalance.year < year)
                        .order_by(VacationBalance.year.desc()).first())
                self._bases[year] = (max(0, last.vacation_total - last.carry_over) if last
                                     else VACATION_DEFAULTS['vacation_total'])
        return self._bases[year]

    def _used_now(self, year, sep=False):
        cache = self._used_sep if sep else self._used
        if year not in cache:
            cache[year] = _vacation_used_until(self.uid, year, self.db, date(year, 9, 30) if sep else None)
        return cache[year] + sum(1 for d, py in self.extra if py == year and (not sep or d <= date(year, 9, 30)))

    def _has_entries(self, year):
        if year not in self._has:
            self._has[year] = _year_has_entries(self.uid, year, self.db)
        return self._has[year] or any(d.year == year for d, _ in self.extra)

    def _carry(self, year, depth=0):
        prev = self._row(year - 1)
        if not prev or depth > 30 or not self._has_entries(year - 1):
            return 0
        return max(0, self._base(year - 1) + self._effective_carry(year - 1, depth + 1) - self._used_now(year - 1))

    def _effective_carry(self, year, depth=0):
        carry = self._carry(year, depth)
        if date.today() <= date(year, 9, 30):
            return carry
        return min(carry, self._used_now(year, sep=True))

    def remaining(self, year):
        return self._base(year) + self._effective_carry(year) - self._used_now(year)

    def allocate(self, days, overflow=None):
        """Lista (data, typ, rok_puli) dla kolejnych dni zakresu.
        Dzień pobiera z puli swojego roku. Brak limitu (nadmiar):
          overflow=None     — dzień z roku z wyczerpaną pulą jest 'unpaid'; dni późniejszych lat biorą z własnej puli,
          overflow='pool'   — dzień z roku z wyczerpaną pulą zapożycza z puli następnego roku,
          overflow='unpaid' — dni późniejszych lat, gdy pula roku początku zakresu jest już wyczerpana, też są 'unpaid'."""
        result = []
        y0 = days[0].year if days else None
        for d in days:
            if overflow == 'unpaid' and d.year > y0 and self.remaining(y0) <= 0:
                result.append((d, 'unpaid', None))
            elif self.remaining(d.year) > 0:
                self.extra.append((d, d.year)); result.append((d, 'vacation', None))
            elif overflow == 'pool' and self.remaining(d.year + 1) > 0:
                self.extra.append((d, d.year + 1)); result.append((d, 'vacation', d.year + 1))
            else:
                result.append((d, 'unpaid', None))
        return result


def vacation_pool(user_id, year, db_session):
    """Pula urlopu wypoczynkowego na rok: wymiar, przeniesienie (z wygaśnięciem po 30.09), wykorzystane, pozostałe."""
    balance = get_or_create_vacation_balance(user_id, db_session, year)
    carry = effective_carry(balance, db_session)
    base = balance.vacation_total - balance.carry_over
    used = _vacation_used_until(user_id, year, db_session)
    total = base + carry
    return {'balance': balance, 'base': base, 'carry': carry,
            'carry_expired': balance.carry_over - carry,
            'total': total, 'used': used, 'remaining': total - used}


def format_hours(hours):
    h = int(hours)
    m = round((float(hours) - h) * 60)
    return f'{h}h {m:02d}min'


def format_currency(amount):
    try:
        formatted = f'{float(amount):,.2f}'
        parts = formatted.split('.')
        integer_part = parts[0].replace(',', '\u00a0')
        return f'{integer_part},{parts[1]} zł'
    except Exception:
        return '0,00 zł'
