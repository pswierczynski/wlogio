"""
month_service.py - tworzenie konfiguracji miesiąca rozliczeniowego.

Zasada: pierwszy miesiąc na koncie dostaje wartości domyślne (puste: stawka 0, bez potrąceń),
a każdy kolejny kopiuje ustawienia (łącznie z potrąceniami) z ostatniego wcześniejszego miesiąca.
Premia nie jest kopiowana (jest jednorazowa dla miesiąca).
"""
from decimal import Decimal

from wlogio_app import db
from wlogio_app.models import MonthConfig
from wlogio_app.calculator import (
    _get_config_value, get_working_days_in_billing_period_from_config, latest_config_before,
)


def get_or_create_month_config(user_id, billing_year, billing_month):
    config = MonthConfig.query.filter_by(
        user_id=user_id,
        billing_year=billing_year,
        billing_month=billing_month
    ).first()

    if not config:
        # Ustawienia kopiujemy z ostatniego wcześniejszego miesiąca (nie tylko bezpośrednio
        # poprzedniego); pierwszy miesiąc konta zaczyna z wartościami domyślnymi.
        prev_config = latest_config_before(user_id, billing_year, billing_month)

        # Pobierz ustawienia z poprzedniego miesiąca lub wartości domyślne
        billing_start_day  = _get_config_value(prev_config, 'billing_start_day',  1)
        round_minutes      = _get_config_value(prev_config, 'round_minutes',      15)
        overtime_rate      = _get_config_value(prev_config, 'overtime_rate',     100)
        work_days          = _get_config_value(prev_config, 'work_days',   '0,1,2,3,4')
        offday_rate        = _get_config_value(prev_config, 'offday_rate',       100)
        hours_per_day      = _get_config_value(prev_config, 'hours_per_day',    8.00)
        paid_break_minutes = _get_config_value(prev_config, 'paid_break_minutes', 15)

        working_days   = get_working_days_in_billing_period_from_config(
            billing_year, billing_month, prev_config
        )
        expected_hours = float(hours_per_day) * working_days

        config = MonthConfig(
            user_id=user_id,
            billing_year=billing_year,
            billing_month=billing_month,
            hourly_rate=(
                (Decimal(str(prev_config.fixed_salary)) / Decimal(str(expected_hours))).quantize(Decimal('0.01'))
                if prev_config and prev_config.fixed_salary is not None and expected_hours > 0
                else (prev_config.hourly_rate if prev_config else Decimal('0'))
            ),
            fixed_salary=prev_config.fixed_salary if prev_config else None,
            sick_pay_percent=prev_config.sick_pay_percent if prev_config else None,
            expected_hours=Decimal(str(expected_hours)),
            bonus=Decimal('0'),
            billing_start_day=billing_start_day,
            round_minutes=round_minutes,
            overtime_rate=overtime_rate,
            work_days=work_days,
            offday_rate=offday_rate,
            hours_per_day=Decimal(str(hours_per_day)),
            paid_break_minutes=paid_break_minutes,
        )
        config.copy_deductions_from(prev_config)
        db.session.add(config)
        db.session.commit()

    return config
