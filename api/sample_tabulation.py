"""Render matched product questions once, with samples nested within each cut."""
import re

from .header_rotations import sample_question_id
from .header_translation import normalize_jar_midpoint_label


def choice_labels(definitions, normalize):
    if isinstance(definitions, dict):
        entries = ((code, label.get('label') if isinstance(label, dict) else label)
                   for code, label in definitions.items())
    else:
        entries = ((choice.get('code'), choice.get('label')) if isinstance(choice, dict) else (choice, choice)
                   for choice in definitions)
    return {normalize(code): str(label).strip() for code, label in entries if normalize(code) is not None}


def lookup(mapping, key):
    leaf = key.split('/')[-1].split('.')[-1]
    return next((mapping[alias] for alias in (key, key.lower(), leaf, leaf.lower(), leaf.upper())
                 if mapping.get(alias)), [])


def matched_question_blocks(headers, rotations, groups):
    """Match the same identities used for product alignment, preserving first-seen order."""
    samples = rotations['rotations']
    questions = {block['id']: [key for key in block['headers'] if key != block['sample_header']]
                 for block in samples}
    positional = (not any(re.search(r'_r\d+$', key, re.IGNORECASE)
                          for keys in questions.values() for key in keys)
                  and len({len(keys) for keys in questions.values()}) == 1)
    positions = {block_id: {key: index for index, key in enumerate(keys)} for block_id, keys in questions.items()}
    sample_headers = {sample['sample_header'] for sample in samples}
    result, by_identity = [], {}
    for header in headers:
        key, rotation = header['key'], header['rotation_id']
        if key in sample_headers:
            continue
        if not rotation:
            result.append({'header': header, 'keys': {samples[0]['id']: key}, 'shared': True,
                           'question_code': key.split('/')[-1].split('.')[-1].upper()})
            continue
        group = groups.get(key)
        question_id = sample_question_id(group['heading'] if group else key)
        if positional and not group:
            identity = ('position', positions[rotation][key])
        else:
            identity = ('question', question_id)
        if identity not in by_identity:
            block = {'header': header, 'keys': {}, 'shared': False, 'question_code': question_id.upper()}
            result.append(block)
            by_identity[identity] = block
        block = by_identity[identity]
        if rotation in block['keys']:
            raise ValueError(f'{key}: more than one header matches this question in the same sample block.')
        block['keys'][rotation] = key
    return result


