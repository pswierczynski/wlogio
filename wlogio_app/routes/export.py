"""
export.py - Eksport danych panelu pracy do CSV / XLSX / PDF.

Eksportuje wyłącznie to, co użytkownik widzi w swoim panelu pracy — te same
obliczenia (godziny, wynagrodzenie, nadgodziny, stawka za dni poza roboczymi)
co dashboard, poprzez współdzieloną funkcję build_months_data().
"""
import csv
import io
import os
from datetime import date, timedelta

from flask import Blueprint, render_template, request, Response, flash, redirect, url_for, current_app, session
from flask_login import login_required, current_user

from wlogio_app.routes.dashboard import build_months_data
from wlogio_app.models import MonthConfig, User
from wlogio_app.calculator import (
    format_currency,
    _get_config_value,
    _parse_work_days,
    get_billing_period_dates,
    DEFAULT_OVERTIME_RATE,
    DEFAULT_OFFDAY_RATE,
    DEFAULT_SICK_PAY_RATE,
    DEFAULT_HOURS_PER_DAY,
    DEFAULT_BILLING_START_DAY,
    DEFAULT_BILLING_END_DAY,
)

export_bp = Blueprint('export', __name__)

TYPE_LABELS = {
    'work':          'Praca',
    'vacation':      'Urlop',
    'on_demand':     'Urlop na żądanie',
    'unpaid':        'Bezpłatny',
    'holiday':       'Święto',
    'sick_leave':    'Zwolnienie lekarskie',
    'care_leave':    'Urlop opiekuńczy',
    'force_majeure': 'Siła wyższa',
    'child_care':    'Opieka nad dzieckiem',
}

RANGE_LABELS = {
    'custom':         'Zakres własny',
    'current_year':   'Bieżący rok (do dziś)',
    'previous_year':  'Poprzedni rok',
    'previous_month': 'Poprzedni miesiąc',
    'all':            'Wszystko',
}


def entry_type_label(entry):
    label = TYPE_LABELS.get(entry.entry_type, entry.entry_type)
    if entry.entry_type in ('vacation', 'on_demand') and entry.vacation_day_number:
        label += f' ({entry.vacation_day_number})'
    if entry.is_remote:
        label += ' — zdalna'
    return label


def entry_break_minutes(entry):
    """Suma minut wszystkich przerw wpisu (parsowanie identyczne jak w panelu)."""
    if not entry.breaks:
        return 0
    total = 0
    for seg in entry.breaks.split(';'):
        seg = seg.strip()
        if seg and '-' in seg:
            parts = seg.split('-')
            if len(parts) == 2 and parts[0] and parts[1]:
                try:
                    sh, sm = map(int, parts[0].split(':'))
                    eh, em = map(int, parts[1].split(':'))
                    total += (eh * 60 + em) - (sh * 60 + sm)
                except ValueError:
                    continue
    return total


def entry_salary(entry, month):
    """
    Wynagrodzenie za pojedynczy dzień — dokładnie ta sama logika co w
    wierszu tabeli panelu pracy (dashboard/index.html): stawka za dni poza
    roboczymi dla weekendów/dni wolnych, stawka + nadgodziny dla dni roboczych.
    Zwraca None gdy nie da się policzyć (brak stawki, dzień bezpłatny, albo
    wpis w trakcie trwania — brak godziny zakończenia).
    """
    hourly_rate = month['hourly_rate']
    if not hourly_rate or hourly_rate <= 0 or entry.entry_type == 'unpaid':
        return None
    if entry.entry_type == 'work' and entry.time_start and not entry.time_end:
        return None

    config = month['config']
    hpd = float(_get_config_value(config, 'hours_per_day', DEFAULT_HOURS_PER_DAY))

    if entry.entry_type == 'work':
        ot_rate = _get_config_value(config, 'overtime_rate', DEFAULT_OVERTIME_RATE) / 100
        od_rate = _get_config_value(config, 'offday_rate', DEFAULT_OFFDAY_RATE) / 100
        work_days = _get_config_value(config, 'work_days', None)
        work_days_list = _parse_work_days(work_days) if work_days else [0, 1, 2, 3, 4]
        is_offday = entry.date.weekday() not in work_days_list

        billed = float(entry.hours_billed)
        if is_offday:
            return billed * hourly_rate * od_rate
        normal_h = min(billed, hpd)
        ot_h = max(0.0, billed - hpd)
        return normal_h * hourly_rate + ot_h * hourly_rate * ot_rate

    if entry.entry_type == 'sick_leave':
        sick_rate = float(_get_config_value(config, 'sick_pay_percent', DEFAULT_SICK_PAY_RATE)) / 100
        return float(entry.hours_billed) * hourly_rate * sick_rate

    return float(entry.hours_billed) * hourly_rate


