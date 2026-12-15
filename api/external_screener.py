"""Join a study's screener without replacing or multiplying main responses."""
import re
from urllib.parse import quote


def screener_key(key):
    return 'screener__' + quote(key, safe="!~*'()").replace('.', '%2E')


def match_key(value):
    if value is None:
        return ''
    text = str(value).strip().lower()
    if text in ('', 'none', 'null', '-'):
        return ''
    text = re.sub(r'^(urn:uuid:|uuid:)', '', text).strip('{} ')
    compact = text.replace('-', '')
    if re.fullmatch(r'[0-9a-f]{32}', compact):
        text = compact
    return re.sub(r'\.0$', '', text) if re.fullmatch(r'\d+\.0', text) else text


def merge_screener(rows, headers, data, config, get_value):
    headers = [header for header in headers if header.get('category') != 'External screener']
    main_key, source_key = config.get('main_key'), config.get('screener_key')
    if not main_key or not source_key:
        raise ValueError('Choose the matching header in both the current form and the external screener.')
    if source_key not in {h['key'] for h in data['headers']}:
        raise ValueError('The selected screener matching header is no longer available.')
    source_headers = [h for h in data['headers'] if not h.get('is_metadata')]
    prefixed = [{**h, 'key': screener_key(h['key']), 'source_key': h['key'], 'category': 'External screener'} for h in source_headers]
    if {h['key'] for h in prefixed} & {h['key'] for h in headers}:
        raise ValueError('Screener column keys conflict with current form headers.')
    index = {}
    for row in data['rows']:
        key = match_key(get_value(row, source_key))
        if not key:
            continue
        if key in index:
            raise ValueError('The screener matching header contains duplicate values. Choose a unique respondent ID.')
        index[key] = row
    merged, matched = [], 0
    for row in rows:
        source = index.get(match_key(get_value(row, main_key)))
        matched += int(source is not None)
        merged.append({**row, **{h['key']: get_value(source, h['source_key']) if source is not None else '' for h in prefixed}})
    if rows and not matched:
        raise ValueError('No current form responses match the screener. Check the two matching headers.')
    return merged, prefixed + headers, {'matched': matched, 'unmatched': len(rows) - matched}
