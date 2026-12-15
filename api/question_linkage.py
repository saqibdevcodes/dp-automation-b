"""Question linkage planning for archived survey datasets."""
from collections import Counter, defaultdict, deque
from math import floor, isfinite
import re


def choice(value):
    if value is None:
        return ''
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def number(value, label):
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        raise ValueError(f'{label} must be a number.') from None
    if isinstance(value, bool) or not isfinite(result):
        raise ValueError(f'{label} must be a finite number.')
    return result


def cell(row, key):
    return row.get(key)


def catalog(snapshot, rows, resolve=cell):
    headers = {}
    for items in (snapshot.get('all_headers'), snapshot.get('selected_headers'),
                  snapshot.get('ordered_header_keys'), snapshot.get('banner_cuts')):
        for header in items or []:
            field = header if isinstance(header, dict) else {'key': header}
            key = field.get('key') or field.get('name') or field.get('id')
            if isinstance(key, str):
                headers.setdefault(key, field)
    original = snapshot.get('rows', [])
    if not headers:
        headers = {key: {} for row in original for key in row}
    codebook = snapshot.get('survey_codebook') or {}
    custom_codebook = snapshot.get('custom_codebook') or {}
    historical = defaultdict(dict)
    for audit in snapshot.get('linkage_history') or []:
        for key, options in audit.get('distributions', {}).items():
            historical[key].update({option['code']: option for option in options if option['code']})
    labels = snapshot.get('custom_header_labels') or {}
    result = {}
    for key, field in headers.items():
        leaf = re.split(r'[/.]', key.lower())[-1]
        if key.startswith(('__', 'meta/', 'meta.')) or leaf in {
            'id', 'uuid', 'instanceid', 'submission_id', 'sr#', 'submitterid', 'submissiondate', 'deviceid', 'capi_no',
        }:
            continue
        values = [row[key] if key in row else resolve(row, key) for row in original]
        if any(isinstance(value, (dict, list)) for value in values):
            continue
        options = historical[key].copy()
        aliases = (key, key.lower(), leaf, leaf.upper())
        for definitions in (codebook, custom_codebook):
            choices = next((definitions[alias] for alias in aliases if definitions.get(alias)), [])
            if isinstance(choices, dict):
                choices = [{**(option if isinstance(option, dict) else {'label': option}), 'code': code}
                           for code, option in choices.items()]
            if not isinstance(choices, list):
                continue
            for option in choices:
                if isinstance(option, dict):
                    code = choice(option.get('code', option.get('value', option.get('name'))))
                    if code:
                        options[code] = option
        for value in values:
            if (code := choice(value)):
                options.setdefault(code, {})
        if not options:
            continue
        options.setdefault('', {})
        counts = Counter(choice(row[key] if key in row else resolve(row, key)) for row in rows)
        choices = {}
        for code, option in options.items():
            try:
                score = number(option.get('score', code), 'Score')
            except ValueError:
                score = None
            choices[code] = {
                'code': code, 'label': option.get('label') or option.get('text') or code or '(Blank)',
                'score': score, 'count': counts[code],
                'percent': 100 * counts[code] / len(rows) if rows else 0,
            }
        label = labels.get(key) or field.get('label') or field.get('text') or key
        if isinstance(label, dict):
            label = label.get('label') or label.get('text') or key
        result[key] = {'key': key, 'label': label, 'choices': choices}
    return result


def records(value, label):
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError(f'{label} must be a list of objects.')
    return value


def validate_code(code, options, label):
    if not isinstance(code, str) or code not in options:
        raise ValueError(f'Invalid response choice for {label}.')


def specificity(rule):
    if 'conditions' in rule:
        conditions = rule['conditions']
        weights = [sum(1 / len(condition[field]) for field in ('old', 'new') if condition.get(field)) for condition in conditions]
        return sum(weights) if rule['operator'] == 'AND' else min(weights)
    return sum(rule.get(field) is not None for field in ('old', 'new'))


