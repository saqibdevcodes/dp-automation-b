"""Plan Database columns independently of the Tabulation layout."""
import math
import json
import re


def question_response_options(value, normalize):
    if value is None:
        return []
    if not isinstance(value, list):
        text = str(value).strip()
        if normalize(text) is None:
            return []
        if text.startswith('['):
            try:
                value = json.loads(text)
            except (ValueError, TypeError):
                raise ValueError('Use a list of option codes separated by spaces, commas, semicolons or pipes.')
            if not isinstance(value, list):
                raise ValueError('Expected a list of option codes.')
        else:
            value = re.split(r'[\s,;|]+', text)
    if any(item is not None and (isinstance(item, bool) or not isinstance(item, (str, int, float))) for item in value):
        raise ValueError('Expected individual option codes in the response list.')
    return list(dict.fromkeys(normalize(item) for item in value if normalize(item) is not None))


def normalize_option_value(value):
    if value is None:
        return None
    text = str(value).strip()
    if text in ('', 'None', 'null', '-', '—'):
        return None
    try:
        number = float(text)
        if math.isfinite(number):
            return str(int(number)) if number.is_integer() else str(number)
    except (TypeError, ValueError):
        pass
    return text


def groups_from_tabulation(groups):
    return [{
        'label': group['heading'], 'members': [dict(member) for member in group['members']],
        'outputs': [{'name': group['heading'], 'format': 'codes'}],
        'keep_sources': False, 'multiple': 'all', 'separator': '; ',
    } for group in groups]


def prepare_database_groups(raw_groups, headers, tabulation_groups):
    raw_groups = groups_from_tabulation(tabulation_groups) if raw_groups is None else raw_groups
    if not isinstance(raw_groups, list):
        raise ValueError('Database groups must be a list.')
    available = {header['key'] for header in headers}

    def scalar(value, context):
        if value is None or not isinstance(value, (str, int, float)) or not str(value).strip():
            raise ValueError(f'{context}: enter a code and a selected value for every option.')
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f'{context}: codes and selected values must be finite numbers or text.')
        return value.strip() if isinstance(value, str) else value

    def node(raw, path, depth=0):
        if depth > 12 or not isinstance(raw, dict):
            raise ValueError('Database groups can contain at most 12 nested levels.')
        label = str(raw.get('label') or '').strip()
        if not label:
            raise ValueError('Each Database group or option needs a name.')
        full_name = ' / '.join(path + [label])
        if 'members' not in raw:
            if raw.get('key') not in available:
                raise ValueError(f'{full_name}: variable {raw.get("key")} is no longer in the export. Edit or remove it.')
            return {'key': raw['key'], 'label': label, 'code': scalar(raw.get('code'), full_name),
                    'value': scalar(raw.get('value', 1), full_name), 'sources': {raw['key']}}
        members = raw['members']
        if not isinstance(members, list) or not members:
            raise ValueError(f'{full_name}: choose at least one source option or nested group.')
        children = [node(member, path + [label], depth + 1) for member in members]
        outputs = raw.get('outputs', [])
        if not isinstance(outputs, list):
            raise ValueError(f'{full_name}: Database columns must be a list.')
        checked_outputs = []
        for output in outputs:
            if not isinstance(output, dict) or not str(output.get('name') or '').strip() or output.get('format') not in ('codes', 'labels', 'both'):
                raise ValueError(f'{full_name}: every output column needs a name and a valid display format.')
            checked_outputs.append({'name': str(output['name']).strip(), 'format': output['format']})
        result = {'label': label, 'members': children, 'outputs': checked_outputs,
                  'sources': set().union(*(child['sources'] for child in children))}
        if depth:
            result['code'] = scalar(raw.get('code'), full_name)
        return result

    groups = []
    for raw in raw_groups:
        if isinstance(raw, dict) and raw.get('type') == 'question_options':
            label = str(raw.get('label') or '').strip()
            if not label:
                raise ValueError('Enter a question heading.')
            if raw.get('key') not in available:
                raise ValueError(f'{label}: variable {raw.get("key")} is no longer in the export. Edit or remove it.')
            if not isinstance(raw.get('options'), list) or not raw['options']:
                raise ValueError(f'{label}: add at least one option column.')
            options, seen = [], set()
            for option in raw['options']:
                if not isinstance(option, dict) or not str(option.get('label') or '').strip():
                    raise ValueError(f'{label}: each option column needs a label.')
                if isinstance(option.get('value'), bool) or isinstance(option.get('code'), bool):
                    raise ValueError(f'{label}: enter a code and a selected value for every option.')
                value, code = scalar(option.get('value'), label), scalar(option.get('code'), label)
                canonical = normalize_option_value(value)
                if canonical is None or re.search(r'[\s,;|\[\]]', str(value)):
                    raise ValueError(f'{label}: source option values must be individual codes without separators.')
                if canonical in seen:
                    raise ValueError(f'{label}: source option values must be unique.')
                seen.add(canonical)
                options.append({'value': value, 'code': code, 'label': str(option['label']).strip()})
            display = raw.get('format', 'codes')
            if display not in ('codes', 'labels', 'both'):
                raise ValueError(f'{label}: choose a valid display format.')
            groups.append({'type': 'question_options', 'key': raw['key'], 'label': label, 'options': options,
                           'format': display, 'keep_sources': bool(raw.get('keep_sources', False)), 'sources': {raw['key']}})
            continue
        if isinstance(raw, dict) and raw.get('type', 'group') != 'group':
            raise ValueError('Choose a valid Database grouping type.')
        group = node(raw, [])
        if 'members' not in group:
            raise ValueError('A Database group needs source options.')
        mode = raw.get('multiple', 'all')
        separator = raw.get('separator', '; ')
        if mode not in ('all', 'first', 'error') or not isinstance(separator, str) or not separator:
            raise ValueError(f'{group["label"]}: choose a valid multiple-match rule and a nonempty separator.')
        group.update(multiple=mode, separator=separator, keep_sources=bool(raw.get('keep_sources', False)))
        groups.append(group)

    def output_columns(group, root, path):
        if group.get('type') == 'question_options':
            return [{'key': f'__database_group_{path}_{idx}', 'label': option['label'],
                     'node': group, 'root': root, 'option': option, 'format': group['format'],
                     'question_heading': group['label'], 'question_group': path}
                    for idx, option in enumerate(group['options'])]
        columns = [{'key': f'__database_group_{path}_{idx}', 'label': output['name'],
                    'node': group, 'root': root, 'format': output['format']}
                   for idx, output in enumerate(group['outputs'])]
        for idx, child in enumerate(group['members']):
            if 'members' in child:
                columns.extend(output_columns(child, root, f'{path}_{idx}'))
        return columns

    hidden = set().union(*(group['sources'] for group in groups if not group['keep_sources']))
    retained = set().union(*(group['sources'] for group in groups if group['keep_sources']))
    hidden -= retained
    by_anchor = {}
    for index, group in enumerate(groups):
        columns = output_columns(group, group, str(index))
        if not columns:
            raise ValueError(f'{group["label"]}: add at least one Database output column.')
        anchor = next(header['key'] for header in headers if header['key'] in group['sources'])
        by_anchor.setdefault(anchor, []).extend(columns)
    columns = []
    for header in headers:
        columns.extend(by_anchor.get(header['key'], []))
        if header['key'] not in hidden:
            columns.append(header)
    if len(columns) > 16383:
        raise ValueError('Database layout exceeds the Excel column limit.')
    return groups, columns