def _billing_days_for(user_id, year, month):
    """
    Zwraca (start_day, end_day) skonfigurowane przez użytkownika dla danego
    miesiąca rozliczeniowego, albo wartości domyślne (23/22), jeśli dla tego
    miesiąca nie ma jeszcze zapisanej konfiguracji.
    """
    config = MonthConfig.query.filter_by(user_id=user_id, billing_year=year, billing_month=month).first()
    start_day = _get_config_value(config, 'billing_start_day', DEFAULT_BILLING_START_DAY)
    end_day   = _get_config_value(config, 'billing_end_day',   DEFAULT_BILLING_END_DAY)
    return start_day, end_day


def resolve_date_range(user_id, range_key, date_from_str, date_to_str):
    today = date.today()
    if range_key == 'current_year':
        # Początek roku = pierwszy dzień okresu rozliczeniowego stycznia wg
        # ustawień użytkownika dla tego miesiąca (domyślnie 23 grudnia
        # poprzedniego roku), nie kalendarzowy 1 stycznia.
        start_day, end_day = _billing_days_for(user_id, today.year, 1)
        start, _ = get_billing_period_dates(today.year, 1, start_day, end_day)
        return start, today
    if range_key == 'previous_year':
        y = today.year - 1
        start_day, end_day = _billing_days_for(user_id, y, 1)
        start, _ = get_billing_period_dates(y, 1, start_day, end_day)
        # Koniec roku = ostatni dzień okresu rozliczeniowego grudnia wg
        # ustawień użytkownika dla grudnia, żeby nie nachodzić na okres,
        # który już należy do stycznia następnego roku ("current_year").
        dec_start_day, dec_end_day = _billing_days_for(user_id, y, 12)
        _, end = get_billing_period_dates(y, 12, dec_start_day, dec_end_day)
        return start, end
    if range_key == 'previous_month':
        first_this = date(today.year, today.month, 1)
        last_prev = first_this - timedelta(days=1)
        first_prev = date(last_prev.year, last_prev.month, 1)
        return first_prev, last_prev
    if range_key == 'all':
        return None, None
    # custom
    d_from = date.fromisoformat(date_from_str) if date_from_str else None
    d_to = date.fromisoformat(date_to_str) if date_to_str else None
    return d_from, d_to


def hours_str(value):
    return f"{float(value):.2f}".replace('.', ',')


# ---------------------------------------------------------------- CSV ----

def generate_csv(months_data, hide_amounts=False):
    output = io.StringIO()
    output.write('\ufeff')  # BOM — poprawne polskie znaki przy otwieraniu w Excelu
    writer = csv.writer(output, delimiter=';')

    for month in months_data:
        writer.writerow([f"{month['month_name']} {month['year']}"])
        writer.writerow(['Data', 'Typ', 'Przyjście', 'Wyjście', 'Przerwa (min)', 'Godziny'] + ([] if hide_amounts else ['Wynagrodzenie']))

        for entry in month['entries']:
            salary = entry_salary(entry, month)
            bmin = entry_break_minutes(entry)
            writer.writerow([
                entry.date.strftime('%Y-%m-%d'),
                entry_type_label(entry),
                entry.time_start.strftime('%H:%M') if entry.time_start else '',
                entry.time_end.strftime('%H:%M') if entry.time_end else '',
                bmin if bmin else '',
                hours_str(entry.hours_billed) if entry.entry_type != 'unpaid' else '0',
            ] + ([] if hide_amounts else [format_currency(salary) if salary is not None else '']))

        s = month['summary']
        writer.writerow([])
        writer.writerow(['Podsumowanie miesiąca'])
        writer.writerow(['Przepracowane (h)', hours_str(s['total_hours'])])
        writer.writerow(['Wymagane (h)', f"{s['expected_hours']:.0f}"])
        writer.writerow(['Nadgodziny (h)', hours_str(s['overtime_hours'])])
        if not hide_amounts:
            writer.writerow(['Wynagrodzenie', format_currency(s['actual_salary'])])
            if s.get('bonus'):
                writer.writerow(['Premia', format_currency(s['bonus'])])
            if s.get('deductions_total'):
                writer.writerow(['Potrącenia', '-' + format_currency(s['deductions_total'])])
            writer.writerow(['Razem', format_currency(s['net_salary'])])
            writer.writerow(['Stawka', f"{month['hourly_rate_display']} PLN/h"])
        writer.writerow([])
        writer.writerow([])

    return output.getvalue().encode('utf-8')


