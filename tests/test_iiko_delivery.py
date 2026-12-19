import asyncio
import uuid

import pytest

from app import db, integrations as api, iiko_delivery, menu_import
from app.delivery_address import legacy_from_text
from app.vault import set_config
from test_admin import login
from test_store import draft, session


ORG, ITEM, FEE = [str(uuid.uuid4()) for _ in range(3)]
CFG = dict(enabled=True, organization_id=ORG, terminal_group=str(uuid.uuid4()),
           api_key='key', app_id=str(uuid.uuid4()), client_secret='secret', external_menu='100464')


def menu():
    item = dict(name='Доставка для сайта', itemId=FEE, canSetOpenPrice=True, itemSizes=[{}])
    return dict(id=100464, formatVersion=2, itemCategories=[dict(name='Услуги', items=[item])])


@pytest.mark.parametrize('fmt', ['Legacy', 'City'])
def test_automatic_delivery(client, monkeypatch, fmt):
    set_config('iiko', dict(CFG, city_format=fmt != 'City'))
    with db.connect(True) as c:
        c.execute('UPDATE products SET iiko_id=? WHERE id=1', (ITEM,))
        c.execute("UPDATE settings SET value='20050' WHERE key='delivery_fee'")
        c.execute("UPDATE settings SET value='0' WHERE key='free_delivery_from'")
    headers = session(client)
    data = draft(client, headers)
    q = client.post('/api/quote', headers=headers, json={'method': 'delivery'}).json()
    parts = dict(city='Казань', street='Фучика', house='14В', flat='219', building='2')
    assert client.post('/api/checkout', headers=headers, json={
        **data, **q, 'method': 'delivery', 'address_parts': parts}).status_code == 200
    db.set_status(1, 'accepted')
    created = []

    async def token(cfg, client):
        return 'test'

    async def call(cfg, path, body, token=None):
        assert token == 'test'
        if path.endswith('/settings'):
            return {'organizations': [{'id': ORG, 'addressFormatType': fmt}]}
        if path.endswith('/delivery_restrictions'):
            return {'deliveryRestrictions': [{'organizationId': ORG, 'addDeliveryServiceCost': False}]}
        if path == '/api/2/menu/by_id':
            return menu()
        if path.endswith('/create'):
            created.append(body['order'])
            return {}
        assert path.endswith('/deliveries/by_id')
        return {'orders': [{'id': body['orderIds'][0], 'creationStatus': 'Success', 'order': {'sum': 1}}]}

    monkeypatch.setattr(api, 'iiko_token', token)
    monkeypatch.setattr(api, 'iiko_call', call)
    page = client.post('/admin/integrations/iiko/check-delivery', data={'csrf': login(client)})
    assert 'Заказ не создавался' in page.text and not created
    asyncio.run(api.process_iiko(1))
    asyncio.run(api.process_iiko(1))
    assert len(created) == 1
    order = created[0]
    assert order['items'][-1] == dict(type='Product', productId=FEE, amount=1, price=200.5)
    address = order['deliveryPoint']['address']
    assert address['type'] == fmt.lower() and address['flat'] == '219'
    if fmt == 'Legacy':
        assert address['street'] == dict(city='Казань', name='Фучика')
        assert address['house'] == '14В' and address['building'] == '2'
    else:
        assert 'Фучика' in address['line1']
    with db.connect() as c:
        job = c.execute('SELECT * FROM iiko_jobs').fetchone()
        assert job['state'] == 'sent' and 'Проверьте чек' in job['error']


def test_reserved_service():
    data = menu()
    assert not menu_import.normalize_menu(data, CFG, allow_empty=True)['rows']
    items = data['itemCategories'][0]['items']
    items[0].update(canSetOpenPrice=False, itemSizes=[{'prices':[{'organizationId':ORG,'price':300}]}])
    assert iiko_delivery.from_menu(data, CFG, 30000)[0] == FEE
    with pytest.raises(ValueError):
        iiko_delivery.from_menu(data, CFG, 20000)
    for duplicate in ([items[0], items[0]], []):
        items[:] = duplicate
        with pytest.raises(ValueError):
            iiko_delivery.from_menu(data, CFG, 30000)


def test_legacy_chat():
    assert legacy_from_text('Казань, Фучика, д. 5, квартира 10')['flat'] == '10'
    with pytest.raises(ValueError):
        legacy_from_text('У памятника')


def test_rules_and_free_delivery():
    rule = dict(organizationId=ORG, defaultDeliveryServiceProductId=FEE, addDeliveryServiceCost=False)
    calls = []

    async def read(path, body):
        calls.append(path)
        if path.endswith('/settings'):
            return {'organizations': [{'id': ORG, 'addressFormatType': 'City'}]}
        assert path.endswith('/delivery_restrictions')
        return {'deliveryRestrictions': [rule]}

    assert asyncio.run(iiko_delivery.resolve(CFG, 0, read))[1] == ''
    assert len(calls) == 1
    assert asyncio.run(iiko_delivery.resolve(CFG, 20000, read))[1] == FEE
    rule['addDeliveryServiceCost'] = True
    with pytest.raises(ValueError, match='двойной'):
        asyncio.run(iiko_delivery.resolve(CFG, 20000, read))