def comparison_rules(group, relation):
    comparisons = {comparison['id']: comparison for comparison in group.get('comparisons', [])}
    return [
        {**rule, 'conditions': comparisons[rule['comparison']]['conditions'],
         'operator': comparisons[rule['comparison']]['operator']}
        if 'comparison' in rule else rule
        for rule in relation.get('rules', [])
    ]


def validate_comparisons(group, questions):
    comparisons = records(group.get('comparisons', []), 'Comparisons')
    identifiers = set()
    for comparison in comparisons:
        identifier = comparison.get('id')
        if not isinstance(identifier, str) or not identifier or identifier in identifiers:
            raise ValueError('Each comparison needs a unique identifier.')
        identifiers.add(identifier)
        if comparison.get('operator') not in ('AND', 'OR'):
            raise ValueError('Choose AND or OR for the comparisons.')
        conditions = records(comparison.get('conditions'), 'Comparison conditions')
        if not conditions:
            raise ValueError('Add at least one before/after comparison.')
        for condition in conditions:
            source = condition.get('primary')
            if source not in group['primary']:
                raise ValueError('A comparison references an unavailable primary question.')
            for field in ('old', 'new'):
                values = condition.get(field)
                if values is not None:
                    if (not isinstance(values, list) or not values or
                            any(not isinstance(value, str) for value in values) or len(set(values)) != len(values)):
                        raise ValueError('Choose one or more unique before/after responses.')
                    for value in values:
                        validate_code(value, questions[source]['choices'], source)
            before = condition.get('old') or list(questions[source]['choices'])
            after = condition.get('new') or list(questions[source]['choices'])
            if not any(old != new for old in before for new in after):
                raise ValueError('A comparison requires a change in the primary response.')
        if comparison['operator'] == 'AND':
            by_source = defaultdict(list)
            for condition in conditions:
                by_source[condition['primary']].append(condition)
            for source, matching in by_source.items():
                options = set(questions[source]['choices'])
                before = options.intersection(*(set(condition['old'] or options) for condition in matching))
                after = options.intersection(*(set(condition['new'] or options) for condition in matching))
                if not any(old != new for old in before for new in after):
                    raise ValueError(f'The AND conditions for {source} cannot match the same response change.')
    return identifiers


def validate_rule(rule, primary, target, relationship, questions):
    if 'conditions' in rule:
        for condition in rule['conditions']:
            for old in condition.get('old') or [None]:
                for new in condition.get('new') or [None]:
                    if old is not None and old == new:
                        continue
                    validate_rule({**{key: value for key, value in rule.items() if key != 'conditions'},
                                   'primary': condition['primary'], 'old': old, 'new': new},
                                  primary, target, relationship, questions)
        return
    source = rule.get('primary')
    if source not in primary:
        raise ValueError('A mapping references an unavailable primary question.')
    source_options, options = questions[source]['choices'], questions[target]['choices']
    for field in ('old', 'new'):
        if rule.get(field) is not None:
            validate_code(rule[field], source_options, source)
    if rule.get('old') is not None and rule['old'] == rule.get('new'):
        raise ValueError('A mapping requires a change in the primary response.')
    validate_code(rule.get('existing'), options, target)
    action = rule.get('action')
    if action == 'set':
        validate_code(rule.get('value'), options, target)
    elif action in ('adjust', 'relationship'):
        if options[rule['existing']]['score'] is None:
            raise ValueError(f'The existing response to {target} needs a score.')
        if action == 'adjust':
            if not number(rule.get('amount'), 'Score adjustment'):
                raise ValueError('Enter a positive or negative score adjustment.')
        else:
            if relationship == 'custom':
                raise ValueError('Select a scored relationship before using it in a mapping.')
            scores = [item['score'] for code, item in source_options.items() if code]
            if len(scores) < 2 or None in scores or min(scores) == max(scores):
                raise ValueError(f'{source} needs at least two distinct scores and scores for each nonblank choice.')
            if '' in (rule.get('old'), rule.get('new')):
                raise ValueError('A scored relationship requires nonblank primary responses.')
    elif action == 'distribute':
        allocations = records(rule.get('allocations'), 'Allocations')
        mode = rule.get('mode')
        if mode not in ('percent', 'count') or not allocations:
            raise ValueError('Add allocations and choose percentage or count.')
        destinations = set()
        amounts = []
        for allocation in allocations:
            code = allocation.get('value')
            if code is not None:
                validate_code(code, options, target)
            if code == rule['existing'] or code in destinations:
                raise ValueError('Use one allocation per destination and choose Keep for the existing response.')
            destinations.add(code)
            amount = number(allocation.get('amount'), 'Allocation')
            if amount < 0 or (mode == 'count' and not amount.is_integer()):
                raise ValueError('Allocations need nonnegative amounts and whole counts.')
            amounts.append(amount)
        if mode == 'percent' and abs(sum(amounts) - 100) > 1e-8:
            raise ValueError('Percentage allocations must add up to 100%.')
    elif action != 'keep':
        raise ValueError('Select a mapping action.')