# --------------------------------------------------------------- XLSX ----

def generate_xlsx(months_data, hide_amounts=False):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = 'Eksport wlogio'

    bold = Font(bold=True)
    month_font = Font(bold=True, size=13)
    header_fill = PatternFill(start_color='EEEEEE', end_color='EEEEEE', fill_type='solid')
    headers = ['Data', 'Typ', 'Przyjście', 'Wyjście', 'Przerwa (min)', 'Godziny']
    if not hide_amounts:
        headers.append('Wynagrodzenie')

    row = 1
    for month in months_data:
        ws.cell(row=row, column=1, value=f"{month['month_name']} {month['year']}").font = month_font
        row += 1

        for col, h in enumerate(headers, start=1):
            c = ws.cell(row=row, column=col, value=h)
            c.font = bold
            c.fill = header_fill
        row += 1

        for entry in month['entries']:
            salary = entry_salary(entry, month)
            bmin = entry_break_minutes(entry)
            ws.cell(row=row, column=1, value=entry.date.strftime('%Y-%m-%d'))
            ws.cell(row=row, column=2, value=entry_type_label(entry))
            ws.cell(row=row, column=3, value=entry.time_start.strftime('%H:%M') if entry.time_start else '')
            ws.cell(row=row, column=4, value=entry.time_end.strftime('%H:%M') if entry.time_end else '')
            bmin_cell = ws.cell(row=row, column=5, value=bmin if bmin else None)
            bmin_cell.alignment = Alignment(horizontal='left')
            hb_cell = ws.cell(
                row=row, column=6,
                value=round(float(entry.hours_billed), 2) if entry.entry_type != 'unpaid' else 0
            )
            hb_cell.alignment = Alignment(horizontal='left')
            if not hide_amounts:
                sal_cell = ws.cell(row=row, column=7, value=round(salary, 2) if salary is not None else None)
                sal_cell.alignment = Alignment(horizontal='left')
                if salary is not None:
                    sal_cell.number_format = '#,##0.00 "zł"'
            row += 1

        s = month['summary']
        row += 1
        ws.cell(row=row, column=1, value='Podsumowanie miesiąca').font = bold
        row += 1
        ws.cell(row=row, column=1, value='Przepracowane (h)')
        ws.cell(row=row, column=2, value=round(s['total_hours'], 2))
        row += 1
        ws.cell(row=row, column=1, value='Wymagane (h)')
        ws.cell(row=row, column=2, value=round(s['expected_hours'], 2))
        row += 1
        ws.cell(row=row, column=1, value='Nadgodziny (h)')
        ws.cell(row=row, column=2, value=round(s['overtime_hours'], 2))
        row += 1
        if not hide_amounts:
            ws.cell(row=row, column=1, value='Wynagrodzenie')
            ws.cell(row=row, column=2, value=round(s['actual_salary'], 2)).number_format = '#,##0.00 "zł"'
            row += 1
            if s.get('bonus'):
                ws.cell(row=row, column=1, value='Premia')
                ws.cell(row=row, column=2, value=round(s['bonus'], 2)).number_format = '#,##0.00 "zł"'
                row += 1
            if s.get('deductions_total'):
                ws.cell(row=row, column=1, value='Potrącenia')
                ws.cell(row=row, column=2, value=-round(s['deductions_total'], 2)).number_format = '#,##0.00 "zł"'
                row += 1
            ws.cell(row=row, column=1, value='Razem').font = bold
            razem_cell = ws.cell(row=row, column=2, value=round(s['net_salary'], 2))
            razem_cell.font = bold
            razem_cell.number_format = '#,##0.00 "zł"'
            row += 1
            ws.cell(row=row, column=1, value='Stawka')
            rate_cell = ws.cell(row=row, column=2, value=f"{month['hourly_rate_display']} PLN/h")
            rate_cell.alignment = Alignment(horizontal='right')
        row += 3

    widths = [22, 22, 11, 11, 13, 11] + ([] if hide_amounts else [16])
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------- PDF ----

