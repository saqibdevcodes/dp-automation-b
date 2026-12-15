"""Apply the Database preview's saved output order without splitting header groups."""
import json
from .database_groups import normalize_option_value


def apply_database_column_order(columns, order=None):
    order = [] if order is None else order
    if not isinstance(order, list) or any(not isinstance(key, str) or not key for key in order):
        raise ValueError('Database column order must be a list of column identifiers.')
    occurrences, identified = {}, []
    encode = lambda value: json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    for column in columns:
        rotation = column.get('rotation_id')
        if 'option' in column:
            identity = ['option', rotation, column['node']['key'], column['question_heading'], normalize_option_value(column['option']['value'])]
        elif 'node' in column:
            identity = ['group', rotation, sorted(column['node']['sources']), column['node']['label'], column['label'], column['format']]
        else:
            identity = ['column', rotation, column['key']]
        key = encode(identity)
        occurrence = occurrences.get(key, 0)
        occurrences[key] = occurrence + 1
        identified.append({**column, 'order_id': encode(identity + [occurrence])})
    ranks = {key: index for index, key in enumerate(dict.fromkeys(order))}
    rank = lambda column: ranks.get(column['order_id'], float('inf'))
    result, start = [], 0
    while start < len(identified):
        end = start + 1
        while end < len(identified) and identified[end].get('rotation_id') == identified[start].get('rotation_id'):
            end += 1
        units, index = [], start
        while index < end:
            next_index = index + 1
            if 'question_group' in identified[index]:
                while next_index < end and identified[next_index].get('question_group') == identified[index]['question_group']:
                    next_index += 1
            members = sorted(identified[index:next_index], key=rank)
            units.append((min(map(rank, members)), members))
            index = next_index
        units.sort(key=lambda unit: (not any(c.get('sample_header') == c['key'] for c in unit[1]), unit[0]))
        result.extend(column for _, members in units for column in members)
        start = end
    return result
