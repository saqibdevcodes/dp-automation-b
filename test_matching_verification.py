import sys

def test():
    # 1. Universal cell resolver
    def get_py_cell_value(row, key):
        if not row or not key:
            return ''
        if key in row and row[key] is not None:
            v = row[key]
            if isinstance(v, dict):
                return v.get('instanceName') or v.get('name') or str(v)
            return v

        key_clean = str(key).strip().lower()
        leaf = str(key).split('/')[-1].split('.')[-1]
        leaf_clean = leaf.strip().lower()

        if key_clean in ('id', '__id', 'uuid', 'instanceid', 'meta/instanceid', 'submission_id') or leaf_clean in ('id', '__id', 'uuid'):
            for alias in ('__id', 'meta/instanceID', 'instanceID', 'id', 'Id', 'ID', 'uuid', 'UUID', 'name', 'label'):
                if alias in row and row[alias] not in (None, ""):
                    v = row[alias]
                    if isinstance(v, dict):
                        return v.get('instanceName') or v.get('name') or str(v)
                    return v

        if key_clean in ('sr#', 'sr', 'sno', 'serial', 'row', 'row_idx', 'index'):
            for alias in ('SR#', 'sr#', 'sr', 'SR', 'sno', 'SNO', 'serial', 'Serial', '_sr', 'Row', 'row'):
                if alias in row and row[alias] not in (None, ""):
                    return row[alias]

        if leaf in row and row[leaf] is not None:
            v = row[leaf]
            if isinstance(v, dict):
                return v.get('instanceName') or v.get('name') or str(v)
            return v

        for k, v in row.items():
            k_low = str(k).lower()
            if k_low == key_clean or k_low == leaf_clean or k_low.endswith('/' + leaf_clean) or k_low.endswith('.' + leaf_clean):
                if v is not None and not isinstance(v, dict):
                    return v
        return ''

    def clean_match_val(v):
        if v is None:
            return ""
        s = str(v).replace('\r', ' ').replace('\n', ' ').replace('\t', ' ').strip().lower()
        if s.startswith('urn:uuid:'):
            s = s[9:].strip()
        if s.startswith('uuid:'):
            s = s[5:].strip()
        s = s.strip('{}[()]"\'').strip()
        no_hyphens = s.replace('-', '')
        if len(no_hyphens) == 32 and all(c in '0123456789abcdef' for c in no_hyphens):
            return no_hyphens
        if s.endswith('.0') and s[:-2].isdigit():
            s = s[:-2]
        return s

    def get_outsource_row_val(row_obj, target_key):
        if not row_obj or not target_key:
            return None
        if target_key in row_obj and row_obj[target_key] not in (None, ""):
            return row_obj[target_key]
        clean_target = str(target_key).strip().lower()
        for k, v in row_obj.items():
            if str(k).strip().lower() == clean_target and v not in (None, ""):
                return v
        leaf = clean_target.split('/')[-1].split('.')[-1]
        for k, v in row_obj.items():
            if str(k).strip().lower() == leaf and v not in (None, ""):
                return v
        if clean_target in ('id', '__id', 'uuid', 'instanceid', 'meta/instanceid') or leaf in ('id', '__id', 'uuid'):
            for alias in ('__id', 'id', 'uuid', 'ID', 'Id', 'UUID', 'instanceID', 'meta/instanceID'):
                if alias in row_obj and row_obj[alias] not in (None, ""):
                    return row_obj[alias]
        if clean_target in ('sr#', 'sr', 'sno', 'serial', 'row', 'row_idx', 'index'):
            for alias in ('SR#', 'sr#', 'sr', 'SR', 'sno', 'SNO', 'serial', 'Serial', '_sr', 'Row', 'row'):
                if alias in row_obj and row_obj[alias] not in (None, ""):
                    return row_obj[alias]
        return None

    def build_py_lookup(enrich_rows, match_key):
        lookup = {}
        sr_lookup = {}
        for idx, erow in enumerate(enrich_rows, start=1):
            if not isinstance(erow, dict):
                continue
            sr_num = erow.get('SR#') or erow.get('sr#') or erow.get('sr') or erow.get('_sr') or idx
            sr_lookup[str(sr_num)] = erow
            raw_m = get_outsource_row_val(erow, match_key)
            canon_m = clean_match_val(raw_m)
            raw_str = str(raw_m or '').strip().lower()
            if canon_m:
                if canon_m not in lookup:
                    lookup[canon_m] = erow
                if canon_m.isdigit():
                    int_k = str(int(canon_m))
                    if int_k not in lookup:
                        lookup[int_k] = erow
            if raw_str and raw_str not in lookup:
                lookup[raw_str] = erow
        
        def _get(m_val, raw_val=None, sr_idx=None):
            if m_val and m_val in lookup:
                return lookup[m_val]
            c_val = clean_match_val(m_val or raw_val)
            if c_val and c_val in lookup:
                return lookup[c_val]
            if raw_val:
                r_str = str(raw_val).strip().lower()
                if r_str in lookup:
                    return lookup[r_str]
            if sr_idx and str(sr_idx) in sr_lookup:
                clean_k = str(match_key or '').strip().lower()
                if clean_k in ('sr#', 'sr', 'sno', 'serial', 'row', 'row_idx', 'index') or not lookup:
                    return sr_lookup[str(sr_idx)]
            return None

        return _get

    # Test Scenario 1: Submissions with uuid: prefix, Outsource with plain UUID without prefix
    sub_rows = [
        {'__id': 'uuid:648f085b-a37b-4f65-883f-16b32affd801', 'Q67': 4, 'Q68': 4, 'Q69': 8},
        {'__id': 'uuid:8385649e-be2e-46ed-854a-3512e649c44f', 'Q67': 5, 'Q68': 5, 'Q69': 10},
    ]

    out_rows = [
        {'Id': '648f085b-a37b-4f65-883f-16b32affd801', 'Gender': 'Male', 'Tenure': '3 years', 'Age': '25-34'},
        {'Id': '8385649e-be2e-46ed-854a-3512e649c44f', 'Gender': 'Female', 'Tenure': '1 year', 'Age': '18-24'},
    ]

    cuts = ['Gender', 'Tenure', 'Age']
    finder = build_py_lookup(out_rows, 'Id')

    for idx, r in enumerate(sub_rows, start=1):
        raw_sub = r.get('Id') or r.get('__id') or get_py_cell_value(r, 'Id')
        canon_sub = clean_match_val(raw_sub)
        matched = finder(canon_sub, raw_sub, idx)
        assert matched is not None, f"Row {idx} failed to match!"
        for c in cuts:
            r[c] = get_outsource_row_val(matched, c)

    print('Scenario 1 passed! Row 0:', sub_rows[0])
    print('Scenario 1 passed! Row 1:', sub_rows[1])
    assert sub_rows[0]['Gender'] == 'Male'
    assert sub_rows[0]['Tenure'] == '3 years'
    assert sub_rows[1]['Gender'] == 'Female'

    # Test Scenario 2: Submissions with row index matching SR# in outsource file
    out_sr_rows = [
        {'SR#': 1, 'Gender': 'Male', 'Tenure': '10 years'},
        {'SR#': 2, 'Gender': 'Female', 'Tenure': '5 years'},
    ]
    sub_rows_2 = [
        {'SR#': 1, '__id': 'uuid:aaa', 'Q67': 1},
        {'SR#': 2, '__id': 'uuid:bbb', 'Q67': 2},
    ]
    finder2 = build_py_lookup(out_sr_rows, 'SR#')
    for idx, r in enumerate(sub_rows_2, start=1):
        raw_sub = r.get('SR#') or get_py_cell_value(r, 'SR#') or idx
        canon_sub = clean_match_val(raw_sub)
        matched = finder2(canon_sub, raw_sub, idx)
        assert matched is not None, f"SR# row {idx} failed to match!"
        for c in ['Gender', 'Tenure']:
            r[c] = get_outsource_row_val(matched, c)

    print('Scenario 2 passed! Row 0:', sub_rows_2[0])
    assert sub_rows_2[0]['Gender'] == 'Male'
    assert sub_rows_2[1]['Gender'] == 'Female'

    print('\nALL VERIFICATION TESTS PASSED SUCCESSFULLY!')

if __name__ == '__main__':
    test()

