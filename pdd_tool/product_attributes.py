"""Normalize allowlisted product parameters and merge only those parameters."""
from __future__ import annotations

import copy
import json

from .core import ToolError, digest, dumps, missing_fields, now


def normalize_attributes(candidates):
    result = []
    for group in candidates or []:
        if not isinstance(group, dict) or not isinstance(group.get('items'), list):
            continue
        for item in group['items'][:200]:
            if not isinstance(item, dict):
                continue
            name = next((item[k].strip() for k in ('name', 'key', 'property_name', 'propertyName', 'pname')
                         if isinstance(item.get(k), str) and item[k].strip()), None)
            raw = next((item[k] for k in ('values', 'value', 'property_value', 'propertyValue', 'vvalue', 'vname')
                        if item.get(k) not in (None, '', [])), None)
            values = []
            for value in raw if isinstance(raw, list) else [raw]:
                if isinstance(value, dict):
                    value = next((value[k] for k in ('value', 'name', 'value_name', 'valueName', 'vvalue', 'vname')
                                  if isinstance(value.get(k), str)), None)
                if isinstance(value, str) and value.strip() and len(value) <= 500:
                    if value.strip() not in values:
                        values.append(value.strip())
            if not name or len(name) > 80 or not values:
                continue
            existing = next((a for a in result if a['name'] == name), None)
            if existing:
                # Identical alternate representations are fine; contradictory
                # parameter groups remain explicit rather than choosing one.
                if set(existing['values']) != set(values):
                    existing['conflicting'] = True
                continue
            identifier = next((item[k] for k in ('ref_pid', 'pid', 'property_id', 'propertyId', 'id')
                               if type(item.get(k)) in (int, str)), None)
            result.append({'id': identifier, 'name': name, 'value': '、'.join(values),
                           'values': values, 'source': str(group.get('source', 'product_parameter'))[:120]})
    return result or None


def merge_attributes(store, goods_id, attributes, capture):
    """Refresh parameters without resetting title/price edits or asset records."""
    if not attributes:
        return False
    row = store.db.execute('SELECT source_json,edited_json FROM products WHERE goods_id=?', (goods_id,)).fetchone()
    if not row:
        raise ToolError('ATTRIBUTE_PRODUCT_MISSING', '补采属性前没有本机商品记录。')
    source = json.loads(row['source_json'])
    old = copy.deepcopy(source.get('attributes'))
    source['attributes'] = copy.deepcopy(attributes)
    source['attribute_capture'] = copy.deepcopy(capture)
    source['missing'] = missing_fields(source)
    edited = json.loads(row['edited_json']) if row['edited_json'] else None
    if edited is not None and edited.get('attributes') in (None, [], old):
        edited['attributes'] = copy.deepcopy(attributes)
        edited['attribute_capture'] = copy.deepcopy(capture)
        edited['missing'] = missing_fields(edited)
    with store.db:
        store.db.execute('UPDATE products SET source_json=?,source_hash=?,edited_json=? WHERE goods_id=?',
                         (dumps(source), digest(source), dumps(edited) if edited is not None else None, goods_id))
    store.event('attributes', 'ATTRIBUTES_REFRESHED', goods_id=goods_id, count=len(attributes), refreshed_at=now())
    return True
