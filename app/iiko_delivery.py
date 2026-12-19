"""Resolve the restaurant's address contract and a single delivery line before create."""
from uuid import UUID

from . import db


SERVICE = 'Доставка для сайта'


def reserved(item):
    return ' '.join(str(item.get('name') or '').split()).casefold() == SERVICE.casefold()


def identifier(value):
    try:
        parsed = UUID(str(value))
    except ValueError:
        raise ValueError('Некорректный идентификатор позиции доставки в iiko') from None
    if not parsed.int:
        raise ValueError('Пустой идентификатор позиции доставки в iiko')
    return str(parsed)


def address_format(response, org):
    matches = [r for r in response.get('organizations') or []
               if str(r.get('id', '')).lower() == org.lower()]
    if len(matches) == 1 and matches[0].get('addressFormatType') in ('City', 'Legacy'):
        return matches[0]['addressFormatType']
    raise ValueError('iiko не подтвердила формат адреса организации. Проверьте доступ к настройкам организации.')


def from_menu(menu, cfg, fee):
    from .menu_import import price_organizations
    if menu.get('formatVersion') != 2 or str(menu.get('id')) != str(cfg['external_menu']):
        raise ValueError('Проверьте ID и версию внешнего меню для поиска доставки')
    matches = [it for group in menu.get('itemCategories') or [] for it in group.get('items') or []
               if reserved(it)]
    if not matches:
        raise ValueError(f'В iiko нет услуги доставки. Добавьте во внешнее меню позицию «{SERVICE}» с открытой ценой.')
    if len(matches) != 1:
        raise ValueError(f'Во внешнем меню несколько позиций «{SERVICE}». Оставьте одну или укажите UUID вручную.')
    item = matches[0]
    sizes = item.get('itemSizes') or []
    if (item.get('orderItemType', 'Product') != 'Product' or item.get('isMarked')
            or item.get('isDeleted') or len(sizes) != 1 or sizes[0].get('itemModifierGroups')):
        raise ValueError(f'Для «{SERVICE}» нужна простая позиция с одним вариантом без модификаторов.')
    size = sizes[0]
    if item.get('canSetOpenPrice') is not True:
        prices = [p.get('price') for p in size.get('prices') or []
                  if cfg['organization_id'].lower() in price_organizations(p)]
        if len(prices) != 1 or prices[0] is None or db.parse_money(prices[0]) != fee:
            raise ValueError(f'Цена «{SERVICE}» не совпадает с сайтом. Разрешите открытую цену в iiko.')
    return (identifier(item.get('itemId')), identifier(size['sizeId']) if size.get('sizeId') else '',
            f'позиция «{SERVICE}» во внешнем меню')


async def resolve(cfg, fee, call):
    org = cfg['organization_id']
    body = {'organizationIds': [org]}
    settings = await call('/api/1/organizations/settings', {**body, 'parameters': ['AddressFormatType']})
    fmt = address_format(settings, org)
    if not fee:
        return fmt, '', '', 'бесплатная доставка'
    rules = await call('/api/1/delivery_restrictions', body)
    if not isinstance(rules.get('deliveryRestrictions'), list):
        raise ValueError('iiko не вернула правила доставки. Повторите проверку перед отправкой.')
    matches = [r for r in rules['deliveryRestrictions']
               if str(r.get('organizationId', '')).lower() == org.lower()]
    if len(matches) > 1 or (not matches and rules.get('deliveryRestrictions')):
        raise ValueError('Не удалось однозначно определить правила доставки организации.')
    rule = matches[0] if matches else {}
    if rule.get('addDeliveryServiceCost'):
        raise ValueError('В iiko включено начисление доставки. Для тарифа с сайта отключите его, чтобы избежать двойной платы.')
    if cfg.get('delivery_product'):
        return fmt, identifier(cfg['delivery_product']), '', 'позиция из настроек сайта'
    default = rule.get('defaultDeliveryServiceProductId')
    if rule.get('useSameDeliveryServiceProduct') is not False and default and default != str(UUID(int=0)):
        return fmt, identifier(default), '', 'единая услуга из правил iiko'
    if not cfg.get('external_menu'):
        raise ValueError('Укажите внешнее меню для автоматического поиска доставки.')
    request = {**body, 'externalMenuId': cfg['external_menu'], 'version': 2}
    if cfg.get('price_category'):
        request['priceCategoryId'] = cfg['price_category']
    menu = await call('/api/2/menu/by_id', request)
    return (fmt, *from_menu(menu, cfg, fee))
