import openpyxl

wb_ref = openpyxl.load_workbook(r'C:\Users\HP\Desktop\DP-Automation\BE\reference_tabulation.xlsx', data_only=True)
ws_tab = wb_ref['Tabulation']

wb_survey = openpyxl.Workbook()
ws_s = wb_survey.active
ws_s.title = 'survey'
ws_s.append(['type', 'name', 'label'])

ws_c = wb_survey.create_sheet('choices')
ws_c.append(['list_name', 'name', 'label'])

questions = []
current_q = None

for r in range(5, ws_tab.max_row + 1):
    b = ws_tab.cell(r, 2).value
    c = ws_tab.cell(r, 3).value
    d = ws_tab.cell(r, 4).value
    e = ws_tab.cell(r, 5).value
    
    if b and not c and d is None and e is None:
        if current_q:
            questions.append(current_q)
        current_q = {'code': b, 'label': '', 'choices': []}
    elif current_q and b == 'Base':
        pass
    elif current_q and d == '%' and e == '#':
        current_q['label'] = b
    elif current_q and c is not None:
        lbl = b if b else str(c)
        current_q['choices'].append({'code': c, 'label': lbl})

if current_q:
    questions.append(current_q)

for q in questions:
    list_name = f"{q['code'].lower()}_list"
    ws_s.append([f"select_one {list_name}", q['code'], q['label']])
    for ch in q['choices']:
        ws_c.append([list_name, ch['code'], ch['label']])

out_path = r'C:\Users\HP\Desktop\DP-Automation\BE\reference_survey_form.xlsx'
wb_survey.save(out_path)
print(f'Successfully created {out_path} with {len(questions)} questions and {ws_c.max_row - 1} choices.')
