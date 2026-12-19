"""Durable integration jobs. No external API is called inside an order transaction."""
import asyncio
import hashlib
import hmac
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import PlainTextResponse

from . import db
from .vault import get_config, seal, unseal
from .bank_connection import BankError, diagnostic, provider_error, tls_context

log = logging.getLogger(__name__)
BANK_API = 'https://securepay.tinkoff.ru/v2/'
BANK_PAYMENT_HOSTS = frozenset(('securepay.tinkoff.ru', 'securepay.tbank.ru',
    'securepayments.tinkoff.ru', 'securepayments.tbank.ru', 'pay.tbank.ru', 'pay.tbank-online.com'))
IIKO_API = 'https://api-ru.iiko.services'
TAXES = ('none', 'vat0', 'vat5', 'vat7', 'vat10', 'vat22', 'vat105', 'vat107', 'vat110', 'vat122')
TAXATIONS = ('osn', 'usn_income', 'usn_income_outcome', 'esn', 'patent')


def uuid_field(value):
    if not value:
        return ''
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise ValueError('Идентификатор iiko должен быть UUID')


def payment_enabled():
    cfg = get_config('tbank')
    return bool(cfg.get('enabled') and cfg.get('terminal') and cfg.get('password') and
                cfg.get('public_url') and cfg.get('fiscal_ready') and db.settings()['currency'] in ('₽', 'RUB', 'руб.'))


def bank_token(data, password):
    scalar = {k: v for k, v in data.items() if k != 'Token' and not isinstance(v, (dict, list)) and v is not None}
    scalar['Password'] = password
    def stringify(v):
        return str(v).lower() if isinstance(v, bool) else str(v)
    return hashlib.sha256(''.join(stringify(scalar[k]) for k in sorted(scalar)).encode()).hexdigest()


async def bank_call(cfg, method, data):
    body = {'TerminalKey': cfg['terminal'], **data}
    body['Token'] = bank_token(body, cfg['password'])
    try:
        async with httpx.AsyncClient(timeout=15, verify=tls_context(), trust_env=False, follow_redirects=False) as client:
            response = await client.post(BANK_API + method, json=body)
            response.raise_for_status()
            try:
                result = response.json()
            except ValueError:
                raise BankError(f'Т-Банк: {method} — ответ не в формате JSON.') from None
            if not isinstance(result,dict):
                raise BankError(f'Т-Банк: {method} — некорректный формат ответа.')
    except Exception as exc:
        raise BankError(diagnostic(exc)) from exc
    if result.get('Success') is not True:
        # Never log/echo provider responses: they can contain credentials and personal data.
        raise provider_error(method,result)
    return result


def create_payment(c, oid):
    cfg = get_config('tbank', c)
    order = c.execute('SELECT * FROM orders WHERE id=?', (oid,)).fetchone()
    items = c.execute('SELECT * FROM order_items WHERE order_id=?', (oid,)).fetchall()
    receipt_items = [{'Name': p['name'][:128], 'Price': p['price'], 'Quantity': p['quantity'],
                      'Amount': p['price']*p['quantity'], 'Tax': cfg['tax'], 'PaymentMethod': 'full_prepayment',
                      'PaymentObject': 'commodity', 'MeasurementUnit': 'шт'} for p in items]
    if order['delivery']:
        receipt_items.append({'Name': 'Доставка', 'Price': order['delivery'], 'Quantity': 1, 'Amount': order['delivery'],
                              'Tax': cfg['delivery_tax'], 'PaymentMethod': 'full_prepayment', 'PaymentObject': 'service', 'MeasurementUnit': 'шт'})
    receipt = {'FfdVersion': '1.2', 'Phone': order['phone'], 'Taxation': cfg['taxation'], 'Items': receipt_items}
    c.execute('INSERT INTO payments(order_id,bank_order,credentials,receipt,expires) VALUES (?,?,?,?,?)',
              (oid, 'web-' + uuid.uuid4().hex, seal(cfg), json.dumps(receipt, ensure_ascii=False), time.time()+1800))


def payment_row(oid):
    with db.connect() as c:
        row = c.execute('SELECT p.*,o.total,o.public_token,o.payment_status,o.status order_status FROM payments p JOIN orders o ON o.id=p.order_id WHERE order_id=?', (oid,)).fetchone()
    return dict(row) if row else None


