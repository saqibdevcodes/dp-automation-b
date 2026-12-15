import os, sys, io
sys.path.insert(0, os.path.dirname(__file__))
os.environ['DJANGO_SETTINGS_MODULE'] = 'core.settings'

import django
django.setup()

import openpyxl
from rest_framework.test import APIRequestFactory
from api.odk_views import export_odk_excel

def run_test_without_outsource_missing_values():
    """Missing keys and key aliases must work without external cut integration."""
    from unittest.mock import patch

    for outsource_data in (None, {}, {'selected_cuts': []}):
        payload = {
            'form_id': 'missing_values_regression',
            'selected_headers': [
                {'key': 'city', 'label': 'City'},
                {'key': 'group/s1', 'label': 'Gender'},
                {'key': 'sec_a1', 'label': 'Section A1'},
            ],
            'rows': [
                {'city': 'Karachi', 's1': 'Male'},
                {'city': 'Lahore', 's1': 'Female', 'sec_a1': 2},
                {'city': 'Karachi'},
            ],
            'banner_cuts': ['city', 'group/s1'],
            'outsource_data': outsource_data,
        }
        request = APIRequestFactory().post('/api/odk/export-excel/', payload, format='json')
        with patch('api.odk_views.load_form_settings', return_value={}), \
             patch('api.odk_views._save_project_exported_file'), \
             patch('api.odk_views.save_form_settings'):
            response = export_odk_excel(request)
        assert response.status_code == 200
        wb = openpyxl.load_workbook(io.BytesIO(response.content))
        db = wb['Database']
        assert db['C2'].value == 'Male'
        assert db['C3'].value == 'Female'
        assert db['C4'].value is None
        assert db['D2'].value is None
        assert db['D3'].value == 2
        tab = wb['Tabulation']
        assert [cell.value for cell in tab[1][5:] if cell.value] == ['City', 'Gender']
        gender_rows = [r for r in range(1, tab.max_row + 1) if tab.cell(r, 2).value == 'Gender']
        assert len(gender_rows) == 1
        assert tab.cell(gender_rows[0] - 1, 4).value == 2
    print('SUCCESS! Exports without outsource data handle missing keys and aliases.')

def run_test_cut_order():
    """Both Tabulation axes follow column order, regardless of click order."""
    from unittest.mock import patch

    for cut_order in (['Age', 'Gender'], ['Gender', 'Age'], ['OldRegion', 'Age', 'Gender'], []):
        payload = {
            'form_id': 'cut_order_regression',
            'selected_headers': [
                {'key': 'Gender', 'label': 'Gender'},
                {'key': 'Age', 'label': 'Age'},
                {'key': 'Satisfaction', 'label': 'Satisfaction'},
            ],
            'rows': [
                {'Gender': 'Male', 'Age': 25, 'Satisfaction': 4},
                {'Gender': 'Female', 'Age': 35, 'Satisfaction': 5},
            ],
            'banner_cuts': cut_order,
        }
        request = APIRequestFactory().post('/api/odk/export-excel/', payload, format='json')
        with patch('api.odk_views.load_form_settings', return_value={}), \
             patch('api.odk_views._save_project_exported_file'), \
             patch('api.odk_views.save_form_settings') as save_settings:
            response = export_odk_excel(request)
        assert response.status_code == 200
        wb = openpyxl.load_workbook(io.BytesIO(response.content))
        ws = wb['Tabulation']
        banner_labels = [cell.value for cell in ws[1][5:] if cell.value is not None]
        question_labels = [
            ws.cell(row, 2).value for row in range(5, ws.max_row + 1)
            if ws.cell(row, 4).value == '%' and ws.cell(row, 5).value == '#'
        ]
        expected_cuts = ['Gender', 'Age'] if cut_order else []
        assert banner_labels == expected_cuts, banner_labels
        assert question_labels == ['Gender', 'Age', 'Satisfaction'], question_labels
        assert save_settings.call_args.args[2]['banner_cuts'] == cut_order
        assert save_settings.call_args.args[2]['selected_outsource_cuts'] == []
        assert [cell.value for cell in wb['Database'][1]][1:] == ['Gender', 'Age', 'Satisfaction']
    print('SUCCESS! Banner cuts and question blocks follow exported column order.')

