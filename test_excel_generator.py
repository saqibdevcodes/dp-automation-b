import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from collections import Counter, defaultdict


def normalize_odk_cell_value(v):
    """Normalize cell values to a clean canonical string representation for accurate counting and lookups."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        try:
            f = float(v)
            return str(int(f)) if f.is_integer() else str(f)
        except (ValueError, TypeError, OverflowError):
            return str(v).strip()
    s = str(v).strip()
    if s in ('', 'None', 'null', '-', '—'):
        return None
    try:
        f = float(s)
        return str(int(f)) if f.is_integer() else str(f)
    except (ValueError, TypeError, OverflowError):
        return s


def build_tabulation_workbook(form_name, selected_headers, rows, custom_codebook=None, banner_cut_keys=None, all_headers=None):
    custom_codebook = custom_codebook or {}

    # Filter out entries where there is no data all over across all questions (not just selected ones)
    all_q_keys = [h.get('key') for h in all_headers if isinstance(h, dict) and h.get('key')] if all_headers else []
    if not all_q_keys and rows:
        all_q_keys = [
            k for k in rows[0].keys() 
            if not k.startswith('__') and not k.startswith('meta/') and k not in ('SR#', 'instanceID', 'SubmitterId', 'SubmissionDate', 'DeviceId')
        ]

    def row_has_any_data(r):
        if not r or not isinstance(r, dict):
            return False
        keys_to_test = all_q_keys if all_q_keys else list(r.keys())
        for qk in keys_to_test:
            if qk.startswith('__') or qk.startswith('meta/') or qk in ('SR#', 'instanceID', 'SubmitterId', 'SubmissionDate', 'DeviceId'):
                continue
            val = r.get(qk)
            if val is not None:
                if isinstance(val, dict):
                    val = val.get('instanceName') or val.get('name') or ''
                s = str(val).strip()
                if s and s not in ('', '-', '—', 'null', 'None'):
                    return True
        return False

    rows = [r for r in rows if row_has_any_data(r)]
    data_count = len(rows)

    wb = openpyxl.Workbook()

    # Styling tokens matching reference template
    font_calibri = Font(name='Calibri', size=11, bold=False)
    font_bold = Font(name='Calibri', size=11, bold=True)
    gray_fill = PatternFill(start_color='D9D9D9', end_color='D9D9D9', fill_type='solid')

    align_c = Alignment(horizontal='center', vertical='center')
    align_r = Alignment(horizontal='right', vertical='center')
    align_l = Alignment(horizontal='left', vertical='center')
    align_wrap = Alignment(horizontal='center', vertical='center', wrap_text=True)

    border_thin = Border(
        top=Side(style='thin', color='A0A0A0'),
        bottom=Side(style='thin', color='A0A0A0'),
        left=Side(style='thin', color='A0A0A0'),
        right=Side(style='thin', color='A0A0A0')
    )

    border_opt_first = Border(top=Side(style='thin', color='A0A0A0'))
    border_opt_last = Border(bottom=Side(style='thin', color='A0A0A0'))

    cut_palette = [
        'BDD7EE',  # Soft Blue (Gender)
        'FFE699',  # Soft Yellow/Gold (Age)
        'FEDADD',  # Soft Pink/Peach (Region)
        'D9E1F2',  # Soft Lavender (Department)
        'FCE4D6',  # Soft Orange (Tenure)
        'E2EFDA',  # Soft Mint
        'DDEBF7',  # Soft Ice
        'F8CBAD',  # Soft Coral
    ]
    overall_fill = PatternFill(start_color='C6E0B4', end_color='C6E0B4', fill_type='solid')  # Soft Green

    # =========================================================================
    # SHEET 1: Database
    # =========================================================================
    ws1 = wb.active
    ws1.title = 'Database'
    ws1.views.sheetView[0].showGridLines = True

    # Row 1: Headers (Col A = SR#, Col B+ = questions)
    ws1['A1'] = 'SR#'
    ws1['A1'].font = font_calibri
    ws1['A1'].fill = gray_fill
    ws1['A1'].alignment = align_c
    ws1['A1'].border = border_thin
    ws1.column_dimensions['A'].width = 13.0

    var_col_map = {}
    for idx, h in enumerate(selected_headers, start=2):
        k = h.get('key')
        label = h.get('label') or k
        col_let = get_column_letter(idx)
        var_col_map[k] = {'col_idx': idx, 'col_let': col_let, 'header': h}

        c1 = ws1[f"{col_let}1"]
        c1.value = label
        c1.font = font_calibri
        c1.fill = gray_fill
        c1.alignment = align_c
        c1.border = border_thin
        ws1.column_dimensions[col_let].width = max(len(str(label)[:30]) + 3, 13.0)

    # Data rows: start at row 2
    for r_idx, r in enumerate(rows, start=2):
        ws1[f"A{r_idx}"] = r_idx - 1
        ws1[f"A{r_idx}"].font = font_calibri
        ws1[f"A{r_idx}"].alignment = align_c

        for h in selected_headers:
            k = h.get('key')
            col_let = var_col_map[k]['col_let']
            val = r.get(k)
            c_cell = ws1[f"{col_let}{r_idx}"]
            c_cell.font = font_calibri
            c_cell.alignment = align_c
            if isinstance(val, (int, float)):
                c_cell.value = val
            elif isinstance(val, str) and val.replace('.', '', 1).isdigit() and not val.startswith('0'):
                try:
                    c_cell.value = float(val) if '.' in val else int(val)
                except ValueError:
                    c_cell.value = val
            elif val not in (None, '', '-', '—'):
                c_cell.value = str(val)
            else:
                c_cell.value = None

    # =========================================================================
    # SHEET 2: Tabulation
    # =========================================================================
    ws2 = wb.create_sheet(title='Tabulation')
    ws2.views.sheetView[0].showGridLines = True

    # Setup Column Dimensions matching reference
    ws2.column_dimensions['A'].width = 13.0
    ws2.column_dimensions['B'].width = 47.5
    ws2.column_dimensions['C'].width = 5.6
    ws2.column_dimensions['D'].width = 13.0
    ws2.column_dimensions['E'].width = 13.0

    ws2.row_dimensions[1].height = 14.4
    ws2.row_dimensions[2].height = 14.4

    # 1. Overall Header (D1:E2)
    ws2.merge_cells('D1:E2')
    c_ov = ws2['D1']
    c_ov.value = 'Overall'
    c_ov.font = font_calibri
    c_ov.fill = overall_fill
    c_ov.alignment = align_c
    for col_c in ['D', 'E']:
        for row_n in [1, 2]:
            ws2[f"{col_c}{row_n}"].border = border_thin
            ws2[f"{col_c}{row_n}"].fill = overall_fill

    # 2. Identify Banner Cuts
    cut_vars = []
    if banner_cut_keys and isinstance(banner_cut_keys, list):
        for bk in banner_cut_keys:
            for h in selected_headers:
                if h.get('key') == bk or h.get('key', '').split('/')[-1] == bk.split('/')[-1]:
                    cut_vars.append(h)
                    break
    
    if not cut_vars:
        for h in selected_headers:
            k = h.get('key')
            vals = [r.get(k) for r in rows if r.get(k) not in (None, '', '-', '—')]
            distinct = list(set(vals))
            if 2 <= len(distinct) <= 30:
                k_low = k.lower().split('/')[-1].split('.')[-1]
                is_demog = any(t in k_low for t in ['gender', 'age', 'region', 'department', 'dept', 'tenure', 'city', 'area', 'sec', 'zone', 'usership'])
                if is_demog or k in custom_codebook or len(cut_vars) < 6:
                    cut_vars.append(h)

    # Build Cut Column Structure
    col_cursor = 6  # Start at Col F
    all_cuts_info = []

    for cut_idx, c_var in enumerate(cut_vars):
        c_k = c_var.get('key')
        c_label = c_var.get('label') or c_k
        c_leaf = c_k.split('/')[-1].split('.')[-1].upper()
        c_color_hex = cut_palette[cut_idx % len(cut_palette)]
        c_fill = PatternFill(start_color=c_color_hex, end_color=c_color_hex, fill_type='solid')

        c_choices = custom_codebook.get(c_k) or custom_codebook.get(c_leaf) or custom_codebook.get(c_k.lower()) or []
        code_to_lbl = {}
        for ch in c_choices:
            norm_c = normalize_odk_cell_value(ch.get('code'))
            if norm_c is not None:
                code_to_lbl[norm_c] = str(ch.get('label')).strip()

        distinct_vals = []
        for r in rows:
            v_norm = normalize_odk_cell_value(r.get(c_k))
            if v_norm is not None and v_norm not in distinct_vals:
                distinct_vals.append(v_norm)

        def sort_val_key(x):
            try:
                return (0, float(x))
            except (ValueError, TypeError):
                return (1, str(x))

        sorted_vals = sorted(distinct_vals, key=sort_val_key)
        if not sorted_vals and c_choices:
            for ch in c_choices:
                norm_c = normalize_odk_cell_value(ch.get('code'))
                if norm_c is not None and norm_c not in sorted_vals:
                    sorted_vals.append(norm_c)
            sorted_vals.sort(key=sort_val_key)

        if not sorted_vals:
            continue

        start_col_let = get_column_letter(col_cursor)
        cut_subgroups = []

        for val in sorted_vals:
            v_norm = normalize_odk_cell_value(val)
            try:
                f = float(val)
                disp_val = int(f) if f.is_integer() else f
            except (ValueError, TypeError):
                disp_val = val
            v_str = str(val).strip()

            sub_label = code_to_lbl.get(v_norm) or code_to_lbl.get(v_str) or code_to_lbl.get(str(disp_val)) or str(disp_val)

            p_col = get_column_letter(col_cursor)
            c_col = get_column_letter(col_cursor + 1)
            ws2.column_dimensions[p_col].width = 13.0
            ws2.column_dimensions[c_col].width = 13.0

            # Row 2: Sub-group header merged (e.g. F2:G2)
            ws2.merge_cells(f"{p_col}2:{c_col}2")
            c_sub = ws2[f"{p_col}2"]
            c_sub.value = sub_label
            c_sub.font = font_calibri
            c_sub.fill = c_fill
            c_sub.alignment = align_wrap
            ws2[f"{p_col}2"].border = border_thin
            ws2[f"{c_col}2"].border = border_thin
            ws2[f"{c_col}2"].fill = c_fill

            cut_subgroups.append({
                'label': sub_label,
                'val': disp_val,
                'raw_val': v_norm,
                'pct_col': p_col,
                'cnt_col': c_col
            })
            col_cursor += 2

        end_col_let = get_column_letter(col_cursor - 1)

        # Row 1: Cut Variable Header merged across all sub-groups
        ws2.merge_cells(f"{start_col_let}1:{end_col_let}1")
        c_cut_top = ws2[f"{start_col_let}1"]
        c_cut_top.value = c_label
        c_cut_top.font = font_calibri
        c_cut_top.fill = c_fill
        c_cut_top.alignment = align_wrap

        for c_num in range(openpyxl.utils.column_index_from_string(start_col_let), col_cursor):
            c_let = get_column_letter(c_num)
            ws2[f"{c_let}1"].border = border_thin
            ws2[f"{c_let}1"].fill = c_fill

        all_cuts_info.append({
            'key': c_k,
            'label': c_label,
            'subgroups': cut_subgroups,
            'fill': c_fill
        })

    # =========================================================================
    # FAST PRE-AGGREGATION FOR O(1) CELL POPULATION
    # =========================================================================
    cut_keys = [c['key'] for c in all_cuts_info]
    
    # overall_counts[k][v] = count
    # cut_counts[k][v][(cut_k, s_val)] = count
    # question_bases[k] = valid count
    # cut_bases[k][(cut_k, s_val)] = valid count
    
    overall_counts = defaultdict(Counter)
    cut_counts = defaultdict(lambda: defaultdict(Counter))
    question_bases = Counter()
    cut_bases = defaultdict(Counter)
    cut_global_bases = defaultdict(Counter)

    for r in rows:
        # Pre-record cut values for this row
        row_cut_vals = {}
        for ck in cut_keys:
            cv = normalize_odk_cell_value(r.get(ck))
            if cv is not None:
                row_cut_vals[ck] = cv
                cut_global_bases[ck][cv] += 1

        for h in selected_headers:
            k = h.get('key')
            v = normalize_odk_cell_value(r.get(k))
            if v is not None:
                question_bases[k] += 1
                overall_counts[k][v] += 1

                for ck, cv in row_cut_vals.items():
                    cut_bases[k][(ck, cv)] += 1
                    cut_counts[k][v][(ck, cv)] += 1

    # =========================================================================
    # Question Tabulation Blocks (starting at Row 5)
    # =========================================================================
    curr_row = 5

    for q_idx, h in enumerate(selected_headers):
        k = h.get('key')
        label = h.get('label') or k
        leaf_code = k.split('/')[-1].split('.')[-1].upper()
        if len(leaf_code) > 12:
            leaf_code = f"Q{q_idx+1}"

        custom_mapping = custom_codebook.get(k) or custom_codebook.get(leaf_code) or custom_codebook.get(k.lower()) or []
        code_to_lbl = {}
        for ch in custom_mapping:
            norm_c = normalize_odk_cell_value(ch.get('code'))
            if norm_c is not None:
                code_to_lbl[norm_c] = str(ch.get('label')).strip()

        # Options from data
        distinct_vals = list(overall_counts[k].keys())
        unique_opts = []
        seen = set()
        for v in distinct_vals:
            norm = normalize_odk_cell_value(v)
            if norm is not None and norm not in seen:
                seen.add(norm)
                unique_opts.append(norm)

        if len(unique_opts) > 40:
            continue

        def sort_opt_key(x):
            try:
                return (0, float(x))
            except (ValueError, TypeError):
                return (1, str(x))

        sorted_opts = sorted(unique_opts, key=sort_opt_key)
        if not sorted_opts and custom_mapping:
            for ch in custom_mapping:
                norm_c = normalize_odk_cell_value(ch.get('code'))
                if norm_c is not None and norm_c not in sorted_opts:
                    sorted_opts.append(norm_c)
            sorted_opts.sort(key=sort_opt_key)

        options = []
        for v in sorted_opts:
            v_norm = normalize_odk_cell_value(v)
            try:
                f = float(v)
                disp_c = int(f) if f.is_integer() else f
            except (ValueError, TypeError):
                disp_c = v
            v_str = str(v).strip()
            lbl = code_to_lbl.get(v_norm) or code_to_lbl.get(v_str) or code_to_lbl.get(str(disp_c)) or str(disp_c)
            options.append((lbl, disp_c, v_norm))

        if not options:
            continue

        # ---------------------------------------------------------------------
        # 1. Question Code Row (B{curr_row})
        # ---------------------------------------------------------------------
        c_code = ws2[f"B{curr_row}"]
        c_code.value = leaf_code
        c_code.font = font_calibri
        c_code.fill = gray_fill
        c_code.alignment = align_c
        c_code.border = border_thin

        # ---------------------------------------------------------------------
        # 2. Base Row (B{curr_row+1})
        # ---------------------------------------------------------------------
        base_row = curr_row + 1
        ws2[f"B{base_row}"] = 'Base'
        ws2[f"B{base_row}"].font = font_calibri
        ws2[f"B{base_row}"].alignment = align_c

        overall_base = question_bases[k] or data_count
        ws2.merge_cells(f"D{base_row}:E{base_row}")
        c_ov_base = ws2[f"D{base_row}"]
        c_ov_base.value = overall_base
        c_ov_base.font = font_calibri
        c_ov_base.alignment = align_c
        ws2[f"D{base_row}"].border = border_thin
        ws2[f"E{base_row}"].border = border_thin

        # Sub-group Bases
        for c_info in all_cuts_info:
            cut_k = c_info['key']
            for sub in c_info['subgroups']:
                p_col = sub['pct_col']
                c_col = sub['cnt_col']
                s_val = normalize_odk_cell_value(sub['raw_val'])
                s_base = cut_bases[k].get((cut_k, s_val)) or cut_global_bases[cut_k].get(s_val) or 0
                sub['current_base'] = s_base

                ws2.merge_cells(f"{p_col}{base_row}:{c_col}{base_row}")
                c_sb = ws2[f"{p_col}{base_row}"]
                c_sb.value = s_base
                c_sb.font = font_calibri
                c_sb.alignment = align_c
                ws2[f"{p_col}{base_row}"].border = border_thin
                ws2[f"{c_col}{base_row}"].border = border_thin

        # ---------------------------------------------------------------------
        # 3. Question Text Row (B{curr_row+2})
        # ---------------------------------------------------------------------
        q_row = curr_row + 2
        c_q = ws2[f"B{q_row}"]
        c_q.value = label
        c_q.font = font_calibri
        c_q.fill = gray_fill
        c_q.alignment = align_wrap
        c_q.border = border_thin
        ws2.row_dimensions[q_row].height = 40 if len(str(label)) > 45 else 22

        for col_l, sym in [('D', '%'), ('E', '#')]:
            cell = ws2[f"{col_l}{q_row}"]
            cell.value = sym
            cell.font = font_calibri
            cell.fill = gray_fill
            cell.alignment = align_c
            cell.border = border_thin

        for c_info in all_cuts_info:
            for sub in c_info['subgroups']:
                p_col = sub['pct_col']
                c_col = sub['cnt_col']
                ws2[f"{p_col}{q_row}"] = '%'
                ws2[f"{p_col}{q_row}"].font = font_calibri
                ws2[f"{p_col}{q_row}"].fill = gray_fill
                ws2[f"{p_col}{q_row}"].alignment = align_c
                ws2[f"{p_col}{q_row}"].border = border_thin

                ws2[f"{c_col}{q_row}"] = '#'
                ws2[f"{c_col}{q_row}"].font = font_calibri
                ws2[f"{c_col}{q_row}"].fill = gray_fill
                ws2[f"{c_col}{q_row}"].alignment = align_c
                ws2[f"{c_col}{q_row}"].border = border_thin

        # ---------------------------------------------------------------------
        # 4. Option Rows
        # ---------------------------------------------------------------------
        first_opt_row = q_row + 1
        num_options = len(options)

        is_numeric_scale = True
        scale_ratings = []

        for o_idx, (opt_lbl, disp_c, raw_v) in enumerate(options):
            r_num = first_opt_row + o_idx

            cB = ws2[f"B{r_num}"]
            cB.value = opt_lbl
            cB.font = font_calibri
            cB.alignment = align_r
            if o_idx == 0:
                cB.border = border_opt_first
            elif o_idx == num_options - 1:
                cB.border = border_opt_last

            cC = ws2[f"C{r_num}"]
            cC.value = disp_c
            cC.font = font_calibri
            cC.alignment = align_c
            if o_idx == 0:
                cC.border = border_opt_first
            elif o_idx == num_options - 1:
                cC.border = border_opt_last

            v_norm = normalize_odk_cell_value(raw_v)
            ov_cnt = overall_counts[k].get(v_norm, 0)
            ov_pct = (ov_cnt / overall_base) if overall_base > 0 else 0

            cD = ws2[f"D{r_num}"]
            cD.value = ov_pct
            cD.font = font_calibri
            cD.number_format = '0%'
            cD.alignment = align_c
            cD.border = border_thin

            cE = ws2[f"E{r_num}"]
            cE.value = ov_cnt
            cE.font = font_calibri
            cE.alignment = align_c
            cE.border = border_thin

            try:
                num_code = float(disp_c)
                scale_ratings.append((num_code, ov_cnt, {}))
            except (ValueError, TypeError):
                is_numeric_scale = False

            for c_info in all_cuts_info:
                cut_k = c_info['key']
                for sub in c_info['subgroups']:
                    p_col = sub['pct_col']
                    c_col = sub['cnt_col']
                    s_val = normalize_odk_cell_value(sub['raw_val'])
                    s_base = sub.get('current_base', 0)

                    s_cnt = cut_counts[k][v_norm].get((cut_k, s_val), 0)
                    s_pct = (s_cnt / s_base) if s_base > 0 else 0

                    if is_numeric_scale and scale_ratings:
                        scale_ratings[-1][2][p_col] = (s_cnt, s_base)

                    ws2[f"{p_col}{r_num}"] = s_pct
                    ws2[f"{p_col}{r_num}"].font = font_calibri
                    ws2[f"{p_col}{r_num}"].number_format = '0%'
                    ws2[f"{p_col}{r_num}"].alignment = align_c
                    ws2[f"{p_col}{r_num}"].border = border_thin

                    ws2[f"{c_col}{r_num}"] = s_cnt
                    ws2[f"{c_col}{r_num}"].font = font_calibri
                    ws2[f"{c_col}{r_num}"].alignment = align_c
                    ws2[f"{c_col}{r_num}"].border = border_thin

        last_row = first_opt_row + num_options - 1

        # ---------------------------------------------------------------------
        # 5. Rating Scale Summaries (Mean, Top 2 boxes, NPS)
        # ---------------------------------------------------------------------
        if is_numeric_scale and len(scale_ratings) in (5, 10, 11):
            codes_list = [sr[0] for sr in scale_ratings]
            
            # Case A: 5-point scale (1, 2, 3, 4, 5)
            if sorted(codes_list) == [1.0, 2.0, 3.0, 4.0, 5.0]:
                mean_r = last_row + 2
                top2_r = mean_r + 1

                ws2[f"B{mean_r}"] = 'Mean'
                ws2[f"B{mean_r}"].font = font_calibri
                ws2[f"B{mean_r}"].alignment = align_r

                tot_score = sum(sr[0] * sr[1] for sr in scale_ratings)
                ov_mean = (tot_score / overall_base) if overall_base > 0 else 0
                ws2[f"D{mean_r}"] = round(ov_mean, 2)
                ws2[f"D{mean_r}"].font = font_calibri
                ws2[f"D{mean_r}"].alignment = align_c

                ws2[f"B{top2_r}"] = 'Top 2 boxes'
                ws2[f"B{top2_r}"].font = font_calibri
                ws2[f"B{top2_r}"].alignment = align_r

                top2_cnt = sum(sr[1] for sr in scale_ratings if sr[0] in (4.0, 5.0))
                ov_top2 = (top2_cnt / overall_base) if overall_base > 0 else 0
                ws2[f"D{top2_r}"] = ov_top2
                ws2[f"D{top2_r}"].font = font_calibri
                ws2[f"D{top2_r}"].number_format = '0%'
                ws2[f"D{top2_r}"].alignment = align_c

                for c_info in all_cuts_info:
                    for sub in c_info['subgroups']:
                        p_col = sub['pct_col']
                        s_base = sub.get('current_base', 0)
                        s_tot_score = sum(sr[0] * sr[2].get(p_col, (0, 0))[0] for sr in scale_ratings)
                        s_mean = (s_tot_score / s_base) if s_base > 0 else 0
                        ws2[f"{p_col}{mean_r}"] = round(s_mean, 2)
                        ws2[f"{p_col}{mean_r}"].font = font_calibri
                        ws2[f"{p_col}{mean_r}"].alignment = align_c

                        s_top2_cnt = sum(sr[2].get(p_col, (0, 0))[0] for sr in scale_ratings if sr[0] in (4.0, 5.0))
                        s_top2 = (s_top2_cnt / s_base) if s_base > 0 else 0
                        ws2[f"{p_col}{top2_r}"] = s_top2
                        ws2[f"{p_col}{top2_r}"].font = font_calibri
                        ws2[f"{p_col}{top2_r}"].number_format = '0%'
                        ws2[f"{p_col}{top2_r}"].alignment = align_c

                last_row = top2_r

            # Case B: 0-10 or 1-10 NPS Scale
            elif len(codes_list) in (10, 11) and (sorted(codes_list) == [float(i) for i in range(11)] or sorted(codes_list) == [float(i) for i in range(1, 11)]):
                mean_r = last_row + 2
                det_r = mean_r + 1
                pas_r = det_r + 1
                pro_r = pas_r + 1
                nps_r = pro_r + 1

                for r_n, name in [(mean_r, 'Mean'), (det_r, 'Detractors'), (pas_r, 'Passive'), (pro_r, 'Promoter'), (nps_r, 'Net Promoter Score (NPS)')]:
                    ws2[f"B{r_n}"] = name
                    ws2[f"B{r_n}"].font = font_calibri
                    ws2[f"B{r_n}"].alignment = align_r

                tot_score = sum(sr[0] * sr[1] for sr in scale_ratings)
                ws2[f"D{mean_r}"] = round(tot_score / overall_base, 2) if overall_base > 0 else 0
                ws2[f"D{mean_r}"].font = font_calibri
                ws2[f"D{mean_r}"].alignment = align_c

                det_cnt = sum(sr[1] for sr in scale_ratings if sr[0] <= 6.0)
                pas_cnt = sum(sr[1] for sr in scale_ratings if sr[0] in (7.0, 8.0))
                pro_cnt = sum(sr[1] for sr in scale_ratings if sr[0] >= 9.0)

                d_pct = det_cnt / overall_base if overall_base > 0 else 0
                p_pct = pas_cnt / overall_base if overall_base > 0 else 0
                pr_pct = pro_cnt / overall_base if overall_base > 0 else 0
                nps = pr_pct - d_pct

                for r_n, val in [(det_r, d_pct), (pas_r, p_pct), (pro_r, pr_pct), (nps_r, nps)]:
                    ws2[f"D{r_n}"] = val
                    ws2[f"D{r_n}"].font = font_calibri
                    ws2[f"D{r_n}"].number_format = '0%'
                    ws2[f"D{r_n}"].alignment = align_c

                for c_info in all_cuts_info:
                    for sub in c_info['subgroups']:
                        p_col = sub['pct_col']
                        s_base = sub.get('current_base', 0)
                        s_tot = sum(sr[0] * sr[2].get(p_col, (0, 0))[0] for sr in scale_ratings)
                        ws2[f"{p_col}{mean_r}"] = round(s_tot / s_base, 2) if s_base > 0 else 0
                        ws2[f"{p_col}{mean_r}"].font = font_calibri
                        ws2[f"{p_col}{mean_r}"].alignment = align_c

                        s_det = sum(sr[2].get(p_col, (0, 0))[0] for sr in scale_ratings if sr[0] <= 6.0) / s_base if s_base > 0 else 0
                        s_pas = sum(sr[2].get(p_col, (0, 0))[0] for sr in scale_ratings if sr[0] in (7.0, 8.0)) / s_base if s_base > 0 else 0
                        s_pro = sum(sr[2].get(p_col, (0, 0))[0] for sr in scale_ratings if sr[0] >= 9.0) / s_base if s_base > 0 else 0
                        s_nps = s_pro - s_det

                        for r_n, val in [(det_r, s_det), (pas_r, s_pas), (pro_r, s_pro), (nps_r, s_nps)]:
                            ws2[f"{p_col}{r_n}"] = val
                            ws2[f"{p_col}{r_n}"].font = font_calibri
                            ws2[f"{p_col}{r_n}"].number_format = '0%'
                            ws2[f"{p_col}{r_n}"].alignment = align_c

                last_row = nps_r

        curr_row = last_row + 3

    return wb

if __name__ == '__main__':
    # Test with reference data
    import time
    t0 = time.time()
    wb_ref = openpyxl.load_workbook(r'C:\Users\HP\Desktop\DP-Automation\BE\reference_tabulation.xlsx', data_only=True)
    ws_ref_db = wb_ref['Database']

    headers = []
    for c in range(2, ws_ref_db.max_column + 1):
        val = ws_ref_db.cell(1, c).value
        headers.append({'key': f'col_{c}', 'label': val})

    rows = []
    for r in range(2, ws_ref_db.max_row + 1):
        row_data = {}
        for c in range(2, ws_ref_db.max_column + 1):
            row_data[f'col_{c}'] = ws_ref_db.cell(r, c).value
        rows.append(row_data)

    print(f'Loaded {len(rows)} rows from DB in {time.time()-t0:.2f}s')

    t1 = time.time()
    gen_wb = build_tabulation_workbook('Test_Survey', headers, rows)
    gen_out = r'C:\Users\HP\Desktop\DP-Automation\BE\generated_test_tabulation.xlsx'
    gen_wb.save(gen_out)
    print(f'Generated workbook in {time.time()-t1:.2f}s!')

    ws_gen = gen_wb['Tabulation']
    print('Generated Tabulation dimensions:', ws_gen.dimensions)
    print('Row 1 Overall:', ws_gen['D1'].value, 'F1:', ws_gen['F1'].value)
    print('Row 2 F2:', ws_gen['F2'].value, 'H2:', ws_gen['H2'].value)
    print('Row 6 Base:', ws_gen['B6'].value, 'Overall Base:', ws_gen['D6'].value, 'Male Base:', ws_gen['F6'].value)
    print('Row 7 Header:', ws_gen['B7'].value, ws_gen['D7'].value, ws_gen['E7'].value)
    print('Row 8 Male:', ws_gen['B8'].value, 'Code:', ws_gen['C8'].value, 'Pct:', ws_gen['D8'].value, 'Cnt:', ws_gen['E8'].value)
