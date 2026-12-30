"""One-off storefront announcement and order pause in Kazan local time."""
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

MOSCOW = timezone(timedelta(hours=3))
MONTHS = 'января февраля марта апреля мая июня июля августа сентября октября ноября декабря'.split()
DEFAULTS = {
    'strip_enabled': '1', 'strip_title': 'Новогодний график работы',
    'strip_text': '{график}', 'strip_color': '#992a22', 'strip_link': '',
    'strip_start': '2026-12-30T00:00', 'strip_end': '2027-01-02T00:00',
    'strip_snow': '1', 'pause_enabled': '1',
    'pause_start': '2026-12-31T18:00', 'pause_end': '2027-01-01T12:00',
}


def now():
    return datetime.now(MOSCOW)


def day(value):
    return f'{int(value[8:10])} {MONTHS[int(value[5:7])-1]}'


def schedule_text(s):
    start, end = s['pause_start'], s['pause_end']
    if not start or not end:
        return ''
    if start[:10] == end[:10]:
        return f'{day(start)} перерыв с {start[11:]} до {end[11:]}'
    return f'{day(start)} работаем до {start[11:]} · {day(end)} открываемся в {end[11:]}'


def apply(settings):
    s = {**DEFAULTS, **settings}
    current = now()
    stamp = current.strftime('%Y-%m-%dT%H:%M')

    def active(key):
        start, end = s[key+'_start'], s[key+'_end']
        return s[key+'_enabled'] == '1' and start <= stamp and (not end or stamp < end)

    s['manual_open'] = s['orders_open']
    s['paused'] = active('pause')
    s['strip_visible'] = active('strip')
    s['strip_message'] = s['strip_text'].replace('{график}', schedule_text(s))
    s['display_hours'] = s['hours']
    s['pause_message'] = ''
    start, end = s['pause_start'], s['pause_end']
    if s['paused']:
        s['orders_open'] = '0'
        s['pause_message'] = f'Приём заказов приостановлен до {day(end)}, {end[11:]} (мск).'
        s['display_hours'] = f'Перерыв до {day(end)}, {end[11:]}'
    elif s['pause_enabled'] == '1' and stamp < start and stamp[:10] == start[:10]:
        s['display_hours'] = 'Сегодня до ' + start[11:]
    elif s['pause_enabled'] == '1' and stamp >= end and stamp[:10] == end[:10]:
        s['display_hours'] = 'Сегодня с ' + end[11:]
    future = [s[k+'_'+part] for k in ('pause','strip') if s[k+'_enabled'] == '1'
              for part in ('start','end') if s[k+'_'+part] > stamp]
    s['next_change'] = 0
    if future:
        boundary = datetime.fromisoformat(min(future)).replace(tzinfo=MOSCOW)
        s['next_change'] = max(1, int((boundary - current).total_seconds()) + 1)
    return s


def validate(form):
    values = {}
    for key in DEFAULTS:
        if key.endswith('_enabled') or key == 'strip_snow':
            values[key] = '1' if form.get(key) == 'on' else '0'
        else:
            values[key] = str(form.get(key, '')).strip()
    if len(values['strip_title']) > 80 or len(values['strip_text']) > 350:
        raise ValueError('Сократите заголовок до 80 символов и текст до 350.')
    if values['strip_enabled'] == '1' and not (values['strip_title'] or values['strip_text']):
        raise ValueError('Введите текст или заголовок плашки.')
    if not re.fullmatch(r'#[0-9a-fA-F]{6}', values['strip_color']):
        raise ValueError('Выберите цвет плашки.')
    link = values['strip_link']
    if link:
        try:
            u = urlsplit(link)
            valid = (link.startswith(('#','/')) and not link.startswith('//')) or (
                u.scheme == 'https' and u.hostname and not u.username and not u.password and u.port != 0)
        except ValueError:
            valid = False
        if not valid or len(link) > 512 or re.search(r'[\s\\\x00-\x1f\x7f]', link):
            raise ValueError('Укажите HTTPS-ссылку, путь с / или раздел с #.')
    for key, label in (('strip', 'плашки'), ('pause', 'перерыва')):
        start, end = values[key+'_start'], values[key+'_end']
        for value in (start, end):
            if value:
                try:
                    if datetime.strptime(value, '%Y-%m-%dT%H:%M').isoformat(timespec='minutes') != value:
                        raise ValueError
                except ValueError:
                    raise ValueError(f'Проверьте дату и время {label}.') from None
        if start and end and end <= start:
            raise ValueError(f'Окончание {label} должно быть позже начала.')
    if (values['pause_enabled']=='1' or '{график}' in values['strip_text']) and not (
            values['pause_start'] and values['pause_end']):
        raise ValueError('Для перерыва и подстановки {график} нужны обе даты перерыва.')
    return values


def foreground(color):
    rgb = [int(color[i:i+2], 16)/255 for i in (1,3,5)]
    linear = [v/12.92 if v <= .04045 else ((v+.055)/1.055)**2.4 for v in rgb]
    return '#000000' if sum(v*w for v,w in zip(linear, (.2126,.7152,.0722))) > .179 else '#ffffff'