def apply_payment(row, result):
    cfg = unseal(row['credentials'])
    if (str(result.get('TerminalKey')) != cfg['terminal'] or str(result.get('PaymentId')) != row['payment_id'] or
            type(result.get('Amount')) is not int or result['Amount'] != row['total']):
        raise ValueError('Данные платежа не совпали с заказом. Нужна проверка администратора.')
    if result.get('OrderId') is not None and str(result['OrderId']) != row['bank_order']:
        raise ValueError('Номер заказа в банке не совпал')
    status = result.get('Status', '')
    mapped = {'CONFIRMED': 'paid', 'REFUNDED': 'refunded', 'PARTIAL_REFUNDED': 'partial_refund',
              'REJECTED': 'failed', 'CANCELED': 'failed', 'DEADLINE_EXPIRED': 'failed', 'REVERSED': 'failed'}.get(status)
    with db.connect(True) as c:
        current = c.execute('SELECT payment_status FROM orders WHERE id=?', (row['order_id'],)).fetchone()[0]
        # A late AUTHORIZED/CONFIRMED notification cannot undo a refund or a settled payment.
        if mapped and not (current in ('refunded', 'partial_refund') and mapped == 'paid') and not (current == 'paid' and mapped == 'failed'):
            c.execute('UPDATE orders SET payment_status=? WHERE id=?', (mapped, row['order_id']))
            if mapped == 'paid':
                from .store import notify_order
                notify_order(c, row['order_id'])
                if current != 'paid':
                    from .customer_accounts import new_order
                    new_order(c, row['order_id'])
                    db.auto_accept(c, row['order_id'])
        c.execute('UPDATE payments SET state=?,error=?,next_try=? WHERE order_id=?',
                  (status or 'pending', '', time.time()+60, row['order_id']))


async def process_payment(oid, *, initialize_only=False):
    row = payment_row(oid)
    if initialize_only and (row['payment_id'] or row['state'] != 'new'):
        return
    cfg = unseal(row['credentials'])
    if not row['payment_id']:
        if row['state'] == 'new':
            # Commit BEFORE calling Init. An ambiguous response is recovered via CheckOrder,
            # never by automatically creating another charge.
            with db.connect(True) as c:
                claimed = c.execute("UPDATE payments SET state='initializing',attempts=attempts+1,next_try=? WHERE order_id=? AND state='new'", (time.time()+60, oid)).rowcount
            if not claimed:
                return
            origin = cfg['public_url'].rstrip('/')
            try:
                result = await bank_call(cfg, 'Init', {'Amount': row['total'], 'OrderId': row['bank_order'],
                'Description': f'Заказ №{oid}', 'PayType': 'O', 'Receipt': json.loads(row['receipt']),
                'DATA': {'OperationInitiatorType':'0'},
                'NotificationURL': origin+'/api/payments/tbank/webhook',
                'SuccessURL': origin+'/order/'+row['public_token'], 'FailURL': origin+'/order/'+row['public_token'],
                'RedirectDueDate': datetime.fromtimestamp(row['expires'], timezone.utc).isoformat(timespec='seconds')})
            except Exception as exc:
                with db.connect(True) as c:
                    c.execute('UPDATE payments SET init_error=? WHERE order_id=?',(diagnostic(exc),oid))
                raise
            url = result.get('PaymentURL', '')
            parsed = urlparse(url)
            if (parsed.scheme != 'https' or parsed.hostname not in BANK_PAYMENT_HOSTS or
                    parsed.username is not None or parsed.password is not None or parsed.port not in (None,443)):
                raise ValueError('Банк вернул неизвестный адрес оплаты; нужна проверка')
            if result.get('Amount') != row['total'] or str(result.get('OrderId')) != row['bank_order'] or not result.get('PaymentId'):
                raise ValueError('Банк вернул несовпадающие параметры заказа')
            with db.connect(True) as c:
                c.execute('UPDATE payments SET payment_id=?,url=?,state=?,next_try=?,error=? WHERE order_id=?',
                          (str(result['PaymentId']),url,'NEW',time.time()+15,'',oid))
            return
        result = await bank_call(cfg, 'CheckOrder', {'OrderId': row['bank_order']})
        payments = result.get('Payments', [])
        if len(payments) != 1:
            raise ValueError('Создание платежа не подтверждено. Проверьте заказ в кабинете банка; повторного списания не будет.')
        with db.connect(True) as c:
            c.execute('UPDATE payments SET payment_id=? WHERE order_id=?', (str(payments[0]['PaymentId']), oid))
        row = payment_row(oid)
    result = await bank_call(cfg, 'GetState', {'PaymentId': row['payment_id']})
    apply_payment(row, result)


