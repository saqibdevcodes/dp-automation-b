import openpyxl, json

wb = openpyxl.load_workbook(r'C:\Users\HP\Desktop\DP-Automation\BE\reference_tabulation.xlsx', data_only=True)
ws = wb['Tabulation']

questions = []
current_q = None

for r in range(5, ws.max_row + 1):
    b = ws.cell(r, 2).value
    c = ws.cell(r, 3).value
    d = ws.cell(r, 4).value
    e = ws.cell(r, 5).value
    
    if b and not c and d is None and e is None:
        if current_q:
            questions.append(current_q)
        current_q = {'code': b, 'label': '', 'choices': []}
    elif current_q and b == 'Base':
        pass
    elif current_q and d == '%' and e == '#':
        current_q['label'] = b
    elif current_q and c is not None:
        current_q['choices'].append({'code': c, 'label': b or str(c)})

if current_q:
    questions.append(current_q)

print(f'Total questions found in Tabulation: {len(questions)}')
for q in questions:
    print(f"{q['code']}: '{q['label'][:45]}' -> {len(q['choices'])} choices. Sample: {q['choices'][:2]}")
