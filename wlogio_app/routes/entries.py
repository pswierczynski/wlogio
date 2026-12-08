from flask import Blueprint, render_template, redirect, url_for, flash, request, jsonify
from flask_login import login_required
from datetime import datetime, date, timedelta
from decimal import Decimal

from wlogio_app import db
from wlogio_app.holidays import seed_month_holidays, month_is_empty
from wlogio_app.month_service import get_or_create_month_config  # noqa: F401 (re-eksport)
from wlogio_app.models import WorkEntry, MonthConfig, TrashEntry, NOTE_MAX_LENGTH
from wlogio_app.routes.welcome import parse_open_breaks, format_breaks_with_open
from wlogio_app.scope import (
    employee_can_note,
    require_entry_user, local_today, employee_set_error, employee_can_delete,
    employee_can_add_any, entry_policy_type,
)
from flask_login import current_user
from wlogio_app.calculator import (
    calculate_hours, billing_key_for_date, latest_config_before, resolver_for_user,
    get_next_vacation_number, get_next_remote_number, VacationPlanner,
    get_or_create_vacation_balance, calculate_vacation_used, vacation_pool,
    parse_breaks, format_breaks,
    get_working_days_in_billing_period_from_config,
    _get_config_value,
    DEFAULT_ROUND_MINUTES, DEFAULT_PAID_BREAK_MINUTES,
    DEFAULT_BILLING_START_DAY,
)

entries_bp = Blueprint('entries', __name__)


def notes_too_long():
    """Komunikat błędu, jeśli notatka z formularza przekracza limit; None gdy OK."""
    n = len(request.form.get('notes', '').strip())
    if n > NOTE_MAX_LENGTH:
        return f'Notatka może mieć maksymalnie {NOTE_MAX_LENGTH} znaków (obecnie {n}).'
    return None

ENTRY_TYPES = {
    'work': 'Praca',
    'vacation': 'Urlop',
    'on_demand': 'Urlop na żądanie',
    'unpaid': 'Urlop bezpłatny',
    'holiday': 'Święto',
    'sick_leave': 'Zwolnienie lekarskie',
    'care_leave': 'Urlop opiekuńczy',
    'force_majeure': 'Siła wyższa',
    'child_care': 'Opieka nad dzieckiem',
}


def rekey_user_entries(user_id, commit=True):
    """
    Przypisuje wpisy konta do okresów rozliczeniowych wg aktualnych ustawień (pierwsze dni okresów).
    Wywoływane po zmianie pierwszego dnia okresu oraz przez skrypt migracyjny. Okres, do którego trafia
    wpis, dostaje konfigurację (kopiowaną z poprzedniego), jeśli jej jeszcze nie ma.
    Zwraca liczbę przeniesionych wpisów.
    """
    resolver = resolver_for_user(user_id)
    moved = 0
    for entry in WorkEntry.query.filter_by(user_id=user_id).order_by(WorkEntry.date).all():
        key = resolver.key_for(entry.date)
        if key != (entry.billing_year, entry.billing_month):
            get_or_create_month_config(user_id, key[0], key[1])
            entry.billing_year, entry.billing_month = key
            moved += 1
    if commit:
        db.session.commit()
    return moved


def get_working_days_in_range(user_id, date_from, date_to):
    """Dni, które zakres faktycznie obejmuje: robocze wg konfiguracji miesiąca rozliczeniowego
    danego dnia (domyślnie pon-pt), bez świąt ustawowo wolnych od pracy."""
    from wlogio_app.models import MonthConfig
    from wlogio_app.holidays import holidays_for
    from wlogio_app.calculator import latest_config_before

    holidays_by_year = {}
    work_days_by_key = {}
    days = []
    current = date_from
    while current <= date_to:
        key = billing_key_for_date(user_id, current)
        if key not in work_days_by_key:
            cfg = (MonthConfig.query.filter_by(user_id=user_id, billing_year=key[0], billing_month=key[1]).first()
                   or latest_config_before(user_id, key[0], key[1]))
            work_days_by_key[key] = cfg.work_days_list() if cfg else [0, 1, 2, 3, 4]
        if current.year not in holidays_by_year:
            holidays_by_year[current.year] = holidays_for(user_id, current.year)
        if current.weekday() in work_days_by_key[key] and current not in holidays_by_year[current.year]:
            days.append(current)
        current += timedelta(days=1)
    return days


# Maksymalna długość zakresu w dniach kalendarzowych (zwolnienie lekarskie bywa długie)
RANGE_MAX_DAYS = {'sick_leave': 366}
RANGE_MAX_DEFAULT = 93