def database_group_values(columns, get_value, normalize, row_number):
    """Evaluate each node once per respondent; match source values before recoding."""
    selections = {}
    option_selections = {}

    def selected(node):
        node_id = id(node)
        if node_id not in selections:
            if 'members' not in node:
                expected = normalize(node['value'])
                selections[node_id] = expected is not None and normalize(get_value(node['key'])) == expected
            else:
                selections[node_id] = [child for child in node['members'] if selected(child)]
        return selections[node_id]

    values = {}
    for column in columns:
        if 'node' not in column:
            continue
        if column['node'].get('type') == 'question_options':
            node = column['node']
            node_id = id(node)
            if node_id not in option_selections:
                try:
                    selected_options = question_response_options(get_value(node['key']), normalize_option_value)
                except ValueError as exc:
                    raise ValueError(f'Database row {row_number}, {node["label"]}: {exc}')
                known = {normalize_option_value(option['value']) for option in node['options']}
                unknown = next((value for value in selected_options if value not in known), None)
                if unknown is not None:
                    raise ValueError(f'Database row {row_number}, {node["label"]}: response option {unknown} has no configured column. Add that option before exporting.')
                option_selections[node_id] = set(selected_options)
            option = column['option']
            value = None
            if normalize_option_value(option['value']) in option_selections[node_id]:
                value = (option['label'] if column['format'] == 'labels' else
                         f'{option["code"]} ({option["label"]})' if column['format'] == 'both' else option['code'])
            values[column['key']] = value
            continue
        matches = selected(column['node'])
        root = column['root']
        unique_codes = {normalize(member['code']) for member in matches}
        if len(unique_codes) > 1 and root['multiple'] == 'error':
            raise ValueError(f'Database row {row_number}, {column["label"]}: multiple options matched. Choose "Keep all" or "First match" for this group.')
        if root['multiple'] == 'first':
            matches = matches[:1]
        parts, seen = [], set()
        for member in matches:
            value = (member['code'] if column['format'] == 'codes' else member['label']
                     if column['format'] == 'labels' else f'{member["code"]} ({member["label"]})')
            canonical = normalize(value) if column['format'] == 'codes' else value
            if canonical not in seen:
                parts.append(value)
                seen.add(canonical)
        values[column['key']] = (parts[0] if len(parts) == 1 else root['separator'].join(map(str, parts))) if parts else None
    return values