def validate_groups(groups, questions):
    edges = defaultdict(list)
    incoming = {}
    pairs = set()
    for group in records(groups, 'Linkage groups'):
        primary, linked = group.get('primary'), group.get('linked')
        if not isinstance(primary, list) or not isinstance(linked, dict) or not primary or not linked:
            raise ValueError('Select primary and linked questions in every linkage group.')
        if any(not isinstance(key, str) or key not in questions for key in [*primary, *linked]):
            raise ValueError('A linkage group references an unavailable question.')
        if len(set(primary)) != len(primary) or set(primary) & linked.keys():
            raise ValueError('Primary questions must be unique and cannot link to themselves.')
        cardinality = f'{"one" if len(primary) == 1 else "many"}-to-{"one" if len(linked) == 1 else "many"}'
        if group.get('type') != cardinality:
            raise ValueError('The selected questions do not match the linkage type.')
        comparisons = validate_comparisons(group, questions)
        protection = group.get('row_protection')
        if protection is not None:
            if not isinstance(protection, dict) or protection.get('operator') not in ('AND', 'OR'):
                raise ValueError('Choose AND or OR for row protection.')
            conditions = records(protection.get('conditions'), 'Row protection conditions')
            if not conditions:
                raise ValueError('Add at least one row protection condition.')
            for condition in conditions:
                key = condition.get('question')
                if not isinstance(key, str) or key not in linked:
                    raise ValueError('Row protection must reference a linked question.')
                values = condition.get('values')
                if values is not None:
                    if (not isinstance(values, list) or not values or
                            any(not isinstance(value, str) for value in values) or len(set(values)) != len(values)):
                        raise ValueError('Select responses for each row protection condition.')
                    for value in values:
                        validate_code(value, questions[key]['choices'], key)
        for target, relation in linked.items():
            if not isinstance(relation, dict) or relation.get('relationship') not in (
                'direct', 'inverse', 'score', 'custom',
            ):
                raise ValueError(f'Select a relationship for {target}.')
            relationship = relation['relationship']
            rules = records(relation.get('rules', []), 'Mapping rules')
            configured = set()
            for rule in rules:
                if 'comparison' in rule:
                    if not isinstance(rule['comparison'], str) or rule['comparison'] not in comparisons:
                        raise ValueError('A mapping references an unavailable comparison.')
                    if not isinstance(rule.get('existing'), str):
                        raise ValueError('A mapping needs an existing response choice.')
                    key = rule['comparison'], rule['existing']
                    if key in configured:
                        raise ValueError('Configure each existing response once per comparison set.')
                    configured.add(key)
            rules = comparison_rules(group, relation)
            for rule in rules:
                validate_rule(rule, primary, target, relationship, questions)
            for source in primary:
                if (source, target) in pairs:
                    raise ValueError(f'Link {source} to {target} only once.')
                pairs.add((source, target))
                incoming.setdefault(source, 0)
                incoming[target] = incoming.get(target, 0) + 1
                by_choice = defaultdict(list)
                for rule in rules:
                    if 'conditions' not in rule and rule['primary'] == source:
                        by_choice[rule['existing']].append(rule)
                for matching in by_choice.values():
                    for index, left in enumerate(matching):
                        for right in matching[index + 1:]:
                            selectors = [(left.get(field), right.get(field)) for field in ('old', 'new')]
                            if (specificity(left) == specificity(right)
                                and all(a is None or b is None or a == b for a, b in selectors)):
                                raise ValueError(f'Overlapping mappings for {source} → {target}.')
                    matching.sort(key=specificity, reverse=True)
                edges[source].append((target, relationship, by_choice))
    ready = deque(key for key, degree in incoming.items() if degree == 0)
    order = []
    while ready:
        source = ready.popleft()
        order.append(source)
        for target, _, _ in edges[source]:
            incoming[target] -= 1
            if incoming[target] == 0:
                ready.append(target)
    if len(order) != len(incoming):
        raise ValueError('Linkage groups contain a circular dependency.')
    return order, edges