def run_test():
    factory = APIRequestFactory()

    payload = {
        'form_name': 'Workplace_Culture_Survey_of_AKBL_2026',
        'selected_headers': [
            {'key': '__id', 'label': 'Id'},
            {'key': 'Q67', 'label': 'Q67: Overall Experience'},
            {'key': 'Q68', 'label': 'Q68: Efficiency'},
            {'key': 'Q69', 'label': 'Q69: Recommendation'}
        ],
        'rows': [
            {'SR#': 1, '__id': 'uuid:648f085b-a37b-4f65-883f-16b32affd801', 'Q67': 4, 'Q68': 4, 'Q69': 8},
            {'SR#': 2, '__id': 'uuid:8385649e-be2e-46ed-854a-3512e649c44f', 'Q67': 5, 'Q68': 5, 'Q69': 10},
            {'SR#': 3, '__id': 'uuid:36d87c0e-44f5-4763-a816-721e66ae93da', 'Q67': 3, 'Q68': 3, 'Q69': 6},
        ],
        'banner_cuts': ['existing_status'],
        'outsource_data': {
            'comparison_mode': 'sub_vs_upload',
            'source_a': 'submissions',
            'source_b': 'uploaded_file',
            'match_key_a': '__id',
            'match_key_b': 'Id',
            'rows': [
                {'Id': '648f085b-a37b-4f65-883f-16b32affd801', 'Gender': 'Male', 'Tenure': '2-5 years', 'Age': '25-34', 'Designation': 'Manager', 'Region 1': 'North', 'Region': 'Punjab'},
                {'Id': '8385649e-be2e-46ed-854a-3512e649c44f', 'Gender': 'Female', 'Tenure': '1-2 years', 'Age': '18-24', 'Designation': 'Officer', 'Region 1': 'South', 'Region': 'Sindh'},
                {'Id': '36d87c0e-44f5-4763-a816-721e66ae93da', 'Gender': 'Male', 'Tenure': '5+ years', 'Age': '35-44', 'Designation': 'AVP', 'Region 1': 'Central', 'Region': 'Punjab'},
            ],
            'selected_cuts': [
                {'key': 'Gender', 'label': 'Gender'},
                {'key': 'Tenure', 'label': 'Tenure'},
                {'key': 'Age', 'label': 'Age'},
                {'key': 'Designation', 'label': 'Designation'},
                {'key': 'Region 1', 'label': 'Region 1'},
                {'key': 'Region', 'label': 'Region'}
            ]
        }
    }

    request = factory.post('/api/odk/export-excel/', payload, format='json')
    response = export_odk_excel(request)

    print('Response status:', response.status_code)
    assert response.status_code == 200, f"Expected 200, got {response.status_code}"

    # Load openpyxl workbook from response bytes
    excel_bytes = io.BytesIO(response.content)
    wb = openpyxl.load_workbook(excel_bytes)
    print('Sheets in generated workbook:', wb.sheetnames)
    assert 'Database' in wb.sheetnames
    assert 'Tabulation' in wb.sheetnames

    # Verify Database sheet
    ws_db = wb['Database']
    headers = [ws_db.cell(1, c).value for c in range(1, ws_db.max_column + 1)]
    print('\nDatabase Headers:', headers)
    for c_name in ['Gender (Outsource)', 'Tenure (Outsource)', 'Age (Outsource)', 'Designation (Outsource)', 'Region 1 (Outsource)', 'Region (Outsource)']:
        assert c_name in headers, f"Missing header: {c_name}"

    row2 = [ws_db.cell(2, c).value for c in range(1, ws_db.max_column + 1)]
    row3 = [ws_db.cell(3, c).value for c in range(1, ws_db.max_column + 1)]
    row4 = [ws_db.cell(4, c).value for c in range(1, ws_db.max_column + 1)]

    print('\nRow 2:', row2)
    print('Row 3:', row3)
    print('Row 4:', row4)

    # Verify that outsource columns are NOT None!
    g_idx = headers.index('Gender (Outsource)') + 1
    t_idx = headers.index('Tenure (Outsource)') + 1
    a_idx = headers.index('Age (Outsource)') + 1
    d_idx = headers.index('Designation (Outsource)') + 1

    assert ws_db.cell(2, g_idx).value == 'Male', f"Expected Male, got {ws_db.cell(2, g_idx).value}"
    assert ws_db.cell(2, t_idx).value == '2-5 years', f"Expected 2-5 years, got {ws_db.cell(2, t_idx).value}"
    assert ws_db.cell(2, a_idx).value == '25-34', f"Expected 25-34, got {ws_db.cell(2, a_idx).value}"
    assert ws_db.cell(2, d_idx).value == 'Manager', f"Expected Manager, got {ws_db.cell(2, d_idx).value}"

    assert ws_db.cell(3, g_idx).value == 'Female', f"Expected Female, got {ws_db.cell(3, g_idx).value}"
    assert ws_db.cell(3, t_idx).value == '1-2 years', f"Expected 1-2 years, got {ws_db.cell(3, t_idx).value}"

    # Verify Tabulation sheet
    ws_tab = wb['Tabulation']
    tab_row1 = [ws_tab.cell(1, c).value for c in range(1, ws_tab.max_column + 1) if ws_tab.cell(1, c).value is not None]
    tab_row2 = [ws_tab.cell(2, c).value for c in range(1, ws_tab.max_column + 1) if ws_tab.cell(2, c).value is not None]
    print('\nTabulation Row 1 Cuts:', tab_row1)
    print('Tabulation Row 2 Subgroups:', tab_row2)

    # Ensure outsource cuts appear in the banner cuts
    for cut in ['Gender', 'Tenure', 'Age', 'Designation', 'Region 1', 'Region']:
        assert any(cut.lower() in str(c).lower() for c in tab_row1), f"Cut {cut} not found in Tabulation Row 1: {tab_row1}"

    print('\n SUCCESS! Full end-to-end Excel export test with outsource cuts verified perfectly!')