def payment_tracking(order, payment, subscribed=False):
    pending = order['payment_method']=='tbank' and order['payment_status']=='pending' and order['status']!='cancelled'
    expired = bool(payment and payment['expires']<=time.time())
    return {'status':order['status'], 'payment_status':order['payment_status'],
            'payment_state':payment['state'] if payment else '',
            'payment_ready':bool(pending and payment and payment['url'] and not expired),
            'payment_error':bool(payment and (payment['error'] or
                (not payment['url'] and payment['state'] not in ('new','initializing')))), 'payment_expired':expired,
            'subscribed':subscribed}


async def bank_webhook(request: Request):
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError()
        with db.connect() as c:
            found = c.execute('SELECT order_id FROM payments WHERE bank_order=?', (str(data.get('OrderId', '')),)).fetchone()
        if not found:
            raise ValueError()
        row = payment_row(found['order_id'])
        cfg = unseal(row['credentials'])
        if not hmac.compare_digest(str(data.get('Token', '')).encode(), bank_token(data, cfg['password']).encode()):
            raise ValueError()
        if str(data.get('TerminalKey')) != cfg['terminal']:
            raise ValueError()
        # A signed callback wakes reconciliation. Only GetState changes financial state.
        with db.connect(True) as c:
            c.execute('UPDATE payments SET next_try=0,attempts=0 WHERE order_id=?', (row['order_id'],))
        return PlainTextResponse('OK')
    except (ValueError, TypeError):
        raise HTTPException(400, 'Invalid notification')


async def iiko_token(cfg, client):
    response = await client.post(IIKO_API+'/api/v2/access_token', json={
        'apiKey': cfg['api_key'], 'appId': cfg['app_id'], 'clientSecret': cfg['client_secret']})
    response.raise_for_status()
    token = response.json().get('token')
    if not isinstance(token, str) or not token:
        raise ValueError('iiko не вернула токен доступа')
    return token


async def iiko_call(cfg, path, body, token=None):
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
        if token is None:
            token = await iiko_token(cfg, client)
        response = await client.post(IIKO_API+path, json=body, headers={'Authorization': 'Bearer '+token})
        response.raise_for_status()
        return response.json()


async def delivery_settings(cfg, fee):
    from .iiko_delivery import resolve
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
        token = await iiko_token(cfg, client)

    async def read(path, body):
        return await iiko_call(cfg, path, body, token)

    fmt, product, size, source = await resolve(cfg, fee, read)
    return dict(cfg, address_format=fmt, delivery_product=product, delivery_size=size), token, source


def queue_iiko(c, oid):
    cfg = get_config('iiko', c)
    if cfg.get('enabled'):
        c.execute('INSERT OR IGNORE INTO iiko_jobs(order_id,external_id,credentials) VALUES (?,?,?)', (oid,str(uuid.uuid4()),seal(cfg)))


