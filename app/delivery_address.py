"""Structured checkout addresses with a readable snapshot for existing order views."""
import re

FIELDS = {
    'city': ('Город', 100), 'street': ('Улица', 100), 'house': ('Дом', 10),
    'building': ('Корпус / строение', 10), 'flat': ('Квартира / офис', 10),
    'entrance': ('Подъезд', 10), 'floor': ('Этаж', 10), 'doorphone': ('Домофон', 10),
}
REQUIRED = ('city', 'street', 'house')


def normalize(parts):
    if not isinstance(parts, dict):
        raise ValueError('Заполните адрес доставки')
    result = {}
    for key, (label, limit) in FIELDS.items():
        value = parts.get(key, '')
        if not isinstance(value, str):
            raise ValueError(f'Проверьте поле «{label}»')
        value = ' '.join(value.split())
        if key in REQUIRED and not value:
            raise ValueError(f'Заполните поле «{label}»')
        if len(value) > limit:
            raise ValueError(f'Поле «{label}»: не более {limit} символов')
        result[key] = value
    if len(line1(result)) > 250 or len(full(result)) > 400:
        raise ValueError('Сократите адрес доставки')
    return result


def line1(parts):
    result = [parts['city'], parts['street'], 'д. ' + parts['house']]
    if parts.get('building'):
        result.append('корп. / стр. ' + parts['building'])
    return ', '.join(result)


def full(parts):
    result = [line1(parts)]
    for key, label in (('flat', 'кв. / офис'), ('entrance', 'подъезд'),
                       ('floor', 'этаж'), ('doorphone', 'домофон')):
        if parts.get(key):
            result.append(label + ' ' + parts[key])
    return ', '.join(result)


def for_iiko(parts, address_format='City'):
    parts = normalize(parts)
    extra = {k: parts[k] for k in ('flat', 'entrance', 'floor', 'doorphone') if parts[k]}
    if address_format == 'City':
        return {'type': 'city', 'line1': line1(parts), **extra}
    if address_format != 'Legacy':
        raise ValueError('Неизвестный формат адреса iiko')
    if parts['building']:
        extra['building'] = parts['building']
    return {'type': 'legacy', 'street': {'city': parts['city'], 'name': parts['street']},
            'house': parts['house'], **extra}


def legacy_from_text(text):
    """Only parse the comma-separated format requested by the chat bots."""
    fields = [v.strip() for v in text.split(',')]
    error = 'Для Legacy укажите город, улицу и дом через запятую. Проверьте адрес заказа вручную.'
    if len(fields) < 3 or not all(fields[:3]):
        raise ValueError(error)
    city, street, house, *details = fields
    house = re.sub(r'^(?:дом|д)\.?\s*(?=\d)', '', house, flags=re.I)
    if not re.fullmatch(r'\d[\w/-]*', house):
        raise ValueError(error)
    parts = dict(city=city, street=street, house=house)
    labels = {'flat': r'квартира|кв|офис', 'building': r'корпус|корп|стр|строение',
              'floor': 'этаж|эт', 'entrance': 'подъезд|под', 'doorphone': 'домофон'}
    for i, detail in enumerate(details):
        for key, pattern in labels.items():
            match = re.fullmatch(rf'(?:{pattern})\.?\s*[:№]?\s*([^\s,]+)', detail, re.I)
            if match:
                value = match[1]
                break
        else:
            if i >= 3 or not detail.isdigit():
                raise ValueError(error)
            key, value = ('flat', 'entrance', 'floor')[i], detail
        if key in parts:
            raise ValueError(error)
        parts[key] = value
    return for_iiko(parts, 'Legacy')