if __name__ == '__main__':
    run_test_without_outsource_missing_values()
    run_test_cut_order()
    run_test()


def run_test_entity_3way():
    factory = APIRequestFactory()

    payload = {
        'form_name': 'AKBL_Entity_3Way_Survey',
        'selected_headers': [
            {'key': '__id', 'label': 'Id'},
            {'key': 'Q67', 'label': 'Q67: Overall Experience'},
        ],
        'rows': [
            {'SR#': 1, '__id': 'uuid:648f085b-a37b-4f65-883f-16b32affd801', 'emp_code': 'EMP001', 'Q67': 4},
            {'SR#': 2, '__id': 'uuid:8385649e-be2e-46ed-854a-3512e649c44f', 'emp_code': 'EMP002', 'Q67': 5},
        ],
        'banner_cuts': [],
        'outsource_data': {
            'comparison_mode': 'entity_vs_upload',
            'source_a': 'entity_list',
            'source_b': 'uploaded_file',
            'match_key_a': 'emp_code',
            'match_key_b': 'Employee_ID',
            'sub_entity_match_key': 'emp_code',
            'entity_list_rows': [
                {'__id': 'uuid:648f085b-a37b-4f65-883f-16b32affd801', 'emp_code': 'EMP001', 'name': 'Ali'},
                {'__id': 'uuid:8385649e-be2e-46ed-854a-3512e649c44f', 'emp_code': 'EMP002', 'name': 'Sara'},
            ],
            'uploaded_file_rows': [
                {'Employee_ID': 'EMP001', 'Department': 'Finance', 'Grade': 'OG-1'},
                {'Employee_ID': 'EMP002', 'Department': 'Operations', 'Grade': 'AVP'},
            ],
            'selected_cuts': [
                {'key': 'Department', 'label': 'Department'},
                {'key': 'Grade', 'label': 'Grade'}
            ]
        }
    }

    request = factory.post('/api/odk/export-excel/', payload, format='json')
    response = export_odk_excel(request)
    assert response.status_code == 200

    excel_bytes = io.BytesIO(response.content)
    wb = openpyxl.load_workbook(excel_bytes)
    ws_db = wb['Database']
    headers = [ws_db.cell(1, c).value for c in range(1, ws_db.max_column + 1)]
    print('\n[3-Way Test] Database Headers:', headers)
    d_idx = headers.index('Department (Outsource)') + 1
    g_idx = headers.index('Grade (Outsource)') + 1

    assert ws_db.cell(2, d_idx).value == 'Finance'
    assert ws_db.cell(2, g_idx).value == 'OG-1'
    assert ws_db.cell(3, d_idx).value == 'Operations'
    assert ws_db.cell(3, g_idx).value == 'AVP'

    print(' SUCCESS! 3-Way join (Submissions -> Entity List -> Uploaded File) verified perfectly!')