def iiko_payload(row, cfg):
    with db.connect() as c:
        order = dict(c.execute('SELECT * FROM orders WHERE id=?', (row['order_id'],)).fetchone())
        products = c.execute('SELECT * FROM order_items WHERE order_id=?', (row['order_id'],)).fetchall()
    items = []
    for p in products:
        if not p['iiko_id']:
            raise ValueError('В заказе есть товар без UUID iiko. Сопоставьте товары до оформления следующего заказа.')
        item = {'type': 'Product', 'productId': p['iiko_id'], 'amount': p['quantity'], 'price': p['price']/100}
        if p['iiko_size']:
            item['productSizeId'] = p['iiko_size']
        items.append(item)
    if order['delivery']:
        if not cfg.get('delivery_product'):
            raise ValueError('Не найдена позиция доставки в iiko. Проверьте доставку в настройках.')
        service = {'type': 'Product', 'productId': cfg['delivery_product'], 'amount': 1, 'price': order['delivery']/100}
        if cfg.get('delivery_size'):
            service['productSizeId'] = cfg['delivery_size']
        items.append(service)
    if sum(p['price'] * p['quantity'] for p in products) + order['delivery'] != order['total']:
        raise ValueError('Сумма позиций и доставки не совпадает с итогом заказа. Проверьте заказ вручную.')
    body = {'id': row['external_id'], 'externalNumber': str(order['id']), 'phone': order['phone'],
            'orderServiceType': 'DeliveryByCourier' if order['method']=='delivery' else 'DeliveryByClient',
            'items': items, 'comment': f"{order['customer']}. {order['comment']}",
            'customer': {'type': 'one-time', 'name': order['customer']}}
    if order['method']=='delivery':
        from .delivery_address import for_iiko, legacy_from_text
        fmt = cfg.get('address_format') or ('City' if cfg.get('city_format') else None)
        if fmt not in ('City', 'Legacy'):
            raise ValueError('Не удалось определить формат адреса iiko')
        parts = json.loads(order['address_parts'])
        if parts:
            address = for_iiko(parts, fmt)
        elif fmt == 'Legacy':
            address = legacy_from_text(order['address'])
        else:
            if len(order['address']) > 250:
                raise ValueError('Для iiko адрес должен быть не длиннее 250 символов')
            address = {'type': 'city', 'line1': order['address']}
        body['deliveryPoint'] = {'address': address}
    if order['payment_status']=='paid':
        if not cfg.get('payment_type'):
            raise ValueError('Укажите UUID типа внешней оплаты iiko')
        body['payments'] = [{'paymentTypeKind': 'Card', 'paymentTypeId': cfg['payment_type'], 'sum': order['total']/100, 'isProcessedExternally': True}]
    return {'organizationId': cfg['organization_id'], 'terminalGroupId': cfg['terminal_group'],
            'createOrderSettings': {'checkStopList': True}, 'order': body}


async def process_iiko(oid):
    with db.connect() as c:
        row = dict(c.execute('SELECT * FROM iiko_jobs WHERE order_id=?', (oid,)).fetchone())
        order = c.execute('SELECT status,method,delivery,total,currency FROM orders WHERE id=?', (oid,)).fetchone()
    cfg = unseal(row['credentials'])
    token = None
    if row['state'] == 'pending':
        if order['status'] in ('cancelled', 'done'):
            with db.connect(True) as c:
                c.execute("UPDATE iiko_jobs SET state='cancelled' WHERE order_id=? AND state='pending'", (oid,))
            return
        if order['method'] == 'delivery':
            # A previously blocked order may already have been entered by hand.
            if row['error'].startswith(('Укажите UUID услуги доставки', 'Для доставки включите формат адреса City')):
                with db.connect(True) as c:
                    c.execute("""UPDATE iiko_jobs SET attempts=60, error='Старый заказ. Сверьте с кассой перед запуском отправки.'
                                 WHERE order_id=? AND state='pending' AND error=?""", (oid, row['error']))
                return
            cfg, token, _ = await delivery_settings(cfg, order['delivery'])
        body = iiko_payload(row, cfg)
        with db.connect(True) as c:
            claimed = c.execute("""UPDATE iiko_jobs SET state='checking',payload=?,next_try=?,error='',attempts=attempts+1
                WHERE order_id=? AND state='pending' AND payload='' AND credentials=? AND EXISTS (
                    SELECT 1 FROM orders WHERE id=iiko_jobs.order_id AND status NOT IN ('cancelled','done')
                    AND (payment_method!='tbank' OR payment_status='paid'))""",
                                (json.dumps(body,ensure_ascii=False),time.time()+60,oid,row['credentials'])).rowcount
        if not claimed:
            return
        # Once attempted, subsequent runs ONLY query this UUID, including after a timeout.
        try:
            await iiko_call(cfg, '/api/1/deliveries/create', body, token)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (400, 422):
                raise
            from .menu_import import menu_failure
            report, _ = menu_failure(exc, cfg, 'create')
            reason = report.get('errorDescription') or report.get('errorCode') or 'Проверьте параметры заказа.'
            hint = ''
            if cfg.get('address_format') == 'Legacy':
                hint = ' Если причина в адресе, включите City в iiko.'
            with db.connect(True) as c:
                c.execute("UPDATE iiko_jobs SET state='failed',error=? WHERE order_id=? AND state='checking'",
                          (f'iiko отклонила заказ (HTTP {exc.response.status_code}). {reason[:350]}{hint}', oid))
            return
    elif row['state'] != 'checking':
        return
    result = await iiko_call(cfg, '/api/1/deliveries/by_id', {'organizationId': cfg['organization_id'], 'orderIds': [row['external_id']]}, token)
    found = next((o for o in result.get('orders', []) if o.get('id') == row['external_id']), None)
    state = found.get('creationStatus') if found else None
    message = ''
    if state == 'Error':
        info = found.get('errorInfo') or {}
        reason = info.get('message') or info.get('code') or 'Проверьте журнал iiko.'
        message = 'iiko отклонила заказ. ' + str(reason)[:350]
    if state == 'Success' and order['method'] == 'delivery':
        remote_total = (found.get('order') or {}).get('sum')
        if remote_total is not None:
            try:
                amount = db.parse_money(remote_total)
                if amount != order['total']:
                    message = (f"Проверьте чек! В iiko {db.money(amount, order['currency'])}, "
                               f"на сайте {db.money(order['total'], order['currency'])}. Не отправляйте повторно.")
            except ValueError:
                message = 'Заказ принят. Проверьте итог на кассе вручную.'
    with db.connect(True) as c:
        c.execute("UPDATE iiko_jobs SET state=?,next_try=?,error=? WHERE order_id=? AND state='checking'",
                  ('sent' if state=='Success' else 'failed' if state=='Error' else 'checking', time.time()+60, message, oid))


