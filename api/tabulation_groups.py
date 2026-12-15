"""Validate user-defined vertical tabulation groups."""


def prepare_tabulation_groups(raw_groups, headers):
    if not isinstance(raw_groups, list):
        raise ValueError('Vertical groups must be a list.')
    available = {h['key'] for h in headers}
    used_members = set()
    groups = []
    for idx, raw in enumerate(raw_groups):
        if not isinstance(raw, dict):
            raise ValueError('Invalid vertical group.')
        heading = str(raw.get('heading') or '').strip()
        label = str(raw.get('label') or heading).strip()
        members = raw.get('members')
        if not heading or not isinstance(members, list) or len(members) < 2:
            raise ValueError('Each vertical group needs a heading and at least two variables.')
        codes = set()
        checked = []
        for member in members:
            if not isinstance(member, dict):
                raise ValueError(f'{heading}: invalid group member.')
            key = member.get('key')
            row_label = str(member.get('label') or '').strip()
            code = member.get('code')
            value = member.get('value', 1)
            if key not in available:
                raise ValueError(f'{heading}: variable {key} is no longer in the export. Edit or remove this group.')
            if key in used_members:
                raise ValueError(f'{key} can only appear once across vertical groups.')
            if not row_label or code is None or not str(code).strip() or value is None or not str(value).strip():
                raise ValueError(f'{heading}: each row needs a label, code and selected value.')
            # Numeric equivalents such as 1 and "1.0" must not create duplicate rows.
            try:
                numeric = float(code)
                import math
                if not math.isfinite(numeric):
                    raise ValueError('Group codes must be finite numbers or text.')
                code = int(numeric) if numeric.is_integer() else numeric
            except (TypeError, ValueError):
                code = str(code).strip()
            canonical = str(code)
            if canonical in codes:
                raise ValueError(f'{heading}: row codes must be unique.')
            codes.add(canonical)
            used_members.add(key)
            checked.append({'key': key, 'label': row_label, 'code': code, 'value': value})
        group_key = f'__vertical_group_{idx}'
        while group_key in available:
            group_key += '_'
        groups.append({'key': group_key, 'heading': heading, 'label': label, 'members': checked})
    return groups