def write_sample_tabulation(
    workbook, sheet, headers, rotations, product_codes, cuts, codebook, ranges, groups,
    overall_counts, cut_counts, bases, cut_bases, multiple_keys, normalize, resolve_label,
    resolve_metrics, default_labels, response_selections, *, formats, style_rows=False, style_columns=False,
):
    samples = rotations['rotations']
    blocks = matched_question_blocks(headers, rotations, groups)
    banners = [{'label': 'Overall', 'key': None, 'value': None}]
    banners.extend({'label': sub['label'], 'key': cut['key'], 'value': normalize(sub['raw_val'])}
                   for cut in cuts for sub in cut['subgroups'])
    if 3 + len(banners) * len(samples) * 2 > 16384:
        raise ValueError('Sample-by-cut tabulation exceeds the Excel column limit. Reduce the selected cuts.')
    header_by_key = {header['key']: header for header in headers}
    columns, column_index = [], 3
    for banner in banners:
        start = column_index
        for sample in samples:
            code = product_codes.get(sample['id'])
            sample_key = sample['sample_header']
            label = choice_labels(lookup(codebook, sample_key), normalize).get(normalize(code)) if code is not None else None
            title = f'{code}\n{label}' if label and label != code else code
            if title is None:
                header = header_by_key.get(sample_key, {'key': sample_key, 'label': sample_key})
                title = resolve_label(header, sample_key)
            sheet.merge_range(1, column_index, 1, column_index + 1, title, formats['subheader'])
            columns.append({**banner, 'rotation': sample['id'], 'pct': column_index,
                            'count': column_index + 1})
            column_index += 2
        sheet.merge_range(0, start, 0, column_index - 1, banner['label'], formats['banner'])
    sheet.set_column(3, column_index - 1, 13)
    sheet.set_row(0, 26)
    sheet.set_row(1, 42)
    sheet.freeze_panes(2, 3)

    def question_base(key, column):
        if column['key'] is None:
            return bases[key]
        return cut_bases[key].get((column['key'], column['value']), 0)

    def question_count(key, option, column):
        if column['key'] is None:
            return overall_counts[key].get(option, 0)
        return cut_counts[key][option].get((column['key'], column['value']), 0)

    current_row = 4
    for block in blocks:
        header = block['header']
        key = header['key']
        question_keys = list(block['keys'].values())
        group = groups.get(key)
        labels = {}
        for question_key in question_keys:
            labels.update(choice_labels(lookup(codebook, question_key), normalize))
            if question_key in groups:
                labels.update({normalize(member['code']): member['label'] for member in groups[question_key]['members']})
            definitions = lookup(ranges, question_key)
            for definition in definitions:
                code = definition.get('code') if definition.get('code') is not None else definition.get('label')
                labels[normalize(code)] = definition.get('label') or f'Code {code}'
        multiple = any(question_key in multiple_keys for question_key in question_keys)
        if multiple and not group:
            labels = {code: label for code, label in labels.items()
                      if response_selections(key, code) == (code,)}
        values = set(labels)
        for question_key in question_keys:
            values.update(overall_counts[question_key])
        values.discard(None)
        if not values or (len(values) > 40 and not labels):
            continue

        def sort_value(value):
            try:
                return (0, float(value))
            except (ValueError, TypeError):
                return (1, str(value))

        values = sorted(values, key=sort_value)
        scale = []
        for value in values:
            try:
                scale.append(float(value))
            except (ValueError, TypeError):
                pass
        leaf = sample_question_id(key)
        label = group['label'] if group else resolve_label(header, key)
        if not block['shared']:
            label = re.sub(r'_r\d+\b', '', label, flags=re.IGNORECASE)
        sheet.write(current_row, 1, group['heading'] if group else block['question_code'], formats['code'])
        base_row, question_row = current_row + 1, current_row + 2
        sheet.write(base_row, 1, 'Base', formats['base_label'])
        sheet.write(question_row, 1, label, formats['question'])
        sheet.set_row(question_row, 40 if len(label) > 45 else 22)
        active_columns = []
        for column in columns:
            question_key = block['keys'].get(column['rotation'])
            if question_key is None:
                continue
            active = {**column, 'question_key': question_key, 'base': question_base(question_key, column)}
            active_columns.append(active)
            sheet.merge_range(base_row, column['pct'], base_row, column['count'], active['base'], formats['base'])
            sheet.write(question_row, column['pct'], '%', formats['subheader'])
            sheet.write(question_row, column['count'], '#', formats['subheader'])
        for option_index, value in enumerate(values):
            row = question_row + 1 + option_index
            zebra = style_rows and option_index % 2 == 1
            try:
                number = float(value)
                code = int(number) if number.is_integer() else number
            except (ValueError, TypeError):
                code = value
            option_label = (labels.get(value) or default_labels.get(leaf, {}).get(code)
                            or default_labels.get(leaf, {}).get(str(code))
                            or (f'Option {code}' if str(code).isdigit() else str(code)))
            option_label = normalize_jar_midpoint_label(option_label, code=code, scale_codes=scale)
            sheet.write(row, 1, option_label, formats['label_zebra'] if zebra else formats['label'])
            sheet.write(row, 2, code, formats['code_zebra'] if zebra else formats['option_code'])
            for column in active_columns:
                question_key, base = column['question_key'], column['base']
                count = question_count(question_key, value, column)
                percent = count / base if base else 0
                cut_format = formats['cut_cells'].get(column['key'], {}) if style_columns else {}
                percent_format = formats['pct_zebra'] if zebra else cut_format.get('pct', formats['pct'])
                count_format = formats['count_zebra'] if zebra else cut_format.get('cnt', formats['count'])
                sheet.write(row, column['pct'], percent, percent_format)
                sheet.write(row, column['count'], count, count_format)

        last_row = question_row + len(values)
        if not multiple and len(scale) == len(values):
            metrics = resolve_metrics(key, sorted(scale))
            specs = []
            if 'mean' in metrics:
                specs.append(('Mean', 'num', lambda counts, base: round(sum(float(v) * counts(v) for v in values) / base, 2) if base else 0))
            for metric, title, size in [('top2', 'Top 2 boxes', 2), ('top3', 'Top 3 boxes', 3)]:
                if metric in metrics and len(values) >= size:
                    targets = values[-size:]
                    specs.append((title, 'pct', lambda counts, base, targets=targets: sum(counts(v) for v in targets) / base if base else 0))
            if 'nps' in metrics:
                def ratio(counts, base, predicate):
                    return sum(counts(v) for v in values if predicate(float(v))) / base if base else 0
                specs.extend([
                    ('Detractors', 'pct', lambda c, b: ratio(c, b, lambda n: n <= 6)),
                    ('Passive', 'pct', lambda c, b: ratio(c, b, lambda n: n in (7, 8))),
                    ('Promoter', 'pct', lambda c, b: ratio(c, b, lambda n: n >= 9)),
                    ('Net Promoter Score (NPS)', 'pct', lambda c, b: ratio(c, b, lambda n: n >= 9) - ratio(c, b, lambda n: n <= 6)),
                ])
            for index, (title, kind, calculate) in enumerate(specs):
                row = last_row + 2 + index
                position = 'single' if len(specs) == 1 else 'top' if index == 0 else 'bot' if index == len(specs) - 1 else 'mid'
                summary_format = formats['summaries'][position]
                sheet.write(row, 1, title, summary_format['r'])
                for column in active_columns:
                    counts = lambda option, column=column: question_count(column['question_key'], option, column)
                    sheet.write(row, column['pct'], calculate(counts, column['base']), summary_format[kind])
            if specs:
                last_row += 1 + len(specs)
        current_row = last_row + 3