def score_action(rule, relationship, source_options, options, old, new, existing):
    current = options[existing]['score']
    scores = {code: option['score'] for code, option in options.items() if option['score'] is not None}
    if rule['action'] == 'adjust':
        delta = float(rule['amount'])
    else:
        old_score = source_options.get(old, {}).get('score')
        new_score = source_options.get(new, {}).get('score')
        if old_score is None or new_score is None:
            raise ValueError('A scored relationship encountered a primary response without a score.')
        delta = new_score - old_score
        if relationship in ('direct', 'inverse'):
            source_scores = [option['score'] for code, option in source_options.items() if code]
            delta = delta / (max(source_scores) - min(source_scores)) * (max(scores.values()) - min(scores.values()))
            if relationship == 'inverse':
                delta = -delta
    return min(scores, key=lambda code: (abs(scores[code] - (current + delta)), code != existing, scores[code], code))


def allocation_counts(rule, size):
    amounts = [float(item['amount']) for item in rule['allocations']]
    if rule['mode'] == 'count':
        if sum(amounts) > size:
            raise ValueError(f'Allocations for response {rule["existing"] or "(Blank)"} exceed {size} eligible rows.')
        return [int(amount) for amount in amounts]
    total = sum(amounts)
    exact = [size * amount / total for amount in amounts]
    counts = [floor(amount) for amount in exact]
    ranked = sorted(range(len(counts)), key=lambda index: counts[index] - exact[index])
    for index in ranked[:size - sum(counts)]:
        counts[index] += 1
    return counts


def preview(rows, questions, groups, edits, resolve=cell, protected_rows=None):
    order, _ = validate_groups(groups, questions)
    blocked = {}
    while True:
        result = _plan_preview(rows, questions, groups, edits, resolve, order, blocked)
        if isinstance(result, dict):
            blocked.update(result)
            continue
        if protected_rows is not None:
            protected_rows.extend({'row': index, **blocked[index]} for index in sorted(blocked))
        return result