def _range_too_long(range_type, date_from, date_to):
    limit = RANGE_MAX_DAYS.get(range_type, RANGE_MAX_DEFAULT)
    if (date_to - date_from).days + 1 > limit:
        return f'Zakres nie może przekraczać {limit} dni kalendarzowych.'
    return None


def vacation_choice(target_id, days, overflow):
    """Przydział dni urlopu do pul + informacja o wyborze 'bezpłatny / z puli kolejnego roku'.
    Wariantów 'pool'/'unpaid' nie liczy, gdy plan domyślny mieści się w puli roku początku."""
    planner = VacationPlanner(target_id, db.session)
    y0 = days[0].year
    pool_remaining = planner.remaining(y0)
    plan_default = planner.allocate(days)
    count_unpaid = lambda plan: sum(1 for _d, t, _p in plan if t == 'unpaid')
    needs_variants = count_unpaid(plan_default) > 0 or (days[-1].year > y0 and planner.remaining(y0) <= 0)
    info = {'pool_year': y0, 'pool_remaining': pool_remaining, 'choice': False, 'overflow': None,
            'borrowable_days': 0, 'overflow_year': None}
    plan = plan_default
    if needs_variants:
        plan_unpaid = VacationPlanner(target_id, db.session).allocate(days, overflow='unpaid')
        plan_pool = VacationPlanner(target_id, db.session).allocate(days, overflow='pool')
        borrowable = count_unpaid(plan_unpaid) - count_unpaid(plan_pool)
        if borrowable > 0:
            default_mode = 'pool' if count_unpaid(plan_default) == count_unpaid(plan_pool) else 'unpaid'
            mode = overflow if overflow in ('pool', 'unpaid') else default_mode
            plan = plan_pool if mode == 'pool' else plan_unpaid
            unpaid_dates = {d for d, t, _p in plan_unpaid if t == 'unpaid'}
            years = [(p or d.year) for d, t, p in plan_pool if t == 'vacation' and d in unpaid_dates]
            info.update(choice=True, overflow=mode, borrowable_days=borrowable,
                        overflow_year=years[0] if years else None, unpaid_dates=unpaid_dates)
    return plan, info