def run_test_email_matching():
    factory = APIRequestFactory()

    payload = {
        'form_name': 'AKBL_Email_Match_Survey',
        'selected_headers': [
            {'key': '__id', 'label': 'Id'},
            {'key': 'email', 'label': 'Email Address'},
            {'key': 'Q67', 'label': 'Q67: Overall Experience'},
        ],
        'rows': [
            {'SR#': 1, '__id': 'uuid:648f085b-a37b-4f65-883f-16b32affd801', 'email': 'john.doe@akbl.com', 'Q67': 4},
            {'SR#': 2, '__id': 'uuid:8385649e-be2e-46ed-854a-3512e649c44f', 'email': 'sara.ahmed@akbl.com', 'Q67': 5},
        ],
        'banner_cuts': [],
        'outsource_data': {
            'comparison_mode': 'sub_vs_upload',
            'source_a': 'submissions',
            'source_b': 'uploaded_file',
            'match_key_a': 'email',
            'match_key_b': 'Email',
            'rows': [
                {'Email': 'John.Doe@AKBL.com ', 'Branch': 'Main Branch', 'Role': 'Senior Teller'},
                {'Email': ' Sara.Ahmed@akbl.COM', 'Branch': 'Gulberg Branch', 'Role': 'Branch Manager'},
            ],
            'selected_cuts': [
                {'key': 'Branch', 'label': 'Branch'},
                {'key': 'Role', 'label': 'Role'}
            ]
        }
    }

    request = factory.post('/api/odk/export-excel/', payload, format='json')
    response = export_odk_excel(request)
    assert response.status_code == 200

    excel_bytes = io.BytesIO(response.content)
    wb = openpyxl.load_workbook(excel_bytes)
    ws_db = wb['Database']
    headers = [ws_db.cell(1, c).value for c in range(1, ws_db.max_column + 1)]
    print('\n[Email Match Test] Database Headers:', headers)
    b_idx = headers.index('Branch (Outsource)') + 1
    r_idx = headers.index('Role (Outsource)') + 1

    assert ws_db.cell(2, b_idx).value == 'Main Branch', f"Expected Main Branch, got {ws_db.cell(2, b_idx).value}"
    assert ws_db.cell(2, r_idx).value == 'Senior Teller', f"Expected Senior Teller, got {ws_db.cell(2, r_idx).value}"
    assert ws_db.cell(3, b_idx).value == 'Gulberg Branch', f"Expected Gulberg Branch, got {ws_db.cell(3, b_idx).value}"
    assert ws_db.cell(3, r_idx).value == 'Branch Manager', f"Expected Branch Manager, got {ws_db.cell(3, r_idx).value}"

    ws_tab = wb['Tabulation']
    tab_row1 = [ws_tab.cell(1, c).value for c in range(1, ws_tab.max_column + 1) if ws_tab.cell(1, c).value is not None]
    print('[Email Match Test] Tabulation Row 1 Cuts:', tab_row1)
    assert any('branch' in str(c).lower() for c in tab_row1)
    assert any('role' in str(c).lower() for c in tab_row1)
    print(' SUCCESS! Email matching (case-insensitive + whitespace tolerant) verified perfectly!')

def run_test_sr_matching():
    factory = APIRequestFactory()

    payload = {
        'form_name': 'AKBL_SR_Match_Survey',
        'selected_headers': [
            {'key': '__id', 'label': 'Id'},
            {'key': 'Q67', 'label': 'Q67: Overall Experience'},
        ],
        'rows': [
            {'SR#': 1, '__id': 'uuid:648f085b-a37b-4f65-883f-16b32affd801', 'Q67': 4},
            {'SR#': 2, '__id': 'uuid:8385649e-be2e-46ed-854a-3512e649c44f', 'Q67': 5},
        ],
        'banner_cuts': [],
        'outsource_data': {
            'comparison_mode': 'sub_vs_upload',
            'source_a': 'submissions',
            'source_b': 'uploaded_file',
            'match_key_a': 'SR#',
            'match_key_b': 'SR#',
            'rows': [
                {'SR#': 1, 'City': 'Lahore', 'Region': 'Punjab'},
                {'SR#': 2, 'City': 'Karachi', 'Region': 'Sindh'},
            ],
            'selected_cuts': [
                {'key': 'City', 'label': 'City'},
                {'key': 'Region', 'label': 'Region'}
            ]
        }
    }

    request = factory.post('/api/odk/export-excel/', payload, format='json')
    response = export_odk_excel(request)
    assert response.status_code == 200

    excel_bytes = io.BytesIO(response.content)
    wb = openpyxl.load_workbook(excel_bytes)
    ws_db = wb['Database']
    headers = [ws_db.cell(1, c).value for c in range(1, ws_db.max_column + 1)]
    print('\n[SR# Match Test] Database Headers:', headers)
    c_idx = headers.index('City (Outsource)') + 1
    r_idx = headers.index('Region (Outsource)') + 1

    assert ws_db.cell(2, c_idx).value == 'Lahore'
    assert ws_db.cell(2, r_idx).value == 'Punjab'
    assert ws_db.cell(3, c_idx).value == 'Karachi'
    assert ws_db.cell(3, r_idx).value == 'Sindh'

    print(' SUCCESS! Sequential SR# matching verified perfectly!')

if __name__ == '__main__':
    run_test()
    run_test_entity_3way()
    run_test_email_matching()
    run_test_sr_matching()
