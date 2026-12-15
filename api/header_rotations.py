"""Validate header assignments and preserve their order in Excel rotation blocks."""
import re


def sample_question_id(key):
    """Q1_r1 and group/Q1_r2 identify the same questionnaire item."""
    leaf = re.split(r'[/\.]', key)[-1]
    return re.sub(r'_r\d+$', '', leaf, flags=re.IGNORECASE).lower()


def align_sample_rows(rows, rotations, get_value, normalize):
    """Move each respondent's complete tasting block into a stable product column.

    Rotation-suffixed questions correspond by name, independently of order.
    Older configurations without rotation suffixes retain positional matching
    when their question counts agree.
    Legacy rotations without sample headers retain their original layout.
    """
    blocks = rotations['rotations'] if rotations else []
    if not blocks or not all(block.get('sample_header') for block in blocks):
        return rows, {}
    keys = [key for block in blocks for key in block['headers']]
    if len(set(keys)) != len(keys):
        raise ValueError('Product alignment needs separate source headers for each tasting position. A header appears in multiple sample blocks.')
    questions = {block['id']: [key for key in block['headers'] if key != block['sample_header']] for block in blocks}
    positional = (not any(re.search(r'_r\d+$', key, re.IGNORECASE) for values in questions.values() for key in values)
                  and len({len(values) for values in questions.values()}) == 1)
    by_question = {}
    for block in blocks:
        lookup = {}
        for key in questions[block['id']]:
            identity = sample_question_id(key)
            if not positional and identity in lookup:
                raise ValueError(f'Sample block {block["id"]}: {key} and {lookup[identity]} both match question {identity}. Select one header per question for this tasting position.')
            lookup[identity] = key
        by_question[block['id']] = lookup
    codes = sorted({code for row in rows for block in blocks
                    if (code := normalize(get_value(row, block['sample_header']))) is not None})
    if len(codes) > len(blocks):
        raise ValueError(f'Found {len(codes)} product codes but only {len(blocks)} sample blocks. Configure one block per product.')
    targets = {code: block for code, block in zip(codes, blocks)}
    aligned = []
    for index, row in enumerate(rows, start=1):
        # Read from the original row so swapping blocks cannot overwrite a source.
        result = {**row, **dict.fromkeys(keys, '')}
        seen = set()
        for source in blocks:
            code = normalize(get_value(row, source['sample_header']))
            if code is None:
                if any(normalize(get_value(row, key)) is not None for key in source['headers']
                       if key != source['sample_header']):
                    raise ValueError(f'Row {index}: sample answers have no product code. Fill in the sample code before aligning products.')
                continue
            if code in seen:
                raise ValueError(f'Row {index}: product {code} appears in multiple tasting positions. Product alignment cannot choose between these answers.')
            seen.add(code)
            destination = targets[code]
            for position, source_key in enumerate(questions[source['id']]):
                value = get_value(row, source_key)
                target_key = (questions[destination['id']][position] if positional else
                              by_question[destination['id']].get(sample_question_id(source_key)))
                if target_key is None:
                    if normalize(value) is not None:
                        raise ValueError(f'{source_key}: select its matching question header for product {code} in sample block {destination["id"]} so these answers have an output column. Questions such as Q1_r1 and Q1_r2 match automatically.')
                    continue
                result[target_key] = value if value is not None else ''
            result[destination['sample_header']] = code
        aligned.append(result)
    return aligned, {block['id']: code for code, block in targets.items()}


def prepare_header_rotations(raw, headers, require_complete=True):
    if raw is None:
        return None
    if (not isinstance(raw, dict) or not isinstance(raw.get('rotations'), list)
            or not 1 <= len(raw['rotations']) <= 100 or not isinstance(raw.get('common_headers'), list)):
        raise ValueError('Configure between 1 and 100 header rotations.')
    available = {header['key'] for header in headers}

    def checked(keys, name):
        if not isinstance(keys, list) or any(not isinstance(key, str) or not key for key in keys):
            raise ValueError(f'{name}: select valid header keys.')
        keys = list(dict.fromkeys(keys))
        for key in keys:
            if key not in available:
                raise ValueError(f'{name}: header {key} is no longer selected. Update the rotation before exporting.')
        return keys

    common = checked(raw['common_headers'], 'Common columns')
    rotations = []
    for index, rotation in enumerate(raw['rotations'], start=1):
        if not isinstance(rotation, dict) or type(rotation.get('id')) is not int or rotation['id'] != index:
            raise ValueError('Rotation numbers must start at 1 and stay in order.')
        keys = checked(rotation.get('headers'), f'Rotation {index}')
        if set(keys) & set(common):
            raise ValueError(f'Rotation {index}: move shared headers out of Common columns first.')
        if require_complete and not keys:
            raise ValueError(f'Rotation {index} has no headers. Select its headers or reduce the rotation count.')
        result = {'id': index, 'headers': keys}
        if 'sample_header' in rotation:
            sample = rotation['sample_header']
            if not isinstance(sample, str) or (sample and sample not in keys):
                raise ValueError(f'Rotation {index}: select a sample header from its assigned headers.')
            if require_complete and not sample:
                raise ValueError(f'Rotation {index}: select its sample / product header before exporting.')
            result['sample_header'] = sample
            if sample:
                result['headers'] = [sample] + [key for key in keys if key != sample]
        rotations.append(result)
    return {'common_headers': common, 'rotations': rotations}


def align_rotated_columns(columns, headers, rotations):
    if rotations is None:
        return columns
    assigned = set(rotations['common_headers'])
    assigned.update(key for rotation in rotations['rotations'] for key in rotation['headers'])
    common = rotations['common_headers'] + [header['key'] for header in headers if header['key'] not in assigned]
    blocks = [{'id': 0, 'headers': common}] + rotations['rotations']

    def source_keys(column):
        if 'node' in column:
            return column['node']['sources']
        if 'members' in column:
            return {member['key'] for member in column['members']}
        return {column['key']}

    result = []
    for block in blocks:
        positions = {key: index for index, key in enumerate(block['headers'])}
        entries = []
        for index, column in enumerate(columns):
            sources = source_keys(column)
            matched = sources & positions.keys()
            if not matched:
                continue
            if matched != sources:
                raise ValueError(f'{column["label"]}: grouped source headers span different rotation blocks. Put every source in the same rotation or edit the group.')
            entries.append((min(positions[key] for key in matched), index, column))
        entries.sort(key=lambda entry: entry[:2])
        sample = block.get('sample_header') or (block['headers'][0] if block['id'] and block['headers'] else None)
        sample_label = next((header.get('label') or sample for header in headers if header['key'] == sample), '')
        result.extend({**column, 'rotation_id': block['id'], 'sample_header': block.get('sample_header'),
                       'rotation_title': sample_label}
                      for _, _, column in entries)
    if len(result) > 16383:
        raise ValueError('Rotation layout exceeds the Excel column limit.')
    return result