async def tick():
    now = time.time()
    with db.connect() as c:
        payments = c.execute("SELECT order_id FROM payments WHERE next_try<=? AND attempts<120 AND state NOT IN ('REFUNDED','REJECTED','CANCELED','DEADLINE_EXPIRED','REVERSED') ORDER BY next_try LIMIT 5", (now,)).fetchall()
        jobs = c.execute("SELECT order_id FROM iiko_jobs WHERE next_try<=? AND state IN ('pending','checking') AND attempts<60 LIMIT 5", (now,)).fetchall()
    for table, rows, fn in [('payments', payments, process_payment), ('iiko_jobs', jobs, process_iiko)]:
        for row in rows:
            oid = row['order_id']
            with db.connect(True) as c:
                c.execute(f'UPDATE {table} SET next_try=?,attempts=attempts+1 WHERE order_id=?', (now+60,oid))
            try:
                await fn(oid)
                if table == 'payments':
                    with db.connect(True) as c:
                        # Keep checking settled payments for later refunds, without a hot loop.
                        c.execute("UPDATE payments SET next_try=?,attempts=0 WHERE order_id=? AND state IN ('CONFIRMED','PARTIAL_REFUNDED')", (time.time()+3600,oid))
            except Exception as exc:
                message = diagnostic(exc) if table=='payments' else (str(exc) if type(exc) is ValueError else 'Нет подтверждения от сервиса. Повторим проверку автоматически.')
                if table == 'iiko_jobs' and isinstance(exc, httpx.HTTPStatusError):
                    message = f'iiko HTTP {exc.response.status_code} ({exc.request.url.path}). Повторим проверку автоматически.'
                with db.connect(True) as c:
                    if table == 'iiko_jobs' and type(exc) is ValueError:
                        c.execute("UPDATE iiko_jobs SET attempts=60 WHERE order_id=? AND state='pending'", (oid,))
                    c.execute(f'UPDATE {table} SET error=? WHERE order_id=?', (message, oid))
                log.warning('%s order %s: %s', table, oid, type(exc).__name__)


async def worker():
    cleanup_at = 0
    while True:
        try:
            if time.monotonic() >= cleanup_at:
                from .notification_log import prune_sent
                prune_sent()
                cleanup_at = time.monotonic() + 3600
            await tick()
            from .iiko_status import tick as sync_statuses
            await sync_statuses()
        except Exception as exc:
            log.warning('Integration worker: %s', type(exc).__name__)
        await asyncio.sleep(3)