def generate_pdf(months_data, user, hide_amounts=False):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    fonts_dir = os.path.join(current_app.static_folder, 'fonts')
    pdfmetrics.registerFont(TTFont('DejaVuSans', os.path.join(fonts_dir, 'DejaVuSans.ttf')))
    pdfmetrics.registerFont(TTFont('DejaVuSans-Bold', os.path.join(fonts_dir, 'DejaVuSans-Bold.ttf')))

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        topMargin=16 * mm, bottomMargin=16 * mm, leftMargin=14 * mm, rightMargin=14 * mm,
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle('TitlePL', parent=styles['Title'], fontName='DejaVuSans-Bold', fontSize=16)
    heading_style = ParagraphStyle('HeadingPL', parent=styles['Heading2'], fontName='DejaVuSans-Bold', fontSize=12)
    normal_style = ParagraphStyle('NormalPL', parent=styles['Normal'], fontName='DejaVuSans', fontSize=9, leading=13)

    elements = [
        Paragraph(f"Eksport czasu pracy — {user.name or user.login or user.email}", title_style),
        Spacer(1, 12),
    ]

    from reportlab.lib.units import mm as _mm
    # A4 (210mm) minus lewy/prawy margines dokumentu (14mm każdy) = 182mm
    # dostępnej szerokości — tabela wykorzystuje ją całą, zamiast być węższa.
    if hide_amounts:
        # bez kolumny wynagrodzenia — pozostałe rozciągnięte na te same 182mm
        DAY_TABLE_COL_WIDTHS = [24 * _mm, 66 * _mm, 22 * _mm, 22 * _mm, 22 * _mm, 26 * _mm]
    else:
        DAY_TABLE_COL_WIDTHS = [22 * _mm, 54 * _mm, 18 * _mm, 18 * _mm, 18 * _mm, 20 * _mm, 32 * _mm]

    headers = ['Data', 'Typ', 'Przyjście', 'Wyjście', 'Przerwa', 'Godziny'] + ([] if hide_amounts else ['Wynagrodzenie'])

    for month in months_data:
        elements.append(Paragraph(f"{month['month_name']} {month['year']}", heading_style))
        elements.append(Spacer(1, 4))

        data = [headers]
        for entry in month['entries']:
            salary = entry_salary(entry, month)
            bmin = entry_break_minutes(entry)
            data.append([
                entry.date.strftime('%d.%m.%Y'),
                entry_type_label(entry),
                entry.time_start.strftime('%H:%M') if entry.time_start else '—',
                entry.time_end.strftime('%H:%M') if entry.time_end else '—',
                f'{bmin}min' if bmin else '—',
                (hours_str(entry.hours_billed) + 'h') if entry.entry_type != 'unpaid' else '0h',
            ] + ([] if hide_amounts else [format_currency(salary) if salary is not None else '—']))

        table = Table(
            data, repeatRows=1,
            colWidths=DAY_TABLE_COL_WIDTHS,
        )
        table.setStyle(TableStyle([
            ('FONTNAME', (0, 0), (-1, 0), 'DejaVuSans-Bold'),
            ('FONTNAME', (0, 1), (-1, -1), 'DejaVuSans'),
            ('FONTSIZE', (0, 0), (-1, -1), 8),
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#E5E3DC')),
            ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#D1D5DB')),
            ('ALIGN', (5, 0), (-1, -1), 'RIGHT'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ]))
        elements.append(table)

        s = month['summary']
        summary_rows = [
            ['Przepracowane', f"{hours_str(s['total_hours'])}h"],
            ['Wymagane', f"{s['expected_hours']:.0f}h"],
            ['Nadgodziny', f"{hours_str(s['overtime_hours'])}h"],
        ]
        if not hide_amounts:
            summary_rows.append(['Wynagrodzenie', format_currency(s['actual_salary'])])
            if s.get('bonus'):
                summary_rows.append(['Premia', format_currency(s['bonus'])])
            if s.get('deductions_total'):
                summary_rows.append(['Potrącenia', '-' + format_currency(s['deductions_total'])])
            summary_rows.append(['Razem', format_currency(s['net_salary'])])
            summary_rows.append(['Stawka', f"{month['hourly_rate_display']} PLN/h"])
        # wiersz „Razem" (pogrubiony, z linią) tylko gdy kwoty są widoczne
        razem_row_index = next((i for i, r_ in enumerate(summary_rows) if r_[0] == 'Razem'), None)

        # Ta sama szerokość i lewa krawędź co tabela dni powyżej — dwie kolumny
        # sumujące się do tej samej wartości (suma DAY_TABLE_COL_WIDTHS).
        summary_col_widths = [sum(DAY_TABLE_COL_WIDTHS) - 70 * mm, 70 * mm]
        summary_table = Table(summary_rows, colWidths=summary_col_widths)
        summary_style = [
            ('FONTNAME', (0, 0), (0, -1), 'DejaVuSans'),
            ('FONTNAME', (1, 0), (1, -1), 'DejaVuSans-Bold'),
            ('FONTSIZE', (0, 0), (-1, -1), 8),
            ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LINEBELOW', (0, 0), (-1, -2), 0.3, colors.HexColor('#E5E3DC')),
        ]
        if razem_row_index is not None:
            summary_style += [
                ('LINEABOVE', (0, razem_row_index), (-1, razem_row_index), 0.6, colors.HexColor('#9CA3AF')),
                ('FONTNAME', (0, razem_row_index), (-1, razem_row_index), 'DejaVuSans-Bold'),
            ]
        summary_table.setStyle(TableStyle(summary_style))

        elements.append(Spacer(1, 6))
        elements.append(summary_table)
        elements.append(Spacer(1, 18))

    if len(months_data) == 0 or all(len(m['entries']) == 0 for m in months_data):
        elements.append(Paragraph("Brak wpisów w wybranym zakresie dat.", normal_style))

    doc.build(elements)
    return buf.getvalue()


# --------------------------------------------------------------- ROUTES ----

def _company_employees():
    """Pracownicy zalogowanego konta firmowego (posortowani po nazwie)."""
    return (
        User.query
        .filter_by(company_id=current_user.id, account_type='employee')
        .order_by(User.name, User.login)
        .all()
    )


@export_bp.route('/', methods=['GET'])
@login_required
def index():
    employees = _company_employees() if current_user.is_company else None
    selected_id = session.get('viewing_employee_id') if employees else None
    return render_template('export/index.html', employees=employees, selected_id=selected_id)


@export_bp.route('/', methods=['POST'])
@login_required
def generate():
    fmt = request.form.get('format', 'csv')
    range_key = request.form.get('range', 'current_year')
    date_from_str = request.form.get('date_from')
    date_to_str = request.form.get('date_to')

    if fmt not in ('csv', 'xlsx', 'pdf'):
        flash('Nieznany format eksportu.', 'error')
        return redirect(url_for('export.index'))

    # Konto firmowe samo nie ma wpisów — eksport dotyczy wybranego pracownika
    # (musi należeć do tej firmy). Pozostałe konta eksportują własne dane.
    if current_user.is_company:
        try:
            employee_id = int(request.form.get('employee_id', ''))
        except ValueError:
            employee_id = None
        target = None
        if employee_id:
            target = User.query.filter_by(
                id=employee_id, company_id=current_user.id, account_type='employee'
            ).first()
        if target is None:
            flash('Wybierz pracownika, którego dane chcesz wyeksportować.', 'error')
            return redirect(url_for('export.index'))
    else:
        target = current_user

    if range_key == 'custom' and (not date_from_str or not date_to_str):
        flash('Podaj obie daty zakresu (od — do).', 'error')
        return redirect(url_for('export.index'))

    date_from, date_to = resolve_date_range(target.id, range_key, date_from_str, date_to_str)

    if date_from and date_to and date_from > date_to:
        flash('Data "od" musi być wcześniejsza niż data "do".', 'error')
        return redirect(url_for('export.index'))

    months_data, _ = build_months_data(
        target.id, date_from=date_from, date_to=date_to, include_empty_current=False
    )

    filename_base = f"wlogio_eksport_{date.today().isoformat()}"

    # Firma ukryła kwoty przed pracownikami — eksport z konta pracownika bez kwot i stawek.
    hide_amounts = current_user.amounts_hidden

    if fmt == 'csv':
        content = generate_csv(months_data, hide_amounts)
        return Response(
            content, mimetype='text/csv; charset=utf-8',
            headers={'Content-Disposition': f'attachment; filename={filename_base}.csv'},
        )
    if fmt == 'xlsx':
        content = generate_xlsx(months_data, hide_amounts)
        return Response(
            content,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={'Content-Disposition': f'attachment; filename={filename_base}.xlsx'},
        )
    content = generate_pdf(months_data, target, hide_amounts)
    return Response(
        content, mimetype='application/pdf',
        headers={'Content-Disposition': f'attachment; filename={filename_base}.pdf'},
    )