@entries_bp.route('/vacation-check', methods=['POST'])
@login_required
def vacation_check():
    """Podgląd dla pojedynczego dnia urlopu: pula roku daty i ewentualny wybór (JSON)."""
    target, resp = require_entry_user()
    if resp:
        return jsonify({'ok': False, 'error': 'Brak uprawnień.'}), 403
    data = request.get_json() or {}
    try:
        d = datetime.strptime(data.get('date', ''), '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'ok': False, 'error': 'Nieprawidłowy format daty.'}), 400
    plan, info = vacation_choice(target.id, [d], data.get('overflow'))
    info.pop('unpaid_dates', None)
    return jsonify({'ok': True, 'unpaid': plan[0][1] == 'unpaid', **info})


@entries_bp.route('/add', methods=['GET', 'POST'])
@login_required
def add():
    target, resp = require_entry_user()
    if resp:
        return resp

    is_employee = current_user.account_type == 'employee'
    today = local_today() if is_employee else date.today()

    if is_employee and not employee_can_add_any():
        flash('Firma zezwala na rejestrowanie czasu pracy wyłącznie w terminalu.', 'error')
        return redirect(url_for('dashboard.index'))

    if request.method == 'POST':
        entry_date_str = request.form.get('date', '')
        entry_type = request.form.get('entry_type', 'work')
        # Praca zdalna to osobny typ w formularzu; w bazie: entry_type 'work' + is_remote
        is_remote_type = entry_type == 'remote'

        if entry_type in target.hidden_types:
            flash('Ten rodzaj dnia jest wyłączony w ustawieniach.', 'error')
            return redirect(url_for('entries.add'))
        if is_remote_type:
            entry_type = 'work'

        err = notes_too_long()
        if err:
            flash(err, 'error')
            return redirect(url_for('entries.add'))

        try:
            entry_date = datetime.strptime(entry_date_str, '%Y-%m-%d').date()
        except ValueError:
            flash('Nieprawidłowy format daty.', 'error')
            return redirect(url_for('entries.add'))

        existing = WorkEntry.query.filter_by(
            user_id=target.id,
            date=entry_date
        ).first()
        if existing:
            flash(f'Wpis dla {entry_date.strftime("%d.%m.%Y")} już istnieje.', 'error')
            return redirect(url_for('entries.add'))

        if current_user.account_type == 'employee':
            err = employee_set_error(entry_date, 'remote' if is_remote_type else entry_type, None)
            if err:
                flash(err, 'error')
                return redirect(url_for('entries.add'))

        billing_year, billing_month = billing_key_for_date(target.id, entry_date)
        month_cfg = get_or_create_month_config(target.id, billing_year, billing_month)
        first_in_month = month_is_empty(target.id, billing_year, billing_month)

        pool_year = None
        if entry_type == 'vacation':
            # pula roku daty; po jej wyczerpaniu: bezpłatny albo zapożyczenie z puli kolejnego roku (wybór w formularzu)
            overflow = request.form.get('overflow')
            plan, _info = vacation_choice(target.id, [entry_date], overflow if overflow in ('pool', 'unpaid') else None)
            entry_type, pool_year = plan[0][1], plan[0][2]

        entry = WorkEntry(
            user_id=target.id,
            date=entry_date,
            billing_year=billing_year,
            billing_month=billing_month,
            entry_type=entry_type,
            pool_year=pool_year,
        )

        if entry_type == 'work':
            ok, msg = _fill_work_entry(entry, request.form)
            if not ok:
                flash(msg, 'error')
                return redirect(url_for('entries.add'))
            entry.is_remote = is_remote_type
            if entry.is_remote:
                entry.remote_trip_number = get_next_remote_number(
                    target.id, entry_date.year, db.session
                )
        elif entry_type == 'unpaid':
            entry.hours_worked = Decimal('0')
            entry.hours_billed = Decimal('0')
        else:
            entry.hours_worked = Decimal('8')
            entry.hours_billed = Decimal('8')

        entry.notes = request.form.get('notes', '').strip() or None

        db.session.add(entry)
        db.session.flush()
        if first_in_month:
            seed_month_holidays(target.id, billing_year, billing_month, month_cfg)
        if entry_type in ('vacation', 'on_demand'):
            renumber_vacations(target.id, entry_date.year)
        db.session.commit()

        flash(f'Dodano wpis dla {entry_date.strftime("%d.%m.%Y")}.', 'success')
        return redirect(url_for('dashboard.index'))

    next_vacation = get_next_vacation_number(target.id, today.year, db.session)
    next_remote = get_next_remote_number(target.id, today.year, db.session)

    remaining_vacation = vacation_pool(target.id, today.year, db.session)['remaining']

    return render_template('entries/form.html',
                           entry=None,
                           target_name=(target.name if current_user.is_company else None),
                           hidden_types=target.hidden_types | ({'holiday'} if is_employee else set()),
                           entry_types=ENTRY_TYPES,
                           today=today.strftime('%Y-%m-%d'),
                           next_vacation=next_vacation,
                           next_remote=next_remote,
                           remaining_vacation=max(0, remaining_vacation),
                           existing_breaks=[],
                           employee_mode=is_employee and current_user.entry_policy[0] != 'full',
                           employee_policy=current_user.entry_policy if is_employee else ('full', False),
                           employee_remote=current_user.remote_today_allowed if is_employee else False,
                           note_max=NOTE_MAX_LENGTH,
                           employee_today=local_today().strftime('%Y-%m-%d') if is_employee else '')


@entries_bp.route('/range-preview', methods=['POST'])
@login_required
def range_preview():
    """Zwraca podgląd zakresu dni (JSON)."""
    target, resp = require_entry_user()
    if resp:
        return jsonify({'ok': False, 'error': 'Brak uprawnień.'}), 403

    data = request.get_json()
    date_from_str = data.get('date_from', '')
    date_to_str   = data.get('date_to', '')
    range_type    = data.get('range_type', 'vacation')

    try:
        date_from = datetime.strptime(date_from_str, '%Y-%m-%d').date()
        date_to   = datetime.strptime(date_to_str,   '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'ok': False, 'error': 'Nieprawidłowy format daty.'}), 400

    if date_from > date_to:
        return jsonify({'ok': False, 'error': 'Data początkowa musi być wcześniejsza niż końcowa.'}), 400

    err = _range_too_long(range_type, date_from, date_to)
    if err:
        return jsonify({'ok': False, 'error': err}), 400

    working_days = get_working_days_in_range(target.id, date_from, date_to)

    if not working_days:
        return jsonify({'ok': False, 'error': 'Wybrany zakres nie zawiera dni roboczych (dni wolne od pracy i święta są pomijane).'}), 400

    # Święta ustawione ręcznie (wpis 'holiday', np. dzień wolny od pracodawcy) są pomijane, nie blokują zakresu
    existing = WorkEntry.query.filter(
        WorkEntry.user_id == target.id,
        WorkEntry.date >= date_from,
        WorkEntry.date <= date_to,
        WorkEntry.date.in_(working_days)
    ).all()
    manual_holidays = {e.date for e in existing if e.entry_type == 'holiday'}
    if manual_holidays:
        working_days = [d for d in working_days if d not in manual_holidays]
        existing = [e for e in existing if e.entry_type != 'holiday']

    if existing:
        collision_dates = ', '.join(e.date.strftime('%d.%m.%Y') for e in existing)
        return jsonify({
            'ok': False,
            'error': f'W wybranym zakresie istnieją już wpisy: {collision_dates}.'
        }), 400
    if not working_days:
        return jsonify({'ok': False, 'error': 'Wybrany zakres nie zawiera dni roboczych (dni wolne od pracy i święta są pomijane).'}), 400

    today = date.today()

    if range_type == 'vacation':
        plan, info = vacation_choice(target.id, working_days, data.get('overflow'))
        unpaid_dates = info.pop('unpaid_dates', set())
        unpaid_days = sum(1 for _d, t, _p in plan if t == 'unpaid')
        days_detail = [{'date': d.strftime('%d.%m.%Y'), 'type': t,
                        'from_pool_year': (p or d.year) if (info['choice'] and d in unpaid_dates and t == 'vacation') else None}
                       for d, t, p in plan]
        return jsonify({
            'ok': True,
            'total_days': len(plan),
            'vacation_days': len(plan) - unpaid_days,
            'unpaid_days': unpaid_days,
            **info,
            'skipped_days': (date_to - date_from).days + 1 - len(working_days),
            'days': days_detail,
        })

    elif range_type == 'sick_leave':
        # Zwolnienie lekarskie — wszystkie dni jako sick_leave
        days_detail = [
            {'date': d.strftime('%d.%m.%Y'), 'type': 'sick_leave'}
            for d in working_days
        ]
        return jsonify({
            'ok': True,
            'total_days': len(working_days),
            'vacation_days': 0,
            'unpaid_days': 0,
            'skipped_days': (date_to - date_from).days + 1 - len(working_days),
            'remaining_before': 0,
            'days': days_detail,
        })

    elif range_type == 'care_leave':
        # Urlop opiekuńczy — osobna pula, nie odlicza się od urlopu wypoczynkowego
        days_detail = [
            {'date': d.strftime('%d.%m.%Y'), 'type': 'care_leave'}
            for d in working_days
        ]
        return jsonify({
            'ok': True,
            'total_days': len(working_days),
            'vacation_days': 0,
            'unpaid_days': 0,
            'skipped_days': (date_to - date_from).days + 1 - len(working_days),
            'remaining_before': 0,
            'days': days_detail,
        })

    else:  # unpaid
        days_detail = [
            {'date': d.strftime('%d.%m.%Y'), 'type': 'unpaid'}
            for d in working_days
        ]
        return jsonify({
            'ok': True,
            'total_days': len(working_days),
            'vacation_days': 0,
            'unpaid_days': len(working_days),
            'skipped_days': (date_to - date_from).days + 1 - len(working_days),
            'remaining_before': 0,
            'days': days_detail,
        })


@entries_bp.route('/add-range', methods=['POST'])
@login_required
def add_range():
    """Zapisuje zakres dni do bazy."""
    target, resp = require_entry_user()
    if resp:
        return resp

    date_from_str = request.form.get('date_from', '')
    date_to_str   = request.form.get('date_to', '')
    range_type    = request.form.get('range_type', 'vacation')
    notes         = request.form.get('notes', '').strip() or None

    err = notes_too_long()
    if err:
        flash(err, 'error')
        return redirect(url_for('entries.add'))

    if range_type in target.hidden_types:
        flash('Ten rodzaj dnia jest wyłączony w ustawieniach.', 'error')
        return redirect(url_for('entries.add'))

    try:
        date_from = datetime.strptime(date_from_str, '%Y-%m-%d').date()
        date_to   = datetime.strptime(date_to_str,   '%Y-%m-%d').date()
    except ValueError:
        flash('Nieprawidłowy format daty.', 'error')
        return redirect(url_for('entries.add'))

    err = _range_too_long(range_type, date_from, date_to)
    if err:
        flash(err, 'error')
        return redirect(url_for('entries.add'))

    if date_from > date_to:
        flash('Data początkowa musi być wcześniejsza niż końcowa.', 'error')
        return redirect(url_for('entries.add'))

    working_days = get_working_days_in_range(target.id, date_from, date_to)

    if not working_days:
        flash('Wybrany zakres nie zawiera dni roboczych (dni wolne od pracy i święta są pomijane).', 'error')
        return redirect(url_for('entries.add'))

    # Święta ustawione ręcznie (wpis 'holiday', np. dzień wolny od pracodawcy) są pomijane, nie blokują zakresu
    existing = WorkEntry.query.filter(
        WorkEntry.user_id == target.id,
        WorkEntry.date >= date_from,
        WorkEntry.date <= date_to,
        WorkEntry.date.in_(working_days)
    ).all()
    manual_holidays = {e.date for e in existing if e.entry_type == 'holiday'}
    if manual_holidays:
        working_days = [d for d in working_days if d not in manual_holidays]
        existing = [e for e in existing if e.entry_type != 'holiday']

    if existing:
        collision_dates = ', '.join(e.date.strftime('%d.%m.%Y') for e in existing)
        flash(f'W wybranym zakresie istnieją już wpisy: {collision_dates}.', 'error')
        return redirect(url_for('entries.add'))
    if not working_days:
        flash('Wybrany zakres nie zawiera dni roboczych (dni wolne od pracy i święta są pomijane).', 'error')
        return redirect(url_for('entries.add'))

    if current_user.account_type == 'employee':
        for d in working_days:
            err = employee_set_error(d, 'vacation', None)
            if err:
                flash(err, 'error')
                return redirect(url_for('entries.add'))

    today = date.today()

    plan = {}
    if range_type == 'vacation':
        overflow = request.form.get('overflow')
        overflow = overflow if overflow in ('pool', 'unpaid') else None
        plan = {d: (t, p) for d, t, p in VacationPlanner(target.id, db.session).allocate(working_days, overflow=overflow)}

    added = 0
    new_months = {}   # miesiące rozliczeniowe, które przed tym zakresem były puste: (rok, mies) -> config
    for i, entry_date in enumerate(working_days):
        # Wyznacz typ wpisu
        pool_year = None
        if range_type == 'vacation':
            entry_type, pool_year = plan[entry_date]
        elif range_type == 'sick_leave':
            entry_type = 'sick_leave'
        elif range_type == 'care_leave':
            entry_type = 'care_leave'
        else:
            entry_type = 'unpaid'

        billing_year, billing_month = billing_key_for_date(target.id, entry_date)
        month_cfg = get_or_create_month_config(target.id, billing_year, billing_month)
        if (billing_year, billing_month) not in new_months and \
                month_is_empty(target.id, billing_year, billing_month):
            new_months[(billing_year, billing_month)] = month_cfg

        # sick_leave i vacation mają 8h, unpaid ma 0h
        if entry_type == 'unpaid':
            hours = Decimal('0')
        else:
            hours = Decimal('8')

        entry = WorkEntry(
            user_id=target.id,
            date=entry_date,
            billing_year=billing_year,
            billing_month=billing_month,
            entry_type=entry_type,
            hours_worked=hours,
            hours_billed=hours,
            notes=notes,
            pool_year=pool_year,
        )

        db.session.add(entry)
        db.session.flush()
        added += 1

    for (by, bm), cfg in new_months.items():
        seed_month_holidays(target.id, by, bm, cfg)

    db.session.flush()
    renumber_vacations(target.id, working_days[0].year)
    db.session.commit()
    flash(f'Dodano {added} dni ({date_from.strftime("%d.%m.%Y")} – {date_to.strftime("%d.%m.%Y")}).', 'success')
    return redirect(url_for('dashboard.index'))


def renumber_vacations(user_id, year=None):  # year = najwcześniejszy rok zmiany; wcześniejsze pule zostają nietknięte
    """Przelicza numery dni urlopowych (vacation + on_demand) dla wszystkich pul konta.
    Dni numerowane są po kolei w obrębie puli roku. Pierwsze dni roku, które zużywają przeniesiony
    zaległy urlop (do 30.09), kontynuują numerację poprzedniego roku — np. 26. dzień po 25 użytych.
    Przeliczane są tylko pule od roku year w górę (zmiana wpływa na przeniesienie do kolejnych lat);
    wcześniejsze lata zostają bez zmian. Bez year — wszystkie pule."""
    from datetime import date as _date
    from wlogio_app.calculator import _carry_into, pool_year_of
    db.session.flush()
    entries = (WorkEntry.query
               .filter(WorkEntry.user_id == user_id, WorkEntry.entry_type.in_(['vacation', 'on_demand']))
               .order_by(WorkEntry.date.asc()).all())
    pools = {}
    for e in entries:
        pools.setdefault(pool_year_of(e), []).append(e)
    for y in sorted(pools):
        if year and y < year:
            continue
        ents = pools[y]
        prev_used = len(pools.get(y - 1, []))
        carry = _carry_into(user_id, y, db.session) if prev_used else 0
        early = sum(1 for e in ents if e.date <= _date(y, 9, 30))
        m = min(carry, early)
        for i, e in enumerate(ents):
            e.vacation_day_number = prev_used + i + 1 if i < m else i - m + 1


@entries_bp.route('/edit/<int:entry_id>', methods=['GET', 'POST'])
@login_required
def edit(entry_id):
    target, resp = require_entry_user()
    if resp:
        return resp

    entry = WorkEntry.query.filter_by(
        id=entry_id, user_id=target.id
    ).first_or_404()

    is_employee = current_user.account_type == 'employee'
    if is_employee:
        _t = entry_policy_type(entry.entry_type, entry.is_remote)
        err = employee_set_error(entry.date, _t, _t)
        if err and employee_can_note(entry):
            # Pracownik bez prawa edycji dnia, ale z prawem do notatki (opcja firmy) —
            # zmienia wyłącznie notatkę bieżącego dnia.
            if request.method == 'POST':
                nerr = notes_too_long()
                if nerr:
                    flash(nerr, 'error')
                    return redirect(url_for('entries.edit', entry_id=entry_id))
                entry.notes = request.form.get('notes', '').strip() or None
                db.session.commit()
                flash('Zapisano notatkę.', 'success')
                return redirect(url_for('dashboard.index'))
            return render_template('entries/note_only.html', entry=entry, note_max=NOTE_MAX_LENGTH)
        if err:
            flash(err, 'error')
            return redirect(url_for('dashboard.index'))

    if request.method == 'POST':
        old_type   = entry.entry_type
        old_policy_type = entry_policy_type(entry.entry_type, entry.is_remote)
        entry_year = entry.date.year
        entry_type = request.form.get('entry_type', 'work')
        is_remote_type = entry_type == 'remote'      # praca zdalna = 'work' + is_remote
        new_policy_type = entry_type
        if is_remote_type:
            entry_type = 'work'

        err = notes_too_long()
        if err:
            flash(err, 'error')
            return redirect(url_for('entries.edit', entry_id=entry_id))

        if is_employee:
            err = employee_set_error(entry.date, new_policy_type, old_policy_type)
            if err:
                flash(err, 'error')
                return redirect(url_for('entries.edit', entry_id=entry_id))

        VACATION_TYPES = ('vacation', 'on_demand')
        was_vacation = old_type in VACATION_TYPES
        is_vacation  = entry_type in VACATION_TYPES

        entry.entry_type = entry_type

        if entry_type == 'work':
            ok, msg = _fill_work_entry(entry, request.form)
            if not ok:
                flash(msg, 'error')
                return redirect(url_for('entries.edit', entry_id=entry_id))
            entry.is_remote = is_remote_type
        elif entry_type == 'unpaid':
            entry.time_start = None
            entry.time_end = None
            entry.breaks = None
            entry.extra_break_minutes = 0
            entry.hours_worked = Decimal('0')
            entry.hours_billed = Decimal('0')
            entry.is_remote = False
            entry.vacation_day_number = None
        else:
            entry.time_start = None
            entry.time_end = None
            entry.breaks = None
            entry.extra_break_minutes = 0
            entry.hours_worked = Decimal('8')
            entry.hours_billed = Decimal('8')
            entry.is_remote = False
            if not is_vacation:
                entry.vacation_day_number = None

        entry.notes = request.form.get('notes', '').strip() or None

        if not is_vacation:
            entry.pool_year = None
        if was_vacation or is_vacation:
            db.session.flush()
            renumber_vacations(target.id, min(entry_year, entry.date.year))

        db.session.commit()

        flash(f'Zaktualizowano wpis dla {entry.date.strftime("%d.%m.%Y")}.', 'success')
        return redirect(url_for('dashboard.index'))

    existing_breaks = []
    if entry.breaks:
        # Z przerwą w toku (rozpoczętą w terminalu, jeszcze niezakończoną): "HH:MM-"
        for bs, be in parse_open_breaks(entry.breaks):
            existing_breaks.append({
                'start': bs.strftime('%H:%M'),
                'end': be.strftime('%H:%M') if be else '',
            })

    return render_template('entries/form.html',
                           entry=entry,
                           target_name=(target.name if current_user.is_company else None),
                           hidden_types=(target.hidden_types | ({'holiday'} if current_user.account_type == 'employee' else set())) - {entry.entry_type} - ({'remote'} if entry.is_remote else set()),
                           entry_types=ENTRY_TYPES,
                           today=entry.date.strftime('%Y-%m-%d'),
                           next_vacation=entry.vacation_day_number,
                           next_remote=entry.remote_trip_number,
                           remaining_vacation=0,
                           existing_breaks=existing_breaks,
                           employee_mode=is_employee and current_user.entry_policy[0] != 'full',
                           employee_policy=current_user.entry_policy if is_employee else ('full', False),
                           employee_remote=current_user.remote_today_allowed if is_employee else False,
                           note_max=NOTE_MAX_LENGTH,
                           employee_today=local_today().strftime('%Y-%m-%d') if is_employee else '')


def _remove_entry(entry, target):
    """
    Przenosi wpis do kosza (bez commita) i zwraca (rok_urlopu|None). Konfiguracja miesiąca
    NIE jest kasowana (trafia do kosza razem z dniem — patrz trash.drop_orphan_month_configs).
    Numeracja urlopów jest przeliczana przez wywołującego (raz na rok), żeby przy usuwaniu wielu dni nie powtarzać pracy.
    """
    billing_year  = entry.billing_year
    billing_month = entry.billing_month
    vacation_year = entry.date.year if entry.entry_type in ('vacation', 'on_demand') else None

    db.session.add(TrashEntry.from_entry(entry))
    db.session.delete(entry)
    db.session.flush()

    # Konfiguracja miesiąca zostaje — jest kasowana dopiero po trwałym usunięciu
    # z kosza ostatniego dnia tego miesiąca (routes/trash.py: drop_orphan_month_configs).
    return vacation_year


@entries_bp.route('/delete/<int:entry_id>', methods=['POST'])
@login_required
def delete(entry_id):
    target, resp = require_entry_user()
    if resp:
        return resp

    entry = WorkEntry.query.filter_by(
        id=entry_id, user_id=target.id
    ).first_or_404()

    if current_user.account_type == 'employee' and not employee_can_delete(entry):
        flash('Pracownik może usuwać tylko bieżący dzień lub dni urlopu/święta/zwolnienia.', 'error')
        return redirect(url_for('dashboard.index'))

    date_str = entry.date.strftime('%d.%m.%Y')
    vacation_year = _remove_entry(entry, target)
    if vacation_year:
        renumber_vacations(target.id, vacation_year)
    db.session.commit()

    flash(f'Dzień {date_str} przeniesiono do kosza.', 'success')
    return redirect(url_for('dashboard.index'))


@entries_bp.route('/delete-many', methods=['POST'])
@login_required
def delete_many():
    """Przenosi zaznaczone dni z panelu pracy do kosza (bez pytania o potwierdzenie)."""
    target, resp = require_entry_user()
    if resp:
        return resp

    ids = []
    for raw in request.form.getlist('entry_ids'):
        if raw.isdigit():
            ids.append(int(raw))
    entries = WorkEntry.query.filter(
        WorkEntry.user_id == target.id, WorkEntry.id.in_(ids)).all() if ids else []

    is_employee = current_user.account_type == 'employee'
    removed, skipped, years = 0, 0, set()
    for entry in entries:
        if is_employee and not employee_can_delete(entry):
            skipped += 1
            continue
        vy = _remove_entry(entry, target)
        if vy:
            years.add(vy)
        removed += 1
    for y in years:
        db.session.flush()
        renumber_vacations(target.id, y)
    db.session.commit()

    if removed:
        flash(f'Przeniesiono do kosza dni: {removed}.', 'success')
    if skipped:
        flash(f'Pominięto dni, których nie możesz usunąć: {skipped}.', 'error')
    return redirect(url_for('dashboard.index'))


def _fill_work_entry(entry, form):
    """
    Wypełnia pola czasowe wpisu z danych formularza, z obsługą wielu przerw.
    Zwraca (True, None) gdy OK, (False, komunikat) gdy błąd.
    """

    def parse_time(val):
        if not val or not val.strip():
            return None
        try:
            return datetime.strptime(val.strip(), '%H:%M').time()
        except ValueError:
            return None

    def to_min(t):
        if t is None:
            return None
        return t.hour * 60 + t.minute

    time_start = parse_time(form.get('time_start', ''))
    time_end   = parse_time(form.get('time_end', ''))

    if time_start is None:
        return False, 'Godzina przyjścia jest wymagana.'

    ts = to_min(time_start)

    if time_end is not None:
        te = to_min(time_end)
        if te < ts:
            te += 24 * 60
        if te == ts:
            return False, 'Godzina wyjścia musi być różna od godziny przyjścia.'
    else:
        te = None

    raw_breaks = []
    open_break = None
    i = 0
    while True:
        bs_key = f'break_start_{i}'
        be_key = f'break_end_{i}'
        if bs_key not in form and be_key not in form:
            break
        bs_val = form.get(bs_key, '')
        be_val = form.get(be_key, '')
        bs_t = parse_time(bs_val)
        be_t = parse_time(be_val)
        if bs_t is None and be_t is None:
            i += 1
            continue
        if bs_t is not None and be_t is None:
            # Przerwa w toku (rozpoczęta w terminalu) — dozwolona tylko jedna
            # i tylko dopóki wpis nie ma godziny wyjścia.
            if open_break is not None:
                return False, 'Tylko jedna przerwa może być w toku (bez godziny zakończenia).'
            if time_end is not None:
                return False, f'Przerwa #{i + 1} trwa — uzupełnij godzinę jej zakończenia lub usuń godzinę wyjścia.'
            open_break = bs_t
            i += 1
            continue
        if bs_t is None or be_t is None:
            return False, f'Przerwa #{i + 1} ma niekompletne godziny — uzupełnij obie wartości lub usuń wiersz.'
        raw_breaks.append((bs_t, be_t))
        i += 1

    normalized = []
    for idx, (bs_t, be_t) in enumerate(raw_breaks):
        bs_min = to_min(bs_t)
        be_min = to_min(be_t)

        if bs_min < ts:
            bs_min += 24 * 60
        if be_min <= (bs_min % (24 * 60)):
            be_min += 24 * 60
        elif bs_min >= 24 * 60 and be_min < ts:
            be_min += 24 * 60

        if be_min <= bs_min:
            return False, f'Przerwa #{idx + 1}: godzina końca musi być późniejsza niż godzina początku.'
        if bs_min < ts:
            return False, f'Przerwa #{idx + 1}: godzina rozpoczęcia musi być równa lub późniejsza niż godzina przyjścia.'
        if te is not None and be_min > te:
            return False, f'Przerwa #{idx + 1}: godzina końca nie może być późniejsza niż godzina wyjścia.'

        normalized.append((bs_min, be_min, bs_t, be_t))

    normalized.sort(key=lambda x: x[0])
    for idx in range(1, len(normalized)):
        prev_end = normalized[idx - 1][1]
        curr_start = normalized[idx][0]
        if curr_start < prev_end:
            return False, 'Przerwy nie mogą się nakładać. Sprawdź wprowadzone godziny.'

    sorted_breaks = [(bs_t, be_t) for (_, _, bs_t, be_t) in normalized]

    if open_break is not None:
        ob = to_min(open_break)
        if ob < ts:
            ob += 24 * 60
        if ob < ts or (normalized and ob < normalized[-1][1]):
            return False, 'Przerwa w toku musi zaczynać się po godzinie przyjścia i po zakończeniu wcześniejszych przerw.'

    entry.time_start = time_start
    entry.time_end = time_end
    if open_break is not None:
        # Przerwa w toku zapisywana jako "HH:MM-" (bez końca) — tak jak w terminalu.
        entry.breaks = format_breaks_with_open(sorted_breaks + [(open_break, None)])
    else:
        entry.breaks = format_breaks(sorted_breaks)

    if time_start and time_end:
        # Pobierz parametry z config miesiąca jeśli istnieje
        from wlogio_app.calculator import billing_key_for_date as _bkd
        billing_year, billing_month = _bkd(entry.user_id, entry.date) if entry.date and entry.user_id else (None, None)
        month_config = None
        if billing_year and entry.user_id:
            month_config = MonthConfig.query.filter_by(
                user_id=entry.user_id,
                billing_year=billing_year,
                billing_month=billing_month,
            ).first()

        round_minutes      = _get_config_value(month_config, 'round_minutes',      DEFAULT_ROUND_MINUTES)
        paid_break_minutes = _get_config_value(month_config, 'paid_break_minutes', DEFAULT_PAID_BREAK_MINUTES)

        calc = calculate_hours(time_start, time_end, sorted_breaks,
                               round_minutes=round_minutes,
                               paid_break_minutes=paid_break_minutes)
        entry.extra_break_minutes = calc['extra_break_minutes']
        entry.hours_worked = Decimal(str(calc['hours_worked']))
        entry.hours_billed = Decimal(str(calc['hours_billed']))
    else:
        entry.extra_break_minutes = 0
        entry.hours_worked = Decimal('0')
        entry.hours_billed = Decimal('0')

    return True, None