def _plan_preview(rows, questions, groups, edits, resolve, order, blocked):
    changes = {}
    proposed = {}
    changed_by_question = defaultdict(dict)
    relevant = {}
    conflicts = []

    def response(index, key):
        row = rows[index]
        return choice(row[key] if key in row else resolve(row, key))

    def write(index, key, value, cause):
        old = response(index, key)
        cell = index, key
        if cell in proposed and proposed[cell] != value:
            conflicts.append(f'Conflicting changes for {key} on row {index + 1}.')
            return
        proposed[cell] = value
        if value != old:
            changes[cell] = {'row': index, 'question': key, 'before': old, 'after': value, 'cause': cause}
            changed_by_question[key][index] = value

    for edit in records(edits, 'Primary changes'):
        index, key, value = edit.get('row'), edit.get('question'), edit.get('value')
        if type(index) is not int or not 0 <= index < len(rows) or not isinstance(key, str):
            raise ValueError('A primary change references an invalid row or question.')
        if key not in questions:
            raise ValueError(f'Unavailable question {key}.')
        validate_code(value, questions[key]['choices'], key)
        relevant[key] = None
        if index not in blocked:
            write(index, key, value, 'primary')

    def protected():
        found = {}
        for position, group in enumerate(groups):
            protection = group.get('row_protection')
            if protection is None:
                continue
            indices = {index for source in group['primary'] for index in changed_by_question[source]}
            for index in indices:
                matches = [
                    condition['values'] is None or response(index, condition['question']) in condition['values']
                    for condition in protection['conditions']
                ]
                matched = all(matches) if protection['operator'] == 'AND' else any(matches)
                if matched:
                    found[index] = {
                        'group': position + 1, 'operator': protection['operator'],
                        'conditions': [{**condition, 'existing': response(index, condition['question'])}
                                       for condition in protection['conditions']],
                    }
        return found

    excluded = protected()
    if excluded:
        return excluded

    targets = defaultdict(list)
    for group in groups:
        for target, relation in group['linked'].items():
            targets[target].append((group, relation))

    def matching_source(rule, index):
        if 'conditions' not in rule:
            source = rule['primary']
            new = changed_by_question[source].get(index)
            old = response(index, source)
            return source if new is not None and rule.get('old') in (None, old) and rule.get('new') in (None, new) else None
        matched = []
        for condition in rule['conditions']:
            source = condition['primary']
            old = response(index, source)
            new = changed_by_question[source].get(index)
            matched.append(new is not None and
                           (condition.get('old') is None or old in condition['old']) and
                           (condition.get('new') is None or new in condition['new']))
        satisfied = all(matched) if rule['operator'] == 'AND' else any(matched)
        if satisfied:
            return next(condition['primary'] for condition, match in zip(rule['conditions'], matched) if match)
        return None

    for target in order:
        excluded = protected()
        if excluded:
            return excluded
        for group, relation in targets[target]:
            eligible = sorted({index for source in group['primary'] for index in changed_by_question[source]})
            if not eligible:
                continue
            relevant[target] = None
            rules = sorted(comparison_rules(group, relation), key=specificity, reverse=True)
            buckets = {}
            for index in eligible:
                existing = response(index, target)
                handled = set()
                comparison_priority = None
                for rule in rules:
                    if rule['existing'] != existing:
                        continue
                    source = matching_source(rule, index)
                    scope = ('comparison', rule['comparison']) if 'comparison' in rule else ('primary', rule['primary'])
                    if source is None or scope in handled:
                        continue
                    if 'comparison' in rule:
                        priority = specificity(rule)
                        if comparison_priority is not None and priority < comparison_priority:
                            continue
                        comparison_priority = priority
                    handled.add(scope)
                    action = rule['action']
                    if action == 'distribute':
                        buckets.setdefault(id(rule), (rule, []))[1].append((index, source))
                    elif action == 'keep':
                        write(index, target, existing, source)
                    else:
                        value = (rule['value'] if action == 'set' else score_action(
                            rule, relation['relationship'], questions[source]['choices'], questions[target]['choices'],
                            response(index, source), changed_by_question[source][index], existing,
                        ))
                        write(index, target, value, source)
            for rule, entries in buckets.values():
                offset = 0
                try:
                    counts = allocation_counts(rule, len(entries))
                except ValueError as exc:
                    conflicts.append(str(exc))
                    counts = [int(float(allocation['amount'])) for allocation in rule['allocations']]
                for allocation, count in zip(rule['allocations'], counts):
                    value = allocation.get('value')
                    for index, source in entries[offset:offset + count]:
                        write(index, target, value if value is not None else rule['existing'], source)
                    offset += count
    excluded = protected()
    if excluded:
        return excluded
    if conflicts:
        raise ValueError(conflicts[0])
    result_rows = list(rows)
    distributions = {}
    for key in relevant:
        before = Counter(response(index, key) for index in range(len(rows)))
        after = before.copy()
        for index, value in changed_by_question[key].items():
            after[response(index, key)] -= 1
            after[value] += 1
        options = questions[key]['choices']
        distributions[key] = [
            {'code': code, 'label': options.get(code, {}).get('label', code or '(Blank)'),
             'before': before[code], 'after': after[code],
             'beforePercent': 100 * before[code] / len(rows), 'afterPercent': 100 * after[code] / len(rows)}
            for code in dict.fromkeys([*options, *before, *after])
        ]
    for (index, key), change in sorted(changes.items()):
        if result_rows[index] is rows[index]:
            result_rows[index] = rows[index].copy()
        result_rows[index][key] = change['after']
    return result_rows, list(changes.values()), distributions
