import os
import json
import re
import requests
from hashlib import sha256
from collections.abc import Mapping
from django.conf import settings
from django.core import signing
from django.http import HttpResponse
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from .odk_client import OdkError, TIMEOUT, get_session, get_collection, request_json, request_response
from .models import FormData, ArchivedExport
from .persistence import load_form_settings, save_form_settings, snapshot_headers
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from .header_translation import normalize_jar_midpoint_label, translate_headers_batch, translate_response_codebook

ODK_BASE_URL = os.environ.get('ODK_BASE_URL', '').rstrip('/')
ODK_EMAIL = os.environ.get('ODK_EMAIL', '')
ODK_PASSWORD = os.environ.get('ODK_PASSWORD', '')

def get_odk_session():
    return get_session(ODK_BASE_URL, ODK_EMAIL, ODK_PASSWORD)


@api_view(['GET'])
@permission_classes([AllowAny])
def get_odk_projects(request):
    search_query = (request.GET.get('search') or request.GET.get('q') or '').strip()
    limit_param = request.GET.get('limit')
    offset_param = request.GET.get('offset', '0')

    source = "live_odk"
    token, _ = get_odk_session()
    all_projects = get_collection(
        f"{ODK_BASE_URL}/v1/projects", token,
        operation='loading projects', extended_metadata=True,
    )
    all_projects = [
        {**project, 'forms_count': project.get('forms')}
        for project in all_projects
    ]

    # 1. Server-side Search Filtering
    if search_query:
        q_lower = search_query.lower()
        filtered = [
            p for p in all_projects
            if q_lower in str(p.get('name', '')).lower()
            or q_lower in str(p.get('description', '')).lower()
            or q_lower in str(p.get('id', ''))
        ]
    else:
        filtered = all_projects

    total_count = len(all_projects)
    filtered_count = len(filtered)

    # 2. Server-side Pagination
    if limit_param is not None and str(limit_param).lower() != 'all':
        try:
            limit = max(1, int(limit_param))
        except (ValueError, TypeError):
            limit = 8
        try:
            offset = max(0, int(offset_param))
        except (ValueError, TypeError):
            offset = 0

        paged = filtered[offset : offset + limit]
        has_more = (offset + len(paged)) < filtered_count
    else:
        limit = filtered_count
        offset = 0
        paged = filtered
        has_more = False

    return Response({
        "source": source,
        "projects": paged,
        "total": total_count,
        "filtered_total": filtered_count,
        "offset": offset,
        "limit": limit,
        "has_more": has_more,
        "search": search_query
    })

@api_view(['GET'])
@permission_classes([AllowAny])
def get_odk_forms(request, project_id):
    project_id = int(project_id)
    search_query = (request.GET.get('search') or request.GET.get('q') or '').strip()
    limit_param = request.GET.get('limit')
    offset_param = request.GET.get('offset', '0')

    source = "live_odk"
    token, _ = get_odk_session()
    raw_forms = get_collection(
        f"{ODK_BASE_URL}/v1/projects/{project_id}/forms", token,
        operation='loading forms', extended_metadata=True,
    )

    # Normalize forms so that 'id', 'xml_form_id', and 'xmlFormId' are GUARANTEED present
    normalized_forms = []
    for f in raw_forms:
        fid = f.get('id') or f.get('xmlFormId') or f.get('xml_form_id') or 'form_1'
        xml_id = f.get('xmlFormId') or f.get('xml_form_id') or fid
        f_norm = dict(f)
        f_norm['id'] = fid
        f_norm['xml_form_id'] = xml_id
        f_norm['xmlFormId'] = xml_id
        f_norm['name'] = f.get('name') or xml_id
        f_norm['submissions_count'] = f.get('submissions')
        normalized_forms.append(f_norm)

    # 1. Server-side Search Filtering
    if search_query:
        q_lower = search_query.lower()
        filtered = [
            f for f in normalized_forms
            if q_lower in str(f.get('name', '')).lower()
            or q_lower in str(f.get('xml_form_id', '')).lower()
            or q_lower in str(f.get('version', '')).lower()
            or q_lower in str(f.get('state', '')).lower()
        ]
    else:
        filtered = normalized_forms

    total_count = len(normalized_forms)
    filtered_count = len(filtered)

    # 2. Server-side Pagination
    if limit_param is not None and str(limit_param).lower() != 'all':
        try:
            limit = max(1, int(limit_param))
        except (ValueError, TypeError):
            limit = 8
        try:
            offset = max(0, int(offset_param))
        except (ValueError, TypeError):
            offset = 0

        paged = filtered[offset : offset + limit]
        has_more = (offset + len(paged)) < filtered_count
    else:
        limit = filtered_count
        offset = 0
        paged = filtered
        has_more = False

    return Response({
        "source": source,
        "project_id": project_id,
        "forms": paged,
        "total": total_count,
        "filtered_total": filtered_count,
        "offset": offset,
        "limit": limit,
        "has_more": has_more,
        "search": search_query
    })

def flatten_odk_dict(d, parent_key='', sep='/'):
    """
    Recursively flattens nested ODK submission dictionaries with zero intermediate
    list allocations and fast direct dict population.
    """
    result = {}
    if not isinstance(d, dict):
        return result

    def _flatten(sub_dict, prefix):
        for k, v in sub_dict.items():
            slash_key = f"{prefix}{sep}{k}" if prefix else k
            if isinstance(v, dict):
                _flatten(v, slash_key)
            elif isinstance(v, list):
                if v and isinstance(v[0], dict):
                    rep = f"[{len(v)} records]"
                else:
                    rep = ", ".join(str(x) for x in v) if v else ""
                result[slash_key] = rep
                if k not in result:
                    result[k] = rep
            else:
                result[slash_key] = v
                if k not in result or (result[k] is None and v is not None):
                    result[k] = v

    _flatten(d, parent_key)
    return result

def fetch_odata_collection_chunked(base_url, token, batch_size=2000, timeout=TIMEOUT, max_workers=4):
    """Fetch all live OData pages; never return a partial dataset on failure."""
    from concurrent.futures import ThreadPoolExecutor

    def page(url):
        data = request_json('get', url, operation='loading ODK records', timeout=timeout,
                            headers={"Authorization": f"Bearer {token}"})
        if not isinstance(data, dict) or not isinstance(data.get('value'), list):
            raise OdkError('ODK Central returned invalid OData records.', 'odk_invalid_response')
        return data

    data = page(f"{base_url}?%24top={batch_size}&%24skip=0&%24count=true")
    first = data['value']
    count = data.get('@odata.count')
    if count is not None:
        count = int(count)
        if count > len(first) and first:
            offsets = list(range(len(first), count, batch_size))
            def chunk(offset):
                return page(f"{base_url}?%24top={batch_size}&%24skip={offset}")['value']
            with ThreadPoolExecutor(max_workers=min(max_workers, len(offsets))) as executor:
                rows = first + [row for part in executor.map(chunk, offsets) for row in part]
            if len(rows) != count:
                raise OdkError('ODK Central returned an incomplete dataset. Please retry.', 'odk_incomplete_data')
            return rows
        if count > len(first):
            raise OdkError('ODK Central returned an incomplete dataset. Please retry.', 'odk_incomplete_data')
        return first
    rows = list(first)
    while data.get('@odata.nextLink'):
        from urllib.parse import urljoin, urlsplit
        next_url = urljoin(base_url, data['@odata.nextLink'])
        if urlsplit(next_url).netloc != urlsplit(base_url).netloc:
            raise OdkError('ODK Central returned an invalid next-page link.', 'odk_invalid_response')
        data = page(next_url)
        if not data['value']:
            raise OdkError('ODK Central returned an incomplete dataset. Please retry.', 'odk_incomplete_data')
        rows.extend(data['value'])
    return rows

FORM_QUESTIONNAIRE_CACHE = {}

def _save_project_exported_file(project_id, form_id, form_name, excel_bytes, payload, safe_filename, is_cleaned=False):
    import uuid
    now = timezone.now()
    file_id = f"exp_{int(now.timestamp())}_{uuid.uuid4().hex[:6]}"
    simulation = payload.get('linkage_simulation')
    prefix = "Simulated_Tabulation" if simulation else ("Cleaned_Tabulation" if is_cleaned else "Tabulation")
    display_filename = f"{prefix}_{safe_filename}_{now.strftime('%Y%m%d_%H%M%S')}.xlsx"
    size_bytes = len(excel_bytes)
    size_str = f"{size_bytes / 1024:.1f} KB" if size_bytes < 1024 * 1024 else f"{size_bytes / (1024 * 1024):.2f} MB"
    records = payload.get('rows', [])
    headers = payload.get('selected_headers', [])
    banner_cuts = payload.get('banner_cuts', [])
    styling = payload.get('excel_styling', {})

    snapshot_data = {
        "file_id": file_id,
        "filename": display_filename,
        "created_at": now.isoformat(),
        "project_id": project_id,
        "form_id": form_id,
        "form_name": form_name or safe_filename,
        "file_size": size_str,
        "file_size_bytes": size_bytes,
        "records_count": len(records),
        "row_reductions": payload.get('row_reductions', []),
        "questions_count": len(headers),
        "banner_cuts": banner_cuts,
        "styling": styling,
        "is_cleaned": is_cleaned,
        "rows": records,
        "selected_headers": headers,
        "ordered_header_keys": payload.get('ordered_header_keys', []),
        "all_headers": payload.get('all_headers', []),
        "custom_codebook": payload.get('custom_codebook', {}),
        "survey_codebook": payload.get('survey_codebook', {}),
        "sample_product_codes": payload.get('sample_product_codes'),
        "custom_header_labels": payload.get('custom_header_labels', {}),
        "question_metrics": payload.get('question_metrics', {}),
        "cut_ranges": payload.get('cut_ranges', {}),
        "tabulation_groups": payload.get('tabulation_groups', []),
        "database_groups": payload.get('database_groups'),
        "database_column_order": payload.get('database_column_order', []),
        "header_rotations": payload.get('header_rotations'),
        "external_screener": payload.get('external_screener'),
        "screener_match_summary": payload.get('screener_match_summary'),
        "outsource_column_placement": payload.get('outsource_column_placement', 'end'),
        "outsource_data": payload.get('outsource_data')
    }

    summary_entry = {
        "file_id": file_id,
        "filename": display_filename,
        "created_at": now.isoformat(),
        "project_id": project_id,
        "form_id": form_id,
        "form_name": form_name or safe_filename,
        "file_size": size_str,
        "file_size_bytes": size_bytes,
        "records_count": len(records),
        "questions_count": len(headers),
        "banner_cuts": banner_cuts,
        "styling": styling,
        "is_cleaned": is_cleaned
    }
    if payload.get('linkage_history') or simulation:
        source = payload['linkage_source']
        summary_entry.update(is_simulation=bool(simulation), linkage_source=source)
        snapshot_data.update(
            linkage_history=payload.get('linkage_history', []),
            linkage_simulation=simulation,
            linkage_source=source,
        )
    with transaction.atomic():
        # Lock the project record so concurrent exports respect archive capacity.
        project_form, _ = FormData.objects.get_or_create(project_id=project_id, form_id=form_id)
        FormData.objects.select_for_update().get(pk=project_form.pk)
        ArchivedExport.objects.create(
            file_id=file_id, project_id=project_id, form_id=form_id,
            summary=summary_entry, snapshot=snapshot_data, headers=snapshot_headers(snapshot_data),
            content=excel_bytes, created_at=now,
        )
        archive = list(ArchivedExport.objects.filter(project_id=project_id).values_list('pk', 'summary'))
        retained = {pk for pk, _ in archive[:20]}
        for pk, summary in archive:
            if pk in retained and summary.get('linkage_source'):
                retained.add(summary['linkage_source'])
        expired = [pk for pk, _ in archive if pk not in retained]
        if expired:
            ArchivedExport.objects.filter(pk__in=expired).delete()
    return file_id


DEFAULT_RESEARCH_DICTIONARY = {
    'd1': {'1': 'Male', '2': 'Female', 1: 'Male', 2: 'Female'},
    'gender': {'1': 'Male', '2': 'Female', 1: 'Male', 2: 'Female'},
    'd2': {'1': '18-24 years', '2': '25-34 years', '3': '35-44 years', '4': '45+ years'},
    'age': {'1': 'Under 25', '2': '25 - 37 years', '3': '38 - 50 years', '4': '50+ years'},
    's1': {'1': 'Yes', '2': 'No', 1: 'Yes', 2: 'No'},
    's3': {'1': 'Yes', '2': 'No', 1: 'Yes', 2: 'No'},
}

def parse_xform_xml_definition(xml_content, filename=None):
    """
    Parses an XForm XML questionnaire definition (.xml):
      - Extracts itext translation labels (supports default/English and multiple languages)
      - Extracts secondary instances (choice itemsets)
      - Extracts form controls (<select1> for single choice, <select> for multi choice, <input> for questions)
      - Resolves option codes and their human-readable labels
      - Identifies demographic candidate cuts
    Returns unified dictionary matching parse_survey_definition_file:
      {
        "filename": filename,
        "labels": { question_name: question_label },
        "choices": { question_name: [ {"code": code, "label": label}, ... ] },
        "choices_by_list": { list_name: [ {"code": code, "label": label}, ... ] },
        "cuts": [ {"key": q_name, "label": q_label, "count": len(choices), "choices": choices}, ... ],
        "questions_count": int,
        "choices_count": int
      }
    """
    import xml.etree.ElementTree as ET
    import re
    from collections import defaultdict

    if isinstance(xml_content, str):
        xml_bytes = xml_content.encode('utf-8')
    elif hasattr(xml_content, 'read'):
        xml_bytes = xml_content.read()
        if hasattr(xml_content, 'seek'):
            xml_content.seek(0)
    else:
        xml_bytes = xml_content

    filename = filename or 'survey_form.xml'

    def _local(elem):
        t = elem.tag
        return t.split('}')[-1].lower() if '}' in t else t.lower()

    try:
        root = ET.fromstring(xml_bytes)
    except Exception as e:
        print(f"[XML PARSER ERROR] Could not parse XML tree: {e}", flush=True)
        return {
            "filename": filename,
            "labels": {},
            "choices": {},
            "choices_by_list": {},
            "cuts": [],
            "questions_count": 0,
            "choices_count": 0
        }

    # 1. Parse itext translation dictionaries (active + optional English fallback)
    def _build_itext_map(trans_elem):
        t_map = {}
        if trans_elem is None:
            return t_map
        for text_elem in trans_elem:
            if _local(text_elem) == 'text':
                tid = text_elem.get('id')
                if not tid:
                    continue
                val_text = ""
                for v in text_elem:
                    if _local(v) == 'value':
                        txt = (v.text or '').strip()
                        if txt and not txt.startswith('jr://'):
                            val_text = txt
                            break
                if val_text:
                    clean = re.sub(r'<[^>]+>', ' ', val_text).strip()
                    clean = ' '.join(clean.split())
                    t_map[tid] = clean
                    leaf_tid = tid.split('/')[-1]
                    if leaf_tid not in t_map:
                        t_map[leaf_tid] = clean
                    clean_no_slash = tid.lstrip('/')
                    if clean_no_slash not in t_map:
                        t_map[clean_no_slash] = clean
        return t_map

    translations = []
    for elem in root.iter():
        if _local(elem) == 'translation':
            translations.append(elem)

    active_trans = None
    english_trans = None
    if translations:
        for t in translations:
            lang = (t.get('lang') or '').lower()
            if english_trans is None and ('en' in lang.split() or 'english' in lang or '(en)' in lang or lang == 'en'):
                english_trans = t
            if active_trans is None and t.get('default') in ('true()', 'true', '1'):
                active_trans = t
        if active_trans is None:
            for t in translations:
                lang = (t.get('lang') or '').lower()
                if 'en' in lang or 'default' in lang:
                    active_trans = t
                    break
        if active_trans is None:
            active_trans = translations[0]

    itext_map = _build_itext_map(active_trans)
    english_itext_map = _build_itext_map(english_trans)

    def _resolve_label(elem, t_map=None):
        if elem is None:
            return ""
        lookup_map = itext_map if t_map is None else t_map
        ref_attr = elem.get('ref') or elem.get('nodeset') or ""
        if 'jr:itext(' in ref_attr:
            m = re.search(r"jr:itext\(['\"]?([^'\")]+)['\"]?\)", ref_attr)
            if m:
                tid = m.group(1).strip()
                if tid in lookup_map:
                    return lookup_map[tid]
                leaf = tid.split('/')[-1]
                if leaf in lookup_map:
                    return lookup_map[leaf]
                tid_clean = tid.lstrip('/')
                if tid_clean in lookup_map:
                    return lookup_map[tid_clean]
        if t_map is not None:
            return ""
        if elem.text and elem.text.strip():
            clean = re.sub(r'<[^>]+>', ' ', elem.text).strip()
            return ' '.join(clean.split())
        for child in elem:
            if _local(child) == 'value' and child.text and child.text.strip():
                clean = re.sub(r'<[^>]+>', ' ', child.text).strip()
                return ' '.join(clean.split())
        return ""

    # 2. Extract secondary instances (lookup lists for itemsets)
    instances_map = {}
    choices_by_list = defaultdict(list)
    for elem in root.iter():
        if _local(elem) == 'instance':
            inst_id = elem.get('id')
            if inst_id:
                items = []
                for sub in elem.iter():
                    if _local(sub) == 'item':
                        items.append(sub)
                if items:
                    instances_map[inst_id] = items
                    instances_map[inst_id.lower()] = items

                    # Parse choices directly from this instance
                    inst_choices = []
                    for it in items:
                        c_val = ""
                        c_lbl = ""
                        for sub in it:
                            s_tag = _local(sub)
                            if s_tag in ('name', 'value', 'code', 'id'):
                                if not c_val:
                                    c_val = (sub.text or '').strip()
                            elif s_tag in ('label', 'text'):
                                c_lbl = _resolve_label(sub)
                            elif s_tag == 'itextid':
                                tid = (sub.text or '').strip()
                                if tid in itext_map:
                                    c_lbl = itext_map[tid]

                        if c_val != "":
                            inst_choices.append({
                                'code': c_val,
                                'label': c_lbl or c_val
                            })
                    if inst_choices:
                        choices_by_list[inst_id] = inst_choices
                        choices_by_list[inst_id.lower()] = inst_choices

    # 3. Traverse body controls to map question labels and choices
    labels = {}
    english_labels = {}
    question_choices = {}
    english_choices = {}
    question_types = {}

    for elem in root.iter():
        tag = _local(elem)
        ref = elem.get('ref') or elem.get('nodeset')
        if not ref:
            continue

        clean_ref = ref.lstrip('/')
        leaf = ref.split('/')[-1].split('.')[-1]
        short_ref = clean_ref.split('/', 1)[1] if '/' in clean_ref else clean_ref

        lbl_elem = None
        for child in elem:
            if _local(child) == 'label':
                lbl_elem = child
                break

        if lbl_elem is not None:
            lbl_val = _resolve_label(lbl_elem)
            if lbl_val:
                for key_alias in (ref, clean_ref, short_ref, leaf, leaf.lower()):
                    labels[key_alias] = lbl_val
            if english_itext_map:
                eng_val = _resolve_label(lbl_elem, english_itext_map)
                if eng_val:
                    for key_alias in (ref, clean_ref, short_ref, leaf, leaf.lower()):
                        english_labels[key_alias] = eng_val

        if tag in ('select1', 'select'):
            for key_alias in (ref, clean_ref, short_ref, leaf, leaf.lower()):
                question_types[key_alias] = 'select_multiple' if tag == 'select' else 'select_one'
            choices = []
            eng_choice_map = {}

            # A. Inline <item> tags
            for child in elem:
                if _local(child) == 'item':
                    item_val = ""
                    item_lbl = ""
                    item_eng = ""
                    for sub in child:
                        sub_tag = _local(sub)
                        if sub_tag == 'value':
                            item_val = (sub.text or '').strip()
                        elif sub_tag == 'label':
                            item_lbl = _resolve_label(sub)
                            if english_itext_map:
                                item_eng = _resolve_label(sub, english_itext_map)

                    if item_val != "":
                        choices.append({
                            'code': item_val,
                            'label': item_lbl or item_val
                        })
                        if item_eng:
                            eng_choice_map[item_val] = item_eng

            # B. <itemset> referencing secondary instances
            for child in elem:
                if _local(child) == 'itemset':
                    nodeset_attr = child.get('nodeset') or ''
                    inst_id = None
                    m_inst = re.search(r"instance\(['\"]?([^'\")]+)['\"]?\)", nodeset_attr)
                    if m_inst:
                        inst_id = m_inst.group(1).strip()
                    else:
                        parts = nodeset_attr.split('/')
                        if parts:
                            inst_id = parts[0]

                    val_ref = "name"
                    lbl_ref = "label"
                    for isub in child:
                        isub_tag = _local(isub)
                        if isub_tag == 'value':
                            val_ref = (isub.get('ref') or 'name').strip()
                        elif isub_tag == 'label':
                            lbl_ref = (isub.get('ref') or 'label').strip()

                    items = instances_map.get(inst_id) or instances_map.get(inst_id.lower()) if inst_id else None
                    if items:
                        for it in items:
                            code_val = ""
                            lbl_val = ""
                            eng_lbl_val = ""
                            for sub in it:
                                sub_tag = _local(sub)
                                if sub_tag == val_ref.lower() or sub_tag in ('name', 'value', 'code'):
                                    if not code_val:
                                        code_val = (sub.text or '').strip()
                                if sub_tag == lbl_ref.lower() or sub_tag == 'label':
                                    lbl_val = _resolve_label(sub)
                                    if english_itext_map:
                                        eng_lbl_val = _resolve_label(sub, english_itext_map)
                                elif sub_tag == 'itextid':
                                    it_id = (sub.text or '').strip()
                                    if it_id in itext_map:
                                        lbl_val = itext_map[it_id]
                                    if english_itext_map and it_id in english_itext_map:
                                        eng_lbl_val = english_itext_map[it_id]

                            if 'jr:itext(' in lbl_ref:
                                m_it = re.search(r"jr:itext\(([a-zA-Z0-9_]+)\)", lbl_ref)
                                if m_it:
                                    field_name = m_it.group(1).lower()
                                    for sub in it:
                                        if _local(sub) == field_name:
                                            tid = (sub.text or '').strip()
                                            if tid in itext_map:
                                                lbl_val = itext_map[tid]
                                            if english_itext_map and tid in english_itext_map:
                                                eng_lbl_val = english_itext_map[tid]

                            if code_val != "":
                                choices.append({
                                    'code': code_val,
                                    'label': lbl_val or code_val
                                })
                                if eng_lbl_val:
                                    eng_choice_map[code_val] = eng_lbl_val

                        if inst_id:
                            choices_by_list[inst_id] = choices
                            choices_by_list[inst_id.lower()] = choices

            # C. If no inline item or itemset, check instance matching leaf name
            if not choices:
                matched_inst = (
                    choices_by_list.get(leaf) or 
                    choices_by_list.get(leaf.lower()) or 
                    choices_by_list.get(f"{leaf}_list") or
                    choices_by_list.get(f"{leaf.lower()}_list")
                )
                if matched_inst:
                    choices = matched_inst

            if choices:
                for key_alias in (ref, clean_ref, short_ref, leaf, leaf.lower()):
                    question_choices[key_alias] = choices
                    if eng_choice_map:
                        english_choices[key_alias] = eng_choice_map

    # Candidate Cuts Discovery
    candidate_cuts = []
    seen_cut_keys = set()
    demog_terms = ['gender', 'age', 'region', 'department', 'dept', 'tenure', 'city', 'area', 'sec', 'zone', 'usership', 'status', 'district', 'province', 'country', 'branch']

    for q_key, opts in question_choices.items():
        clean_key = q_key.split('/')[-1].split('.')[-1]
        if clean_key in seen_cut_keys:
            continue
        if 2 <= len(opts) <= 35:
            seen_cut_keys.add(clean_key)
            q_label = labels.get(q_key) or labels.get(clean_key) or clean_key.replace('_', ' ').title()
            is_priority = any(term in clean_key.lower() for term in demog_terms)
            candidate_cuts.append({
                'key': clean_key,
                'full_key': q_key,
                'label': q_label,
                'count': len(opts),
                'choices': opts,
                'is_priority': is_priority
            })

    candidate_cuts.sort(key=lambda x: (not x['is_priority'], len(x['choices'])))

    return {
        "filename": filename or "survey_form.xml",
        "labels": labels,
        "english_labels": english_labels,
        "choices": question_choices,
        "question_types": question_types,
        "english_choices": english_choices,
        "choices_by_list": dict(choices_by_list),
        "cuts": candidate_cuts,
        "questions_count": len(labels),
        "choices_count": sum(len(c) for c in question_choices.values())
    }

def parse_survey_definition_file(file_source, filename=None):
    """
    Parses an XLSForm or survey definition file (.xlsx) containing:
      - 'survey' sheet: question name, label, and type (e.g. select_one list_name)
      - 'choices' sheet: list_name, name (code), and label (meaning)
    Also supports generic choice templates (e.g. columns with variable, code, meaning).
    Returns:
      {
        "filename": filename,
        "labels": { question_name: question_label },
        "choices": { question_name: [ {"code": code, "label": label}, ... ] },
        "choices_by_list": { list_name: [ {"code": code, "label": label}, ... ] },
        "cuts": [ {"key": q_name, "label": q_label, "count": len(choices), "choices": choices}, ... ],
        "questions_count": int,
        "choices_count": int
      }
    """
    import openpyxl, io, re, os
    from collections import defaultdict

    if isinstance(file_source, (str, bytes)):
        if isinstance(file_source, str):
            filename = filename or os.path.basename(file_source)
            if filename.lower().endswith('.xml') or file_source.strip().startswith('<?xml') or file_source.strip().startswith('<'):
                return parse_xform_xml_definition(file_source, filename=filename)
            wb = openpyxl.load_workbook(file_source, data_only=True)
        else:
            filename = filename or 'survey_form.xlsx'
            if filename.lower().endswith('.xml') or file_source.strip().startswith(b'<?xml') or file_source.strip().startswith(b'<'):
                return parse_xform_xml_definition(file_source, filename=filename)
            wb = openpyxl.load_workbook(io.BytesIO(file_source), data_only=True)
    else:
        file_bytes = file_source.read()
        if hasattr(file_source, 'name') and not filename:
            filename = file_source.name
        filename = filename or 'survey_form.xlsx'
        if filename.lower().endswith('.xml') or file_bytes.strip().startswith(b'<?xml') or file_bytes.strip().startswith(b'<'):
            return parse_xform_xml_definition(file_bytes, filename=filename)
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
        if hasattr(file_source, 'seek'):
            file_source.seek(0)

    filename = filename or 'survey_form.xlsx'

    sheetnames_lower = {str(name).lower().strip(): name for name in wb.sheetnames}
    survey_sheet_name = (
        sheetnames_lower.get('survey') or
        sheetnames_lower.get('questions') or
        sheetnames_lower.get('form') or
        sheetnames_lower.get('questionnaire') or
        sheetnames_lower.get('sheet1')
    )
    choices_sheet_name = (
        sheetnames_lower.get('choices') or
        sheetnames_lower.get('options') or
        sheetnames_lower.get('codebook') or
        sheetnames_lower.get('choice') or
        sheetnames_lower.get('sheet2')
    )

    questions = {}
    labels = {}
    english_labels = {}
    q_to_list = {}

    if survey_sheet_name:
        ws_s = wb[survey_sheet_name]
        rows = list(ws_s.iter_rows(values_only=True))
        if rows:
            header_row_idx = 0
            for r_i, r in enumerate(rows[:5]):
                r_lower = [str(c or '').strip().lower() for c in r]
                if any(t in r_lower for t in ['name', 'variable', 'question', 'type', 'label']):
                    header_row_idx = r_i
                    break

            headers = [str(c or '').strip().lower() for c in rows[header_row_idx]]
            name_idx = -1
            label_idx = -1
            eng_label_idx = -1
            type_idx = -1
            for idx, h in enumerate(headers):
                if h in ('name', 'variable', 'question', 'qname', 'key') or (name_idx == -1 and h.startswith('name')):
                    name_idx = idx
                elif eng_label_idx == -1 and 'label' in h and ('english' in h or '::en' in h or '(en)' in h or h.endswith('_en')):
                    eng_label_idx = idx
                    if label_idx == -1:
                        label_idx = idx
                elif h in ('label', 'question_text', 'question text', 'text', 'description') or (label_idx == -1 and (h.startswith('label') or 'label' in h)):
                    label_idx = idx
                elif h in ('type', 'question_type') or (type_idx == -1 and h.startswith('type')):
                    type_idx = idx

            for row in rows[header_row_idx + 1:]:
                if not row or len(row) <= max(name_idx, 0):
                    continue
                q_name = str(row[name_idx] or '').strip() if name_idx >= 0 and len(row) > name_idx else ''
                if not q_name or q_name.lower() in ('name', 'variable', 'question'):
                    continue

                q_lbl = str(row[label_idx] or '').strip() if label_idx >= 0 and len(row) > label_idx else q_name
                q_lbl = re.sub(r'<[^>]+>', ' ', q_lbl).strip()
                q_lbl = ' '.join(q_lbl.split()) or q_name

                eng_lbl = str(row[eng_label_idx] or '').strip() if eng_label_idx >= 0 and len(row) > eng_label_idx else ''
                eng_lbl = ' '.join(re.sub(r'<[^>]+>', ' ', eng_lbl).split()).strip()

                q_type = str(row[type_idx] or '').strip() if type_idx >= 0 and len(row) > type_idx else ''
                list_name = ''
                if q_type.startswith('select_one') or q_type.startswith('select_multiple'):
                    parts = q_type.split(None, 1)
                    if len(parts) > 1:
                        list_name = parts[1].strip()

                questions[q_name] = {
                    'name': q_name,
                    'label': q_lbl,
                    'type': q_type,
                    'list_name': list_name
                }
                leaf = q_name.split('/')[-1].split('.')[-1]
                for key_alias in (q_name, q_name.lower(), leaf, leaf.lower()):
                    labels[key_alias] = q_lbl
                    if eng_lbl:
                        english_labels[key_alias] = eng_lbl
                if list_name:
                    q_to_list[q_name] = list_name
                    q_to_list[q_name.lower()] = list_name
                    q_to_list[leaf] = list_name
                    q_to_list[leaf.lower()] = list_name

    choices_by_list = defaultdict(list)
    eng_choices_by_list = defaultdict(dict)
    if choices_sheet_name:
        ws_c = wb[choices_sheet_name]
        c_rows = list(ws_c.iter_rows(values_only=True))
        if c_rows:
            header_row_idx = 0
            for r_i, r in enumerate(c_rows[:5]):
                r_lower = [str(c or '').strip().lower() for c in r]
                if any(t in r_lower for t in ['list_name', 'list name', 'listname', 'name', 'code', 'label', 'value', 'meaning']):
                    header_row_idx = r_i
                    break

            c_headers = [str(c or '').strip().lower() for c in c_rows[header_row_idx]]
            list_idx = -1
            code_idx = -1
            clabel_idx = -1
            eng_clabel_idx = -1
            for idx, h in enumerate(c_headers):
                if h in ('list_name', 'list name', 'listname', 'question', 'variable', 'qname'):
                    list_idx = idx
                elif h in ('name', 'value', 'code', 'val', 'id', 'response code'):
                    code_idx = idx
                elif eng_clabel_idx == -1 and ('label' in h or 'meaning' in h) and ('english' in h or '::en' in h or '(en)' in h or h.endswith('_en')):
                    eng_clabel_idx = idx
                    if clabel_idx == -1:
                        clabel_idx = idx
                elif h in ('label', 'meaning', 'text', 'description', 'code meaning / label', 'code meaning'):
                    clabel_idx = idx
                elif clabel_idx == -1 and ('label' in h or 'meaning' in h):
                    clabel_idx = idx

            for row in c_rows[header_row_idx + 1:]:
                if not row:
                    continue
                lname = str(row[list_idx] or '').strip() if list_idx >= 0 and len(row) > list_idx else ''
                code_raw = row[code_idx] if code_idx >= 0 and len(row) > code_idx else None
                clbl = str(row[clabel_idx] or '').strip() if clabel_idx >= 0 and len(row) > clabel_idx else ''
                eng_clbl = str(row[eng_clabel_idx] or '').strip() if eng_clabel_idx >= 0 and len(row) > eng_clabel_idx else ''

                if not lname or code_raw is None or str(code_raw).strip() == '':
                    continue
                if lname.lower() in ('list_name', 'list name', 'variable', 'header key') or str(code_raw).lower() in ('name', 'code', 'response code'):
                    continue

                try:
                    f = float(code_raw)
                    disp_code = int(f) if f.is_integer() else f
                except (ValueError, TypeError):
                    disp_code = str(code_raw).strip()

                clbl = re.sub(r'<[^>]+>', ' ', clbl).strip()
                clbl = ' '.join(clbl.split()) or str(disp_code)
                eng_clbl = ' '.join(re.sub(r'<[^>]+>', ' ', eng_clbl).split()).strip()

                if not any(item['code'] == disp_code for item in choices_by_list[lname]):
                    choices_by_list[lname].append({
                        'code': disp_code,
                        'label': clbl
                    })
                if eng_clbl:
                    eng_choices_by_list[lname][str(disp_code)] = eng_clbl

    question_choices = {}
    english_choices = {}
    for q_name, q_info in questions.items():
        lname = q_info.get('list_name')
        c_list = (
            choices_by_list.get(lname) or 
            choices_by_list.get(lname.lower()) if lname else None
        )
        if not c_list:
            c_list = choices_by_list.get(q_name) or choices_by_list.get(q_name.lower())
        if not c_list:
            leaf = q_name.split('/')[-1].split('.')[-1]
            c_list = choices_by_list.get(leaf) or choices_by_list.get(leaf.lower())

        eng_map = (
            eng_choices_by_list.get(lname) or
            (eng_choices_by_list.get(lname.lower()) if lname else None) or
            eng_choices_by_list.get(q_name) or
            eng_choices_by_list.get(q_name.lower())
        )

        if c_list:
            leaf = q_name.split('/')[-1].split('.')[-1]
            for key_alias in (q_name, q_name.lower(), leaf, leaf.lower()):
                question_choices[key_alias] = c_list
                if eng_map:
                    english_choices[key_alias] = eng_map

    for lname, clist in choices_by_list.items():
        if lname not in question_choices:
            question_choices[lname] = clist
            question_choices[lname.lower()] = clist
            if lname in eng_choices_by_list:
                english_choices[lname] = eng_choices_by_list[lname]
                english_choices[lname.lower()] = eng_choices_by_list[lname]

    candidate_cuts = []
    seen_cut_keys = set()
    demog_terms = ['gender', 'age', 'region', 'department', 'dept', 'tenure', 'city', 'area', 'sec', 'zone', 'usership', 'status']

    for q_key, opts in question_choices.items():
        clean_key = q_key.split('/')[-1].split('.')[-1]
        if clean_key in seen_cut_keys:
            continue
        if 2 <= len(opts) <= 35:
            seen_cut_keys.add(clean_key)
            q_label = labels.get(q_key) or labels.get(clean_key) or clean_key.replace('_', ' ').title()
            is_priority = any(term in clean_key.lower() for term in demog_terms)
            candidate_cuts.append({
                'key': clean_key,
                'full_key': q_key,
                'label': q_label,
                'count': len(opts),
                'choices': opts,
                'is_priority': is_priority
            })

    candidate_cuts.sort(key=lambda x: (not x['is_priority'], len(x['choices'])))

    return {
        "filename": filename,
        "labels": labels,
        "english_labels": english_labels,
        "choices": question_choices,
        "question_types": {alias: question['type'] for name, question in questions.items()
                           for alias in (name, name.lower(), name.split('/')[-1].split('.')[-1],
                                         name.split('/')[-1].split('.')[-1].lower())},
        "english_choices": english_choices,
        "choices_by_list": dict(choices_by_list),
        "cuts": candidate_cuts,
        "questions_count": len(labels),
        "choices_count": sum(len(c) for c in question_choices.values())
    }

def get_form_questionnaire_labels(project_id, form_id, token=None):
    """
    Downloads and extracts exact question labels and choices from the form's questionnaire:
    1. Checks XLSForm (.xlsx) 'survey' and 'choices' sheets
    2. Checks XForm XML (.xml) <label> elements and itext translations
    Returns a mapping: { question_name: questionnaire_label }
    """
    cache_key = f"{project_id}_{form_id}"
    if cache_key in FORM_QUESTIONNAIRE_CACHE:
        val = FORM_QUESTIONNAIRE_CACHE[cache_key]
        if isinstance(val, dict) and "labels" in val:
            return val["labels"]
        return val

    stored = FormData.objects.filter(project_id=project_id, form_id=form_id).values_list('questionnaire', flat=True).first()
    if stored:
        FORM_QUESTIONNAIRE_CACHE[cache_key] = stored
        return stored.get('labels', {})

    labels = {}
    import urllib.parse
    import re
    encoded_fid = urllib.parse.quote(str(form_id))
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    # 1. Try downloading the XLSForm questionnaire (.xlsx)
    try:
        r_xlsx = requests.get(
            f"{ODK_BASE_URL}/v1/projects/{project_id}/forms/{encoded_fid}.xlsx",
            headers=headers,
            timeout=TIMEOUT
        )
        if r_xlsx.ok:
            parsed = parse_survey_definition_file(r_xlsx.content, filename=f"{form_id}.xlsx")
            FormData.objects.update_or_create(project_id=project_id, form_id=form_id, defaults={'questionnaire': parsed})
            FORM_QUESTIONNAIRE_CACHE[cache_key] = parsed
            return parsed.get("labels", {})
    except Exception:
        pass

    # 2. Also try XForm XML (.xml) - available for all ODK forms!
    try:
        r_xml = requests.get(
            f"{ODK_BASE_URL}/v1/projects/{project_id}/forms/{encoded_fid}.xml",
            headers=headers,
            timeout=TIMEOUT
        )
        if r_xml.ok:
            parsed = parse_xform_xml_definition(r_xml.content, filename=f"{form_id}.xml")
            FormData.objects.update_or_create(project_id=project_id, form_id=form_id, defaults={'questionnaire': parsed})
            FORM_QUESTIONNAIRE_CACHE[cache_key] = parsed
            return parsed.get("labels", {})
    except Exception as e:
        print(f"[XML FETCH EXCEPTION] Error downloading/parsing XML for {form_id}: {e}", flush=True)

    FORM_QUESTIONNAIRE_CACHE[cache_key] = {
        "filename": f"{form_id}.xml",
        "labels": labels,
        "choices": {},
        "choices_by_list": {},
        "cuts": [],
        "questions_count": len(labels),
        "choices_count": 0
    }
    return labels

FORM_SUBMISSIONS_CACHE = {}


def load_external_screener(project_id, form_id):
    from urllib.parse import quote
    token, _ = get_odk_session()
    url = f"{ODK_BASE_URL}/v1/projects/{project_id}/forms/{quote(str(form_id), safe='')}.svc/Submissions"
    rows = [flatten_odk_dict(row) for row in fetch_odata_collection_chunked(url, token)]
    labels = get_form_questionnaire_labels(project_id, form_id, token)
    definition = FORM_QUESTIONNAIRE_CACHE.get(f'{project_id}_{form_id}') or {}
    keys = list(dict.fromkeys(key for row in rows for key in row if not isinstance(row[key], dict)))
    headers = [{'key': key, 'label': labels.get(key) or labels.get(key.split('/')[-1]) or key,
                'is_metadata': key.startswith(('__', 'meta/')) or key in ('SubmissionDate', 'SubmitterId', 'DeviceId', 'instanceID')}
               for key in keys]
    return {'rows': rows, 'headers': headers, 'choices': definition.get('choices') or {},
            'question_types': definition.get('question_types') or {}}


@api_view(['GET'])
@permission_classes([AllowAny])
def get_external_screener(request, project_id, form_id):
    return Response(load_external_screener(project_id, form_id))

@api_view(['GET'])
@permission_classes([AllowAny])
def get_odk_submissions(request, project_id, form_id):
    project_id = int(project_id)

    if not form_id or form_id in ('undefined', 'null'):
        return Response({'error': 'Select a real ODK form before loading submissions.'}, status=400)

    search_query = (request.GET.get('search') or request.GET.get('q') or '').strip()
    limit_param = request.GET.get('limit')
    offset_param = request.GET.get('offset', '0')
    force_refresh = request.GET.get('refresh', '').lower() in ('true', '1')

    cache_key = f"{project_id}_{form_id}"
    import time
    now = time.time()
    cached_entry = FORM_SUBMISSIONS_CACHE.get(cache_key)

    all_rows = None
    headers = None
    survey_payload = None
    source = "live_odk"

    if cached_entry and cached_entry.get('source') == 'live_odk' and not force_refresh and (now - cached_entry.get('ts', 0) < 300):
        all_rows = cached_entry.get('rows')
        headers = cached_entry.get('headers')
        survey_payload = cached_entry.get('survey_payload')
        source = cached_entry.get('source', 'live_odk')

    if all_rows is None:
        token, err = get_odk_session()
        if token:
            try:
                # 1. Fetch live OData Submissions from ODK Central
                # URL-encode form_id in case it contains spaces or special characters
                import urllib.parse
                encoded_form_id = urllib.parse.quote(str(form_id))

                # ------------------------------------------------------------------
                # Fast concurrent chunked fetch: ODK Central OData supports $top / $skip.
                # We fetch in batches of 2,000 rows concurrently across worker threads
                # so 10,000+ submissions download in ~2 seconds without timing out.
                # ------------------------------------------------------------------
                base_url = (
                    f"{ODK_BASE_URL}/v1/projects/{project_id}/forms/"
                    f"{encoded_form_id}.svc/Submissions"
                )
                raw_rows = fetch_odata_collection_chunked(base_url, token, batch_size=2000, timeout=TIMEOUT, max_workers=4)

                if raw_rows is not None:
                    # Flatten every submission row recursively
                    flat_rows = [flatten_odk_dict(r) for r in raw_rows]

                    # Fetch questionnaire labels from the questionnaire definition
                    q_labels = get_form_questionnaire_labels(project_id, form_id, token)

                    # Dynamically discover headers from actual keys across all rows
                    seen_set = set()
                    seen_keys = []
                    for r in flat_rows:
                        for k in r.keys():
                            # Exclude internal blobs and duplicate dot notations from default header pill list
                            if (
                                k not in seen_set
                                and not k.startswith('__system')
                                and not '.' in k
                                and k != '__id'
                            ):
                                seen_set.add(k)
                                seen_keys.append(k)

                    # Prioritize clean leaf keys or top-level keys
                    ordered_keys = (['__id'] if any('__id' in r for r in flat_rows) else []) + seen_keys
                    headers_list = []
                    for k in ordered_keys:
                        leaf_name = k.split('/')[-1]
                        # Map to exact questionnaire label from questionnaire column 'label'
                        q_label = (
                            q_labels.get(k) or 
                            q_labels.get(leaf_name) or 
                            q_labels.get(leaf_name.lower()) or 
                            q_labels.get(k.lower())
                        )
                        clean_label = q_label if q_label else leaf_name.replace('_', ' ').strip().title()
                        category = k.split('/')[0].replace('_', ' ').strip().title() if '/' in k else 'General'
                        
                        headers_list.append({
                            "key": k,
                            "label": clean_label or k,
                            "question_name": leaf_name,
                            "questionnaire_label": q_label or "",
                            "type": "string",
                            "category": category
                        })

                    cached_survey = FORM_QUESTIONNAIRE_CACHE.get(cache_key)
                    s_payload = None
                    if cached_survey and isinstance(cached_survey, dict):
                        s_payload = {
                            "has_choices": bool(cached_survey.get("choices")),
                            "filename": cached_survey.get("filename", ""),
                            "choices": cached_survey.get("choices", {}),
                            "cuts": cached_survey.get("cuts", []),
                            "labels": cached_survey.get("labels", {})
                        }

                    all_rows = flat_rows
                    headers = headers_list
                    survey_payload = s_payload
                    source = "live_odk"
            except OdkError:
                raise
            except Exception:
                raise OdkError('Could not process the live ODK submissions response.', 'odk_invalid_response') from None

        # Cache the resolved dataset in memory
        FORM_SUBMISSIONS_CACHE[cache_key] = {
            'rows': all_rows,
            'headers': headers,
            'survey_payload': survey_payload,
            'source': source,
            'ts': now
        }

    # 1. Server-Side Search Filtering
    if search_query:
        q_lower = search_query.lower()
        matched_rows = []
        for r in all_rows:
            found = False
            for v in r.values():
                if v is not None:
                    if isinstance(v, dict):
                        s_val = v.get('instanceName') or v.get('name') or str(v)
                    else:
                        s_val = str(v)
                    if q_lower in s_val.lower():
                        found = True
                        break
            if found:
                matched_rows.append(r)
        filtered_rows = matched_rows
    else:
        filtered_rows = all_rows

    total_count = len(all_rows)
    filtered_count = len(filtered_rows)

    # 2. Server-Side Pagination
    if limit_param is not None and str(limit_param).lower() != 'all':
        try:
            limit = max(1, int(limit_param))
        except (ValueError, TypeError):
            limit = 50
        try:
            offset = max(0, int(offset_param))
        except (ValueError, TypeError):
            offset = 0

        paged_rows = filtered_rows[offset : offset + limit]
        has_more = (offset + len(paged_rows)) < filtered_count
    else:
        limit = filtered_count
        offset = 0
        paged_rows = filtered_rows
        has_more = False

    return Response({
        "source": source,
        "project_id": project_id,
        "form_id": form_id,
        "headers": headers,
        "rows": paged_rows,
        "total": total_count,
        "filtered_total": filtered_count,
        "offset": offset,
        "limit": limit,
        "has_more": has_more,
        "search": search_query,
        "survey_choices": survey_payload
    })


def get_py_cell_value(row, key):
    """Universal cell value resolver in Python mirroring the frontend odkHelpers."""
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

    # ID aliases
    if key_clean in ('id', '__id', 'uuid', 'instanceid', 'meta/instanceid', 'submission_id') or leaf_clean in ('id', '__id', 'uuid'):
        for alias in ('__id', 'meta/instanceID', 'instanceID', 'id', 'Id', 'ID', 'uuid', 'UUID', 'name', 'label'):
            if alias in row and row[alias] not in (None, ""):
                v = row[alias]
                if isinstance(v, dict):
                    return v.get('instanceName') or v.get('name') or str(v)
                return v

    # SR# aliases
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


@api_view(['POST'])
@permission_classes([AllowAny])
def export_odk_excel(request):
    """
    Generates an Excel workbook (.xlsx) strictly matching the user's reference file:
      - Sheet 1: 'Database'
          Row 1: Header row: SR# in Col A, full question labels in Col B onwards (gray fill, centered, borders).
          Rows 2+: Submission rows: SR# (1, 2, 3...) and response values (numeric codes or text), centered.
      - Sheet 2: 'Tabulation'
          Col A width = 13.0, Col B = 47.5, Col C = 5.6, Col D onwards = 13.0
          Row 1: Merged D1:E2 ('Overall', soft green #C6E0B4), followed by Banner Cuts (e.g. Gender, Age, Region, Dept, Tenure).
                 Each cut variable name in Row 1 is merged across all its sub-groups with distinct pastel colors.
          Row 2: Each sub-group name is merged across its 2 columns (% and #) with matching cut pastel color.
          Rows 3-4: Spacing rows.
          For each question:
            Row r: B[r] = Question Code (gray fill #D9D9D9, border thin)
            Row r+1: B[r+1] = 'Base', D:E merged = Overall Base, {pct_col}:{cnt_col} merged = Sub-group Base for each cut.
            Row r+2: B[r+2] = Question Text (gray fill #D9D9D9), D='%', E='#', and each cut {pct_col}='%', {cnt_col}='#'.
            Option rows:
              B = Option Label (right aligned)
              C = Option Code (center aligned)
              D = Overall % (format '0%')
              E = Overall # count (integer)
              Plus Cut Columns ({pct_col} % format '0%', {cnt_col} # count)
            Scale Questions:
              5-point scale: Mean rating + Top 2 boxes % (codes 4 & 5)
              0-10 NPS scale: Mean rating + Detractors (0-6) + Passive (7-8) + Promoter (9-10) + Net Promoter Score (NPS)
    """
    import io, os, time, sys
    import xlsxwriter
    import xlsxwriter.utility as xu
    import numpy as np
    from collections import Counter, defaultdict
    from django.http import HttpResponse

    def match_range_def(val, r_list):
        if val in (None, '', '-', '—', 'null', 'None') or not r_list:
            return None
        try:
            num = float(val)
        except (ValueError, TypeError):
            return None

        for rg in r_list:
            op = rg.get('operator') or 'between'
            r_min = rg.get('min')
            r_max = rg.get('max')
            try:
                min_f = float(r_min) if (r_min is not None and str(r_min).strip() != '') else None
            except (ValueError, TypeError):
                min_f = None
            try:
                max_f = float(r_max) if (r_max is not None and str(r_max).strip() != '') else None
            except (ValueError, TypeError):
                max_f = None

            matched = False
            if op == 'less_than':
                if max_f is not None and num < max_f:
                    matched = True
            elif op == 'less_than_equal':
                if max_f is not None and num <= max_f:
                    matched = True
            elif op == 'greater_than':
                if min_f is not None and num > min_f:
                    matched = True
            elif op == 'greater_than_equal':
                if min_f is not None and num >= min_f:
                    matched = True
            elif op == 'between':
                min_ok = (min_f is None) or (num >= min_f)
                max_ok = (max_f is None) or (num <= max_f)
                if min_ok and max_ok:
                    matched = True
            else:
                min_ok = (min_f is None) or (num >= min_f)
                max_ok = (max_f is None) or (num <= max_f)
                if min_ok and max_ok:
                    matched = True

            if matched:
                return rg
        return None

    payload = dict(request.data or {})
    if not getattr(request._request, '_approved_linkage_copy', False):
        for reserved in ('linkage_source', 'linkage_history', 'linkage_simulation'):
            payload.pop(reserved, None)
    form_name = payload.get('form_name') or 'ODK_Survey'
    raw_selected_headers = payload.get('selected_headers', [])
    selected_headers = []
    for h in raw_selected_headers:
        if isinstance(h, dict) and h.get('key'):
            selected_headers.append(h)
        elif isinstance(h, str) and h:
            selected_headers.append({'key': h, 'label': h.replace('_', ' ').title()})

    rows = payload.get('rows', [])
    custom_codebook = payload.get('custom_codebook') or {}
    project_id = payload.get('project_id') or 1
    form_id = payload.get('form_id') or 'form_agri_01'

    start_t = time.time()
    banner_cuts_initial = payload.get('banner_cuts') or payload.get('banner_cut_variables') or []
    if not isinstance(banner_cuts_initial, list):
        banner_cuts_initial = [banner_cuts_initial] if banner_cuts_initial else []

    print(f"\n{'='*75}", flush=True)
    print(f"[EXCEL EXPORT] STARTING EXCEL TABULATION GENERATION", flush=True)
    print(f"   -> Form: '{form_name}' (ID: {form_id}, Project ID: {project_id})", flush=True)
    print(f"   -> Input Submissions: {len(rows):,} | Selected Questions: {len(selected_headers)}", flush=True)
    print(f"   -> Initial Banner Cuts Requested: {len(banner_cuts_initial)}", flush=True)
    print(f"{'='*75}", flush=True)

    # Check cached survey definition for this form
    cache_key = f"{project_id}_{form_id}"
    cached_survey = FORM_QUESTIONNAIRE_CACHE.get(cache_key) or {}
    survey_choices = payload.get('survey_codebook') or cached_survey.get("choices") or {}
    survey_labels = cached_survey.get("labels") or {}

    # User-customized export header labels take top priority over questionnaire/default labels
    raw_custom_header_labels = payload.get('custom_header_labels') or {}
    custom_header_lookup = {}
    if isinstance(raw_custom_header_labels, dict):
        for ck_key, ck_val in raw_custom_header_labels.items():
            if ck_val is not None and str(ck_val).strip():
                s_key = str(ck_key).strip()
                s_val = str(ck_val).strip()
                custom_header_lookup[s_key] = s_val
                custom_header_lookup.setdefault(s_key.lower(), s_val)
                leaf = s_key.split('/')[-1].split('.')[-1]
                custom_header_lookup.setdefault(leaf, s_val)
                custom_header_lookup.setdefault(leaf.lower(), s_val)

    def resolve_header_label(h_obj, fallback=None):
        k = h_obj.get('key') if isinstance(h_obj, dict) else str(h_obj)
        leaf_k = k.split('/')[-1].split('.')[-1]
        k_clean = leaf_k.lower()
        custom_lbl = (
            custom_header_lookup.get(k)
            or custom_header_lookup.get(k.lower())
            or custom_header_lookup.get(leaf_k)
            or custom_header_lookup.get(k_clean)
            or (h_obj.get('custom_label') if isinstance(h_obj, dict) else None)
        )
        if custom_lbl and str(custom_lbl).strip():
            return str(custom_lbl).strip()
        return (
            survey_labels.get(k)
            or survey_labels.get(k_clean)
            or survey_labels.get(leaf_k)
            or (h_obj.get('label') if isinstance(h_obj, dict) else None)
            or fallback
            or k
        )

    # User-selected per-question summary metrics ({ [qKey]: ['mean', 'top2', 'top3', 'nps'] })
    raw_question_metrics = payload.get('question_metrics') or {}
    question_metrics_lookup = {}
    if isinstance(raw_question_metrics, dict):
        allowed_metrics = {'mean', 'top2', 'top3', 'nps'}
        for qm_key, qm_val in raw_question_metrics.items():
            if not isinstance(qm_val, list):
                continue
            cleaned_metrics = [str(m).strip().lower() for m in qm_val if str(m).strip().lower() in allowed_metrics]
            s_key = str(qm_key).strip()
            leaf = s_key.split('/')[-1].split('.')[-1]
            question_metrics_lookup[s_key] = cleaned_metrics
            question_metrics_lookup.setdefault(s_key.lower(), cleaned_metrics)
            question_metrics_lookup.setdefault(leaf, cleaned_metrics)
            question_metrics_lookup.setdefault(leaf.lower(), cleaned_metrics)

    def resolve_question_metrics(q_key, scale_codes):
        leaf_k = q_key.split('/')[-1].split('.')[-1]
        for cand in (q_key, q_key.lower(), leaf_k, leaf_k.lower()):
            if cand in question_metrics_lookup:
                return question_metrics_lookup[cand]
        sorted_codes = sorted(scale_codes)
        n = len(sorted_codes)
        if n == 5:
            return ['mean', 'top2']
        if n == 7:
            return ['mean', 'top2', 'top3']
        if (n == 11 and sorted_codes == [float(i) for i in range(11)]) or (
            n == 10 and sorted_codes == [float(i) for i in range(1, 11)]
        ):
            return ['nps']
        return []

    # Merge codebooks: custom_codebook takes precedence across full/leaf/case aliases
    effective_codebook = {}
    if survey_choices:
        effective_codebook.update(survey_choices)
    if custom_codebook and isinstance(custom_codebook, dict):
        for cb_key, cb_val in custom_codebook.items():
            if not cb_val:
                continue
            s_key = str(cb_key)
            leaf_cb = s_key.split('/')[-1].split('.')[-1]
            for alias in (s_key, s_key.lower(), leaf_cb, leaf_cb.lower(), leaf_cb.upper()):
                effective_codebook[alias] = cb_val

    if payload.get('translate_response_labels'):
        translated_codebook = translate_response_codebook(
            effective_codebook, [h['key'] for h in selected_headers],
            english_choices=cached_survey.get('english_choices') or {},
        )
        custom_codebook = dict(custom_codebook)
        for h in selected_headers:
            key = h['key']
            if key in translated_codebook:
                definitions = translated_codebook[key]
                custom_codebook[key] = definitions
                leaf = key.split('/')[-1].split('.')[-1]
                for alias in (key, key.lower(), leaf, leaf.lower(), leaf.upper()):
                    effective_codebook[alias] = definitions

    # Only fetch when rows were omitted; an explicitly empty dataset is valid.
    if 'rows' not in payload:
        token, _ = get_odk_session()
        from urllib.parse import quote
        base_url = f"{ODK_BASE_URL}/v1/projects/{project_id}/forms/{quote(str(form_id), safe='')}.svc/Submissions"
        rows = [flatten_odk_dict(r) for r in fetch_odata_collection_chunked(base_url, token)]

    if not selected_headers and rows:
        selected_headers = [{"key": k, "label": k.replace('_', ' ').title()} for k in list(rows[0].keys())[:15]]

    # Handle external/outsource file cut integration (supports Submissions <-> Upload, Entity <-> Upload, Submissions <-> Entity, & Custom)
    outsource_data = payload.get('outsource_data')
    raw_cut_ranges = payload.get('cut_ranges') or (outsource_data.get('cut_ranges') if isinstance(outsource_data, dict) else None) or {}
    if not isinstance(raw_cut_ranges, dict):
        raw_cut_ranges = {}
    normalized_cut_ranges = {}
    for rk, r_list in raw_cut_ranges.items():
        if isinstance(r_list, list) and r_list:
            normalized_cut_ranges[rk] = r_list
            normalized_cut_ranges[rk.lower()] = r_list
            leaf = str(rk).lower().split('/')[-1].split('.')[-1]
            normalized_cut_ranges[leaf] = r_list
    if normalized_cut_ranges:
        print(f"   -> Custom Range Recoding active for ({len(raw_cut_ranges)} variables): {list(raw_cut_ranges.keys())}", flush=True)

    def _get_outsource_row_val(row_obj, target_key):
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
        # ID aliases
        if clean_target in ('id', '__id', 'uuid', 'instanceid', 'meta/instanceid') or leaf in ('id', '__id', 'uuid'):
            for alias in ('__id', 'id', 'uuid', 'ID', 'Id', 'UUID', 'instanceID', 'meta/instanceID', 'name', 'label'):
                if alias in row_obj and row_obj[alias] not in (None, ""):
                    return row_obj[alias]
        # SR# aliases
        if clean_target in ('sr#', 'sr', 'sno', 'serial', 'row', 'row_idx', 'index'):
            for alias in ('SR#', 'sr#', 'sr', 'SR', 'sno', 'SNO', 'serial', 'Serial', '_sr', 'Row', 'row'):
                if alias in row_obj and row_obj[alias] not in (None, ""):
                    return row_obj[alias]
        return None

    linkage_copy = bool(payload.get('linkage_source'))
    if outsource_data and isinstance(outsource_data, dict) and not linkage_copy:
        comparison_mode = outsource_data.get('comparison_mode', 'sub_vs_upload')
        source_a = outsource_data.get('source_a') or ('entity_list' if comparison_mode == 'entity_vs_upload' else 'submissions')
        source_b = outsource_data.get('source_b') or ('uploaded_file' if comparison_mode in ('sub_vs_upload', 'entity_vs_upload') else 'entity_list')

        match_key_a = outsource_data.get('match_key_a') or outsource_data.get('submission_match_key')
        match_key_b = outsource_data.get('match_key_b') or outsource_data.get('outsource_match_key')
        sub_entity_match_key = outsource_data.get('sub_entity_match_key')
        entity_sub_match_key = outsource_data.get('entity_sub_match_key')

        selected_outsource_cuts = outsource_data.get('selected_cuts') or []
        out_rows = outsource_data.get('rows') or []
        entity_list_rows = outsource_data.get('entity_list_rows') or []
        uploaded_file_rows = outsource_data.get('uploaded_file_rows') or out_rows

        if selected_outsource_cuts:
            out_keys = [c.get('key') if isinstance(c, dict) else c for c in selected_outsource_cuts]
            print(f"[1/6] Linking External Outsource Cuts...", flush=True)
            print(f"   -> Comparison Mode: '{comparison_mode}' | Source A: {source_a} | Source B: {source_b}", flush=True)
            print(f"   -> Matching Keys: '{match_key_a}' <-> '{match_key_b}'", flush=True)
            print(f"   -> External Cuts Selected ({len(out_keys)}): {', '.join(out_keys)}", flush=True)

            def _clean_match_val(v):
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

            def _build_py_lookup(enrich_rows, match_key):
                lookup = {}
                sr_lookup = {}
                for idx, erow in enumerate(enrich_rows, start=1):
                    if not isinstance(erow, dict):
                        continue
                    sr_num = erow.get('SR#') or erow.get('sr#') or erow.get('sr') or erow.get('_sr') or idx
                    sr_lookup[str(sr_num)] = erow
                    raw_m = _get_outsource_row_val(erow, match_key)
                    canon_m = _clean_match_val(raw_m)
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
                    c_val = _clean_match_val(m_val or raw_val)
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

            # Case A: Entity List <--> Uploaded File (3-way join: Submissions -> Entity List -> Uploaded File)
            if comparison_mode == 'entity_vs_upload' or (source_a == 'entity_list' and source_b == 'uploaded_file'):
                up_finder = _build_py_lookup(uploaded_file_rows, match_key_b)

                # Enrich Entity List
                enriched_entities = []
                for e_idx, ent in enumerate(entity_list_rows, start=1):
                    if isinstance(ent, dict):
                        ent_copy = dict(ent)
                        raw_m = _get_outsource_row_val(ent, match_key_a) or ent.get('uuid') or ent.get('id') or ent.get('name')
                        matched_up = up_finder(_clean_match_val(raw_m), raw_m, e_idx)
                        if matched_up:
                            for cut_def in selected_outsource_cuts:
                                ck = cut_def.get('key') if isinstance(cut_def, dict) else cut_def
                                c_val = _get_outsource_row_val(matched_up, ck)
                                if c_val not in (None, ""):
                                    ent_copy[ck] = c_val
                        enriched_entities.append(ent_copy)

                # Determine link between Submissions and Entity List
                sub_link_key = sub_entity_match_key or match_key_a or '__id'
                ent_join_key = entity_sub_match_key or match_key_a or sub_link_key
                clean_sub_link = str(sub_link_key or '').strip().lower()
                clean_match_a = str(ent_join_key or match_key_a or '').strip().lower()
                ent_finder = _build_py_lookup(enriched_entities, ent_join_key)
                sub_link_finder = _build_py_lookup(enriched_entities, sub_link_key)

                for r_idx, r in enumerate(rows, start=1):
                    # Robust multi-strategy lookup for 3-way join: Submissions -> Entity List
                    raw_sub = get_py_cell_value(r, sub_link_key) or get_py_cell_value(r, match_key_a)
                    if not raw_sub or raw_sub in ('null', 'None', '-'):
                        if clean_sub_link in ('sr#', 'sr', 'sno', 'serial', 'row', 'row_idx', 'index') or clean_match_a in ('sr#', 'sr', 'sno', 'serial', 'row', 'row_idx', 'index'):
                            raw_sub = r.get('SR#') or r.get('sr#') or r_idx
                        elif clean_sub_link in ('id', '__id', 'uuid', 'instanceid', 'meta/instanceid') or clean_match_a in ('id', '__id', 'uuid', 'instanceid', 'meta/instanceid'):
                            raw_sub = r.get('__id') or r.get('Id') or r.get('id') or r.get('uuid') or r_idx
                        else:
                            raw_sub = r.get(sub_link_key) or r.get(match_key_a) or r.get('__id') or r_idx

                    sub_val = _clean_match_val(raw_sub)
                    matched_ent = sub_link_finder(sub_val, raw_sub, r_idx) or ent_finder(sub_val, raw_sub, r_idx)

                    for cut_def in selected_outsource_cuts:
                        ck = cut_def.get('key') if isinstance(cut_def, dict) else cut_def
                        if ck in r and r[ck] not in (None, ""):
                            continue
                        if matched_ent:
                            c_val = _get_outsource_row_val(matched_ent, ck)
                            if c_val not in (None, ""):
                                r[ck] = c_val

            # Case B: Direct Match (Submissions <--> Uploaded File, Submissions <--> Entity List, or Custom)
            else:
                enrichment_rows = out_rows
                sub_k = match_key_a or '__id'
                enrich_k = match_key_b

                if source_b == 'submissions':
                    sub_k = match_key_b or '__id'
                    enrich_k = match_key_a
                    enrichment_rows = entity_list_rows if source_a == 'entity_list' else uploaded_file_rows

                enrich_finder = _build_py_lookup(enrichment_rows, enrich_k)
                clean_sub_k = str(sub_k or '').strip().lower()

                for r_idx, r in enumerate(rows, start=1):
                    # Priority 1: Exact / case-insensitive / leaf value of the user-selected match key
                    raw_sub = get_py_cell_value(r, sub_k)
                    
                    # Priority 2: If empty, check semantic group of sub_k (SR# vs ID vs normal key)
                    if not raw_sub or raw_sub in ('null', 'None', '-'):
                        if clean_sub_k in ('sr#', 'sr', 'sno', 'serial', 'row', 'row_idx', 'index'):
                            raw_sub = r.get('SR#') or r.get('sr#') or r.get('sr') or r_idx
                        elif clean_sub_k in ('id', '__id', 'uuid', 'instanceid', 'meta/instanceid'):
                            raw_sub = r.get('__id') or r.get('Id') or r.get('id') or r.get('uuid') or r.get('instanceID') or r_idx
                        else:
                            # Only fall back to direct key or row index if user selected key wasn't found
                            raw_sub = r.get(sub_k) or r_idx

                    sub_val = _clean_match_val(raw_sub)
                    matched_row = enrich_finder(sub_val, raw_sub, r_idx)

                    for cut_def in selected_outsource_cuts:
                        ck = cut_def.get('key') if isinstance(cut_def, dict) else cut_def
                        if ck in r and r[ck] not in (None, ""):
                            continue
                        if matched_row:
                            c_val = _get_outsource_row_val(matched_row, ck)
                            if c_val not in (None, ""):
                                r[ck] = c_val
                            if c_val not in (None, ""):
                                r[ck] = c_val

            # Add to selected_headers so they appear as columns in Database sheet
            existing_keys = {h.get('key') for h in selected_headers if isinstance(h, dict)}
            outsource_header_objs = []
            for cut_def in selected_outsource_cuts:
                ck = cut_def.get('key') if isinstance(cut_def, dict) else cut_def
                clbl = cut_def.get('label') if isinstance(cut_def, dict) else ck.replace('_', ' ').title()
                if ck not in existing_keys:
                    outsource_header_objs.append({
                        'key': ck,
                        'label': f"{clbl} (Outsource)",
                        'category': 'Outsource Cuts'
                    })
                    existing_keys.add(ck)

            outsource_placement = (
                payload.get('outsource_column_placement') or 
                outsource_data.get('column_placement') or 
                'end'
            )
            if outsource_header_objs:
                if outsource_placement == 'start':
                    selected_headers = outsource_header_objs + selected_headers
                else:
                    selected_headers = selected_headers + outsource_header_objs

            # If user arranged custom column positions in the live preview, apply that exact order
            ordered_keys = payload.get('ordered_header_keys')
            if ordered_keys and isinstance(ordered_keys, list):
                key_to_hdr = {h.get('key'): h for h in selected_headers if isinstance(h, dict)}
                reordered = [key_to_hdr[k] for k in ordered_keys if k in key_to_hdr]
                seen_reordered = set(ordered_keys)
                for h in selected_headers:
                    hk = h.get('key') if isinstance(h, dict) else h
                    if hk not in seen_reordered:
                        reordered.append(h)
                selected_headers = reordered

            # Ensure banner_cut_keys includes all selected outsource cuts
            b_cuts = payload.get('banner_cuts') or payload.get('banner_cut_variables') or []
            if not isinstance(b_cuts, list):
                b_cuts = [b_cuts] if b_cuts else []
            for cut_def in selected_outsource_cuts:
                ck = cut_def.get('key') if isinstance(cut_def, dict) else cut_def
                if ck not in b_cuts:
                    b_cuts.append(ck)
            payload['banner_cuts'] = b_cuts
            print(f"   -> [OK] Successfully enriched {len(selected_outsource_cuts)} cuts across {len(rows):,} records", flush=True)

    screener_config = payload.get('external_screener')
    screener_headers = [h for h in selected_headers if h.get('category') == 'External screener'] if linkage_copy else []
    if screener_config is not None and not isinstance(screener_config, dict):
        return Response({'error': 'External screener settings must be an object.'}, status=400)
    if screener_config and screener_config.get('enabled') and not linkage_copy:
        from .external_screener import merge_screener
        source_form = screener_config.get('form_id')
        if not source_form or str(source_form) == str(form_id):
            return Response({'error': 'Choose a different form in this project as the external screener.'}, status=400)
        if not screener_config.get('main_key') or not screener_config.get('screener_key'):
            return Response({'error': 'Choose a matching header in both forms.'}, status=400)
        try:
            screener_data = load_external_screener(project_id, source_form)
            rows, selected_headers, screener_match_summary = merge_screener(rows, selected_headers, screener_data, screener_config, get_py_cell_value)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)
        screener_headers = [h for h in selected_headers if h.get('category') == 'External screener']
        survey_labels = {**survey_labels, **{h['key']: h['label'] for h in screener_headers}}
        screener_types = {}
        for header in screener_headers:
            raw_key = header['source_key']
            leaf = raw_key.split('/')[-1].split('.')[-1]
            for alias in (raw_key, leaf, leaf.lower()):
                if alias in screener_data['choices']:
                    effective_codebook.setdefault(header['key'], screener_data['choices'][alias])
                    break
            for alias in (raw_key, leaf, leaf.lower()):
                if alias in screener_data['question_types']:
                    screener_types[header['key']] = screener_data['question_types'][alias]
                    break
        cached_survey = {**cached_survey, 'question_types': {**(cached_survey.get('question_types') or {}), **screener_types}}
        payload = {**payload, 'screener_match_summary': screener_match_summary}

    # Remove entries where there is no data all over across all questions (not just selected ones)
    all_headers = payload.get('all_headers') or []
    all_q_keys = [h.get('key') for h in all_headers if isinstance(h, dict) and h.get('key')]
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
            val = get_py_cell_value(r, qk)
            if val is not None:
                if isinstance(val, dict):
                    val = val.get('instanceName') or val.get('name') or ''
                s = str(val).strip()
                if s and s not in ('', '-', '—', 'null', 'None'):
                    return True
        return False

    if not linkage_copy:
        rows = [r for r in rows if row_has_any_data(r)]
    data_count = len(rows)

    from .tabulation_groups import prepare_tabulation_groups
    from .database_groups import prepare_database_groups, database_group_values
    from .header_rotations import prepare_header_rotations, align_rotated_columns, align_sample_rows
    from .database_column_order import apply_database_column_order
    try:
        header_rotations = prepare_header_rotations(payload.get('header_rotations'), selected_headers)
        if header_rotations and screener_headers:
            header_rotations['common_headers'] = [h['key'] for h in screener_headers] + header_rotations['common_headers']
        sample_product_codes = payload.get('sample_product_codes') if linkage_copy else None
        if sample_product_codes is None:
            aligned_rows, sample_product_codes = align_sample_rows(rows, header_rotations, get_py_cell_value, normalize_odk_cell_value)
            if not linkage_copy:
                rows = aligned_rows
        vertical_groups = prepare_tabulation_groups(payload.get('tabulation_groups', []), selected_headers)
        database_groups, database_columns = prepare_database_groups(payload.get('database_groups'), selected_headers, vertical_groups)
        database_columns = align_rotated_columns(database_columns, selected_headers, header_rotations)
        database_columns = apply_database_column_order(database_columns, payload.get('database_column_order'))
        screener_keys = {header['key'] for header in screener_headers}
        database_columns = [{**column, 'category': 'External screener'}
                            if column.get('node', {}).get('sources', set()) & screener_keys else column
                            for column in database_columns]
        database_columns.sort(key=lambda column: column.get('category') != 'External screener')
        has_question_option_columns = any('question_group' in column for column in database_columns)
        database_header_rows = 1 + int(has_question_option_columns)
        align_rotated_columns(vertical_groups, selected_headers, header_rotations)
        database_values = [database_group_values(
            database_columns, lambda key: row[key] if key in row else _get_outsource_row_val(row, key), normalize_odk_cell_value, index + database_header_rows + 1,
        ) for index, row in enumerate(rows)] if database_groups else []
    except ValueError as exc:
        return Response({'error': str(exc)}, status=400)

    # Initialize XlsxWriter streaming workbook
    output_stream = io.BytesIO()
    wb = xlsxwriter.Workbook(output_stream, {
        'use_zip64': True,
        'default_format_properties': {'font_name': 'Calibri', 'font_size': 11, 'text_wrap': True},
    })

    # -------------------------------------------------------------------------
    # Universal Excel Styling, Themes, Coloring Orientation & Border Controls
    # -------------------------------------------------------------------------
    styling_config = payload.get('excel_styling') or {}
    coloring_direction = (
        styling_config.get('coloringDirection') or
        styling_config.get('coloring_direction') or
        'column_wise'
    ).strip().lower()
    if coloring_direction not in ('column_wise', 'row_wise', 'header_only'):
        coloring_direction = 'column_wise'

    theme_id = (styling_config.get('theme') or 'classic_pastel').strip().lower()
    border_style_choice = (
        styling_config.get('borderStyle') or
        styling_config.get('border_style') or
        'thin'
    ).strip().lower()
    border_color_choice = (
        styling_config.get('borderColor') or
        styling_config.get('border_color') or
        'default'
    ).strip().lower()

    apply_both = bool(styling_config.get('applyToBothSheets', True))
    style_sheet1 = styling_config.get('styleSheet1', True) if apply_both else bool(styling_config.get('styleSheet1', True))
    style_sheet2 = styling_config.get('styleSheet2', True) if apply_both else bool(styling_config.get('styleSheet2', True))

    def _clean_hex(val, default='#1E3A8A'):
        if not val or not isinstance(val, str):
            return default
        s = val.strip()
        if not s.startswith('#'):
            s = '#' + s
        return s if len(s) in (4, 7) else default

    custom_primary = _clean_hex(styling_config.get('customPrimaryColor'), '#1E3A8A')
    custom_secondary = _clean_hex(styling_config.get('customSecondaryColor'), '#DBEAFE')
    custom_stripe = _clean_hex(styling_config.get('customStripeColor'), '#F0F7FF')

    THEME_PALETTES = {
        'classic_pastel': {
            'primary': '#475569',
            'primary_fg': '#FFFFFF',
            'secondary': '#E2E8F0',
            'secondary_fg': '#1E293B',
            'overall_bg': '#C6E0B4',
            'overall_fg': '#1E293B',
            'qtext_bg': '#D9D9D9',
            'qtext_fg': '#000000',
            'qcode_bg': '#E2E8F0',
            'qcode_fg': '#1E293B',
            'zebra_tint': '#F8FAFC',
            'col_tint_odd': '#F1F5F9',
            'outsource_tint': '#EDE9FE',
            'cut_palette': [
                '#BDD7EE', '#FFE699', '#FEDADD', '#D9E1F2', '#FCE4D6', '#E2EFDA', '#DDEBF7', '#F8CBAD'
            ],
        },
        'navy': {
            'primary': '#1E3A8A',
            'primary_fg': '#FFFFFF',
            'secondary': '#DBEAFE',
            'secondary_fg': '#1E3A8A',
            'overall_bg': '#2563EB',
            'overall_fg': '#FFFFFF',
            'qtext_bg': '#DBEAFE',
            'qtext_fg': '#1E3A8A',
            'qcode_bg': '#EFF6FF',
            'qcode_fg': '#1E3A8A',
            'zebra_tint': '#F0F7FF',
            'col_tint_odd': '#F0F7FF',
            'outsource_tint': '#E0E7FF',
            'cut_palette': [
                '#DBEAFE', '#BFDBFE', '#93C5FD', '#BAE6FD', '#C7D2FE', '#E0E7FF', '#E0F2FE', '#DDD6FE'
            ],
        },
        'emerald': {
            'primary': '#065F46',
            'primary_fg': '#FFFFFF',
            'secondary': '#D1FAE5',
            'secondary_fg': '#064E3B',
            'overall_bg': '#059669',
            'overall_fg': '#FFFFFF',
            'qtext_bg': '#D1FAE5',
            'qtext_fg': '#064E3B',
            'qcode_bg': '#ECFDF5',
            'qcode_fg': '#064E3B',
            'zebra_tint': '#F0FDF4',
            'col_tint_odd': '#F0FDF4',
            'outsource_tint': '#CCFBF1',
            'cut_palette': [
                '#A7F3D0', '#D1FAE5', '#BAE6FD', '#CCFBF1', '#FEF08A', '#D9F99D', '#BBF7D0', '#E2EFDA'
            ],
        },
        'indigo': {
            'primary': '#3730A3',
            'primary_fg': '#FFFFFF',
            'secondary': '#E0E7FF',
            'secondary_fg': '#312E81',
            'overall_bg': '#4F46E5',
            'overall_fg': '#FFFFFF',
            'qtext_bg': '#E0E7FF',
            'qtext_fg': '#312E81',
            'qcode_bg': '#EEF2FF',
            'qcode_fg': '#312E81',
            'zebra_tint': '#F5F3FF',
            'col_tint_odd': '#F5F3FF',
            'outsource_tint': '#EDE9FE',
            'cut_palette': [
                '#C7D2FE', '#DDD6FE', '#E0E7FF', '#F5D0FE', '#BFDBFE', '#BBF7D0', '#FED7AA', '#E2E8F0'
            ],
        },
        'amber': {
            'primary': '#92400E',
            'primary_fg': '#FFFFFF',
            'secondary': '#FEF3C7',
            'secondary_fg': '#78350F',
            'overall_bg': '#D97706',
            'overall_fg': '#FFFFFF',
            'qtext_bg': '#FEF3C7',
            'qtext_fg': '#78350F',
            'qcode_bg': '#FFFBEB',
            'qcode_fg': '#78350F',
            'zebra_tint': '#FFFBEB',
            'col_tint_odd': '#FFFBEB',
            'outsource_tint': '#FED7AA',
            'cut_palette': [
                '#FDE68A', '#FED7AA', '#FEF08A', '#FECDD3', '#D1FAE5', '#DDD6FE', '#BAE6FD', '#E2EFDA'
            ],
        },
        'slate': {
            'primary': '#334155',
            'primary_fg': '#FFFFFF',
            'secondary': '#E2E8F0',
            'secondary_fg': '#0F172A',
            'overall_bg': '#475569',
            'overall_fg': '#FFFFFF',
            'qtext_bg': '#E2E8F0',
            'qtext_fg': '#0F172A',
            'qcode_bg': '#F1F5F9',
            'qcode_fg': '#0F172A',
            'zebra_tint': '#F8FAFC',
            'col_tint_odd': '#F1F5F9',
            'outsource_tint': '#E2E8F0',
            'cut_palette': [
                '#CBD5E1', '#E2E8F0', '#D1D5DB', '#E5E7EB', '#CBD5E1', '#BFDBFE', '#FEF08A', '#D1FAE5'
            ],
        },
        'custom': {
            'primary': custom_primary,
            'primary_fg': '#FFFFFF',
            'secondary': custom_secondary,
            'secondary_fg': '#1E293B',
            'overall_bg': custom_primary,
            'overall_fg': '#FFFFFF',
            'qtext_bg': custom_secondary,
            'qtext_fg': '#1E293B',
            'qcode_bg': custom_stripe,
            'qcode_fg': '#1E293B',
            'zebra_tint': custom_stripe,
            'col_tint_odd': custom_stripe,
            'outsource_tint': custom_secondary,
            'cut_palette': [
                custom_secondary, '#BDD7EE', '#FFE699', '#FEDADD', '#D9E1F2', '#E2EFDA', custom_stripe
            ],
        }
    }

    active_palette = THEME_PALETTES.get(theme_id, THEME_PALETTES['classic_pastel'])
    cut_palette = active_palette.get('cut_palette', THEME_PALETTES['classic_pastel']['cut_palette'])

    # Determine border styling
    if border_color_choice == 'light':
        chosen_border_color = '#CBD5E1'
    elif border_color_choice == 'dark':
        chosen_border_color = '#475569'
    elif border_color_choice == 'theme':
        chosen_border_color = active_palette['primary']
    else:
        chosen_border_color = '#A0A0A0'

    if border_style_choice == 'subtle':
        chosen_border_color = '#E2E8F0'
        b_width = 1
    elif border_style_choice == 'bold':
        b_width = 2
    else:
        b_width = 1

    print(f"   -> [EXCEL STYLING] Theme: '{theme_id}' | Direction: '{coloring_direction}' | Borders: '{border_style_choice}' ({chosen_border_color})", flush=True)
    print(f"   -> Scope: Both Sheets={apply_both} (Sheet1={style_sheet1}, Sheet2={style_sheet2})", flush=True)

    # -------------------------------------------------------------------------
    # Styling Formats matching user-customized theme & borders
    # -------------------------------------------------------------------------
    fmt_calibri_c = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter'})

    # Headers for Sheet 1
    fmt_db_hdr_primary = wb.add_format({
        'font_name': 'Calibri', 'font_size': 11, 'bold': True,
        'bg_color': active_palette['primary'] if style_sheet1 else '#D9D9D9',
        'font_color': active_palette['primary_fg'] if style_sheet1 else '#000000',
        'border': b_width, 'border_color': chosen_border_color,
        'align': 'center', 'valign': 'vcenter'
    })
    fmt_db_hdr_outsource = wb.add_format({
        'font_name': 'Calibri', 'font_size': 11, 'bold': True,
        'bg_color': active_palette['secondary'] if style_sheet1 else '#D9D9D9',
        'font_color': active_palette['secondary_fg'] if style_sheet1 else '#000000',
        'border': b_width, 'border_color': chosen_border_color,
        'align': 'center', 'valign': 'vcenter'
    })
    fmt_db_hdr_sr = wb.add_format({
        'font_name': 'Calibri', 'font_size': 11, 'bold': True,
        'bg_color': active_palette['primary'] if style_sheet1 else '#D9D9D9',
        'font_color': active_palette['primary_fg'] if style_sheet1 else '#000000',
        'border': b_width, 'border_color': chosen_border_color,
        'align': 'center', 'valign': 'vcenter'
    })

    # Data row formats for Sheet 1
    fmt_cell_white = wb.add_format({
        'font_name': 'Calibri', 'font_size': 11, 'bg_color': '#FFFFFF',
        'border': b_width, 'border_color': chosen_border_color,
        'align': 'center', 'valign': 'vcenter'
    })
    fmt_cell_zebra = wb.add_format({
        'font_name': 'Calibri', 'font_size': 11,
        'bg_color': active_palette['zebra_tint'] if style_sheet1 else '#FFFFFF',
        'border': b_width, 'border_color': chosen_border_color,
        'align': 'center', 'valign': 'vcenter'
    })
    fmt_cell_col_odd = wb.add_format({
        'font_name': 'Calibri', 'font_size': 11,
        'bg_color': active_palette['col_tint_odd'] if style_sheet1 else '#FFFFFF',
        'border': b_width, 'border_color': chosen_border_color,
        'align': 'center', 'valign': 'vcenter'
    })
    fmt_cell_outsource = wb.add_format({
        'font_name': 'Calibri', 'font_size': 11,
        'bg_color': active_palette['outsource_tint'] if style_sheet1 else '#FFFFFF',
        'border': b_width, 'border_color': chosen_border_color,
        'align': 'center', 'valign': 'vcenter'
    })

    # Headers for Sheet 2
    fmt_gray_hdr = wb.add_format({
        'font_name': 'Calibri', 'font_size': 11, 'bold': True,
        'bg_color': active_palette['secondary'] if style_sheet2 else '#D9D9D9',
        'font_color': active_palette['secondary_fg'] if style_sheet2 else '#000000',
        'border': b_width, 'border_color': chosen_border_color,
        'align': 'center', 'valign': 'vcenter'
    })
    fmt_gray_qtext = wb.add_format({
        'font_name': 'Calibri', 'font_size': 11, 'bold': True,
        'bg_color': active_palette['qtext_bg'] if style_sheet2 else '#D9D9D9',
        'font_color': active_palette['qtext_fg'] if style_sheet2 else '#000000',
        'border': b_width, 'border_color': chosen_border_color,
        'align': 'center', 'valign': 'vcenter', 'text_wrap': True
    })
    fmt_qcode = wb.add_format({
        'font_name': 'Calibri', 'font_size': 11, 'bold': True,
        'bg_color': active_palette['qcode_bg'] if style_sheet2 else '#D9D9D9',
        'font_color': active_palette['qcode_fg'] if style_sheet2 else '#000000',
        'border': b_width, 'border_color': chosen_border_color,
        'align': 'center', 'valign': 'vcenter'
    })
    fmt_sub_hdr = wb.add_format({
        'font_name': 'Calibri', 'font_size': 11, 'bold': True,
        'bg_color': active_palette['secondary'] if style_sheet2 else '#D9D9D9',
        'font_color': active_palette['secondary_fg'] if style_sheet2 else '#000000',
        'border': b_width, 'border_color': chosen_border_color,
        'align': 'center', 'valign': 'vcenter'
    })

    # Option Row Formats for Sheet 2
    fmt_opt_first_r = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'right', 'valign': 'vcenter', 'top': b_width, 'top_color': chosen_border_color})
    fmt_opt_last_r = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'right', 'valign': 'vcenter', 'bottom': b_width, 'bottom_color': chosen_border_color})
    fmt_opt_mid_r = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'right', 'valign': 'vcenter'})

    fmt_opt_first_c = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter', 'top': b_width, 'top_color': chosen_border_color})
    fmt_opt_last_c = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter', 'bottom': b_width, 'bottom_color': chosen_border_color})
    fmt_opt_mid_c = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter'})

    fmt_opt_lbl_zebra = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'right', 'valign': 'vcenter', 'bg_color': active_palette['zebra_tint'], 'top': b_width, 'bottom': b_width, 'top_color': chosen_border_color, 'bottom_color': chosen_border_color})
    fmt_opt_code_zebra = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter', 'bg_color': active_palette['zebra_tint'], 'top': b_width, 'bottom': b_width, 'top_color': chosen_border_color, 'bottom_color': chosen_border_color})

    fmt_cell_pct_white = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter', 'bg_color': '#FFFFFF', 'border': b_width, 'border_color': chosen_border_color, 'num_format': '0%'})
    fmt_cell_cnt_white = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter', 'bg_color': '#FFFFFF', 'border': b_width, 'border_color': chosen_border_color, 'num_format': '#,##0'})
    fmt_cell_pct_zebra = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter', 'bg_color': active_palette['zebra_tint'], 'border': b_width, 'border_color': chosen_border_color, 'num_format': '0%'})
    fmt_cell_cnt_zebra = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter', 'bg_color': active_palette['zebra_tint'], 'border': b_width, 'border_color': chosen_border_color, 'num_format': '#,##0'})

    fmt_cell_border = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter', 'border': b_width, 'border_color': chosen_border_color})

    # Rating Scale Summary Formats
    fmt_box_top_r = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'right', 'valign': 'vcenter', 'top': b_width, 'top_color': chosen_border_color, 'left': b_width, 'left_color': chosen_border_color, 'right': b_width, 'right_color': chosen_border_color})
    fmt_box_bot_r = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'right', 'valign': 'vcenter', 'bottom': b_width, 'bottom_color': chosen_border_color, 'left': b_width, 'left_color': chosen_border_color, 'right': b_width, 'right_color': chosen_border_color})
    fmt_box_mid_r = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'right', 'valign': 'vcenter', 'left': b_width, 'left_color': chosen_border_color, 'right': b_width, 'right_color': chosen_border_color})
    fmt_box_single_r = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'right', 'valign': 'vcenter', 'border': b_width, 'border_color': chosen_border_color})

    fmt_box_top_num = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter', 'num_format': '0.00', 'top': b_width, 'top_color': chosen_border_color, 'left': b_width, 'left_color': chosen_border_color, 'right': b_width, 'right_color': chosen_border_color})
    fmt_box_mid_num = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter', 'num_format': '0.00', 'left': b_width, 'left_color': chosen_border_color, 'right': b_width, 'right_color': chosen_border_color})
    fmt_box_bot_num = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter', 'num_format': '0.00', 'bottom': b_width, 'bottom_color': chosen_border_color, 'left': b_width, 'left_color': chosen_border_color, 'right': b_width, 'right_color': chosen_border_color})
    fmt_box_single_num = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter', 'num_format': '0.00', 'border': b_width, 'border_color': chosen_border_color})

    fmt_box_top_pct = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter', 'num_format': '0%', 'top': b_width, 'top_color': chosen_border_color, 'left': b_width, 'left_color': chosen_border_color, 'right': b_width, 'right_color': chosen_border_color})
    fmt_box_bot_pct = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter', 'num_format': '0%', 'bottom': b_width, 'bottom_color': chosen_border_color, 'left': b_width, 'left_color': chosen_border_color, 'right': b_width, 'right_color': chosen_border_color})
    fmt_box_mid_pct = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter', 'num_format': '0%', 'left': b_width, 'left_color': chosen_border_color, 'right': b_width, 'right_color': chosen_border_color})
    fmt_box_single_pct = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter', 'num_format': '0%', 'border': b_width, 'border_color': chosen_border_color})

    # Double bottom underline formats for totals / NPS
    fmt_box_bot_double_r = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'bold': True, 'align': 'right', 'valign': 'vcenter', 'top': b_width, 'bottom': 6, 'top_color': chosen_border_color, 'bottom_color': chosen_border_color, 'left': b_width, 'left_color': chosen_border_color, 'right': b_width, 'right_color': chosen_border_color})
    fmt_box_bot_double_num = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'bold': True, 'align': 'center', 'valign': 'vcenter', 'num_format': '0.00', 'top': b_width, 'bottom': 6, 'top_color': chosen_border_color, 'bottom_color': chosen_border_color, 'left': b_width, 'left_color': chosen_border_color, 'right': b_width, 'right_color': chosen_border_color})
    fmt_box_bot_double_pct = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'bold': True, 'align': 'center', 'valign': 'vcenter', 'num_format': '0%', 'top': b_width, 'bottom': 6, 'top_color': chosen_border_color, 'bottom_color': chosen_border_color, 'left': b_width, 'left_color': chosen_border_color, 'right': b_width, 'right_color': chosen_border_color})

    box_format_map = {
        'single': {'r': fmt_box_single_r, 'num': fmt_box_single_num, 'pct': fmt_box_single_pct},
        'top': {'r': fmt_box_top_r, 'num': fmt_box_top_num, 'pct': fmt_box_top_pct},
        'mid': {'r': fmt_box_mid_r, 'num': fmt_box_mid_num, 'pct': fmt_box_mid_pct},
        'bot': {'r': fmt_box_bot_r, 'num': fmt_box_bot_num, 'pct': fmt_box_bot_pct},
    }

    fmt_overall = wb.add_format({
        'font_name': 'Calibri', 'font_size': 11, 'bold': True,
        'bg_color': active_palette['overall_bg'] if style_sheet2 else '#C6E0B4',
        'font_color': active_palette['overall_fg'] if style_sheet2 else '#1E293B',
        'border': b_width, 'border_color': chosen_border_color,
        'align': 'center', 'valign': 'vcenter'
    })

    # =========================================================================
    # SHEET 1: Database (Matching reference file layout: SR# + Questions + Raw Data)
    # =========================================================================
    ws1 = wb.add_worksheet('Database')
    ws1.hide_gridlines(0)

    # Row 0: Headers (Col 0 = SR#, Col 1+ = questions)
    ws1.set_column('A:A', 13.0)
    if database_header_rows > 1:
        ws1.merge_range(0, 0, database_header_rows - 1, 0, 'SR#', fmt_db_hdr_sr)
    else:
        ws1.write(0, 0, 'SR#', fmt_db_hdr_sr)
    ws1.freeze_panes(database_header_rows, 1)

    print(f"[2/6] Populating Sheet 1: Database (Raw Data)...", flush=True)
    print(f"   -> Columns to write ({len(selected_headers)}): {[h.get('key') if isinstance(h, dict) else h for h in selected_headers[:8]]}{'...' if len(selected_headers) > 8 else ''}", flush=True)

    var_col_map = {}
    outsource_keys_set = {
        h.get('key') for h in selected_headers
        if isinstance(h, dict) and (h.get('isOutsource') or h.get('category') == 'Outsource Cuts')
    }

    for idx_c, h in enumerate(database_columns, start=1):
        k = h.get('key') if isinstance(h, dict) else h
        label = h['label'] if 'node' in h else resolve_header_label(h, k)
        col_let = xu.xl_col_to_name(idx_c)
        var_col_map[k] = {'col_idx': idx_c, 'col_let': col_let, 'header': h}

        ws1.set_column(f"{col_let}:{col_let}", max(len(str(label)[:30]) + 3, 13.0))
        is_outsource_col = (k in outsource_keys_set) or (isinstance(h, dict) and (h.get('isOutsource') or h.get('category') == 'Outsource Cuts'))
        header_format = fmt_db_hdr_outsource if style_sheet1 and coloring_direction == 'column_wise' and is_outsource_col else fmt_db_hdr_primary
        if has_question_option_columns and 'question_group' not in h:
            ws1.merge_range(0, idx_c, database_header_rows - 1, idx_c, label, header_format)
        else:
            ws1.write(database_header_rows - 1, idx_c, label, header_format)

    if has_question_option_columns:
        question_row = 0
        index = 0
        while index < len(database_columns):
            column = database_columns[index]
            if 'question_group' not in column:
                index += 1
                continue
            end = index + 1
            while (end < len(database_columns)
                   and database_columns[end].get('question_group') == column['question_group']
                   and database_columns[end].get('rotation_id') == column.get('rotation_id')):
                end += 1
            if end == index + 1:
                ws1.write(question_row, index + 1, column['question_heading'], fmt_db_hdr_primary)
            else:
                ws1.merge_range(question_row, index + 1, question_row, end, column['question_heading'], fmt_db_hdr_primary)
            index = end

    # Build mapping from raw outsource text values to user-assigned numeric codes
    raw_to_code_map = {}
    for q_key, choices in effective_codebook.items():
        if isinstance(choices, list):
            for ch in choices:
                if isinstance(ch, dict) and ch.get('raw_value') is not None and ch.get('code') is not None:
                    raw_norm = normalize_odk_cell_value(ch['raw_value'])
                    if raw_norm is not None:
                        q_str = str(q_key)
                        if q_str not in raw_to_code_map:
                            raw_to_code_map[q_str] = {}
                        raw_to_code_map[q_str][raw_norm] = ch['code']
                        leaf_qk = q_str.split('/')[-1].split('.')[-1].lower()
                        if leaf_qk not in raw_to_code_map:
                            raw_to_code_map[leaf_qk] = {}
                        raw_to_code_map[leaf_qk][raw_norm] = ch['code']

    export_value_rules = {}

    def recode_export_value(key, value):
        """Apply one recode consistently to Database cells and tabulation counts."""
        if key not in export_value_rules:
            leaf = str(key).lower().split('/')[-1].split('.')[-1]
            export_value_rules[key] = (
                normalized_cut_ranges.get(key) or normalized_cut_ranges.get(leaf),
                raw_to_code_map.get(key) or raw_to_code_map.get(leaf) or {},
            )
        ranges, mapping = export_value_rules[key]
        if ranges:
            matched = match_range_def(value, ranges)
            if matched:
                # A range code is already encoded; don't treat it as a file value.
                return matched.get('code') if matched.get('code') is not None else matched.get('label')
        return mapping.get(normalize_odk_cell_value(value), value) if mapping else value

    # Fast batch row writing for Sheet 1 (Database)
    hdr_keys = [h['key'] for h in database_columns]

    for r_idx, r in enumerate(rows, start=database_header_rows):
        is_dict = isinstance(r, dict)
        row_index = r_idx - database_header_rows
        row_vals = [row_index + 1]
        for k in hdr_keys:
            grouped_value = bool(database_values) and k in database_values[row_index]
            if grouped_value:
                val = database_values[row_index][k]
            elif is_dict and k in r:
                val = r[k]
            else:
                val = _get_outsource_row_val(r, k) if is_dict else None

            if (val is not None) if grouped_value else (val not in (None, '', '-', '—', 'null', 'None')):
                if not grouped_value:
                    val = recode_export_value(k, val)

                if isinstance(val, (int, float)):
                    row_vals.append(val)
                elif isinstance(val, str) and val.replace('.', '', 1).isdigit() and (val == '0' or not val.startswith('0')):
                    try:
                        row_vals.append(float(val) if '.' in val else int(val))
                    except ValueError:
                        row_vals.append(val)
                else:
                    row_vals.append(str(val))
            else:
                row_vals.append(None)

        if style_sheet1 and coloring_direction == 'row_wise':
            # Row-wise alternating zebra striping
            r_fmt = fmt_cell_zebra if (r_idx % 2 == 0) else fmt_cell_white
            ws1.write_row(r_idx, 0, row_vals, r_fmt)
        elif style_sheet1 and coloring_direction == 'column_wise':
            # Column-wise distinct variable coloring
            ws1.write(r_idx, 0, row_vals[0], fmt_cell_white)
            for c_i, c_val in enumerate(row_vals[1:], start=1):
                col_k = hdr_keys[c_i - 1]
                if col_k in outsource_keys_set:
                    c_fmt = fmt_cell_outsource
                elif c_i % 2 == 1:
                    c_fmt = fmt_cell_col_odd
                else:
                    c_fmt = fmt_cell_white
                ws1.write(r_idx, c_i, c_val, c_fmt)
        else:
            ws1.write_row(r_idx, 0, row_vals, fmt_cell_white)

    print(f"   -> [OK] Sheet 1 formatted: {len(rows):,} records x {len(database_columns) + 1} columns written", flush=True)

    # =========================================================================
    # SHEET 2: Tabulation (Matching reference file layout and styling)
    # =========================================================================
    print(f"[3/6] Setting up Sheet 2: Tabulation Layout & Overall Headers...", flush=True)
    ws2 = wb.add_worksheet('Tabulation')
    ws2.hide_gridlines(0)

    # Setup Column Dimensions matching reference
    ws2.set_column('A:A', 13.0)
    ws2.set_column('B:B', 47.5)
    ws2.set_column('C:C', 5.6)
    ws2.set_column('D:E', 13.0)

    ws2.set_row(0, 14.4)
    ws2.set_row(1, 14.4)

    # 1. Overall Header (D1:E2 merged)
    sample_tabulation = bool(header_rotations and all(block.get('sample_header') for block in header_rotations['rotations']))
    if not sample_tabulation:
        ws2.merge_range('D1:E2', 'Overall', fmt_overall)

    # 2. Identify Banner Cuts
    # Can be passed as banner_cuts (list), banner_cut_variables (list), or single banner_cut_variable
    user_explicitly_chose_cuts = (
        ('banner_cuts' in payload and isinstance(payload['banner_cuts'], list)) or
        ('banner_cut_variables' in payload and isinstance(payload['banner_cut_variables'], list))
    )

    banner_cut_keys = payload.get('banner_cuts') if 'banner_cuts' in payload else payload.get('banner_cut_variables')
    if banner_cut_keys is None and payload.get('banner_cut_variable'):
        banner_cut_keys = [payload.get('banner_cut_variable')]
        user_explicitly_chose_cuts = True

    cut_vars = []
    if banner_cut_keys and isinstance(banner_cut_keys, list):
        for bk in banner_cut_keys:
            bk_str = str(bk.get('key') if isinstance(bk, dict) else bk).strip()
            bk_clean = bk_str.lower().split('/')[-1].split('.')[-1].strip()
            for h in selected_headers:
                hk = str(h.get('key', '')).strip()
                hk_clean = hk.lower().split('/')[-1].split('.')[-1].strip()
                hl_clean = str(h.get('label', '')).lower().strip()
                if hk == bk_str or hk_clean == bk_clean or hl_clean == bk_str.lower():
                    if h not in cut_vars:
                        cut_vars.append(h)
                    break
            # Ignore stale saved cuts absent from the current export columns.
            # Outsource cuts have already been added to selected_headers above.

    # If cuts not explicitly specified by user (e.g. initial export without cuts param), auto-detect
    if not cut_vars and not user_explicitly_chose_cuts:
        if cached_survey.get('cuts'):
            for c_info in cached_survey['cuts']:
                ck = c_info['key']
                for h in selected_headers:
                    hk_clean = h.get('key', '').lower().split('/')[-1].split('.')[-1]
                    if hk_clean == ck.lower() and h not in cut_vars:
                        cut_vars.append(h)
                        break
        if not cut_vars:
            demog_terms = ['gender', 'age', 'region', 'department', 'dept', 'tenure', 'city', 'area', 'sec', 'zone', 'usership', 'status']
            for h in selected_headers:
                k = h.get('key')
                vals = [get_py_cell_value(r, k) for r in rows if get_py_cell_value(r, k) not in (None, '', '-', '—', 'null', 'None')]
                distinct = list({normalize_odk_cell_value(v) for v in vals})
                if 2 <= len(distinct) <= 30:
                    k_low = k.lower().split('/')[-1].split('.')[-1]
                    is_demog = any(t in k_low for t in demog_terms)
                    if is_demog or k in effective_codebook or len(cut_vars) < 6:
                        cut_vars.append(h)

    # Match the banner order to the exported variable columns by default, unless the user
    # explicitly arranged the left-to-right Sheet 2 header order (preserve_banner_cut_order).
    preserve_banner_order = bool(payload.get('preserve_banner_cut_order'))
    if not preserve_banner_order:
        header_positions = {h['key']: idx for idx, h in enumerate(selected_headers)}
        cut_vars.sort(key=lambda h: header_positions.get(h['key'], len(selected_headers)))

    # Build Cut Column Structure across top
    print(f"[4/6] Building Banner Cut Groups across top columns...", flush=True)
    print(f"   -> Cut Variables to process ({len(cut_vars)}): {[c.get('key') if isinstance(c, dict) else c for c in cut_vars]}", flush=True)
    col_cursor = 5  # 0-indexed column 5 corresponds to Excel Col F
    all_cuts_info = []

    for cut_idx, c_var in enumerate(cut_vars):
        c_k = c_var.get('key')
        c_leaf = c_k.split('/')[-1].split('.')[-1].upper()
        c_k_clean = c_k.lower().split('/')[-1].split('.')[-1]
        c_label = resolve_header_label(c_var, c_leaf)
        c_color_hex = cut_palette[cut_idx % len(cut_palette)]

        c_top_fmt = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'bg_color': c_color_hex, 'border': 1, 'border_color': '#A0A0A0', 'align': 'center', 'valign': 'vcenter', 'text_wrap': True})
        c_sub_fmt = wb.add_format({'font_name': 'Calibri', 'font_size': 11, 'bg_color': c_color_hex, 'border': 1, 'border_color': '#A0A0A0', 'align': 'center', 'valign': 'vcenter', 'text_wrap': True})

        # Check if user defined custom numeric ranges/brackets for this cut variable
        r_defs = normalized_cut_ranges.get(c_k) or normalized_cut_ranges.get(c_k_clean)
        if r_defs:
            start_col_idx = col_cursor
            cut_subgroups = []
            for rg in r_defs:
                sub_label = rg.get('label') or f"Code {rg.get('code')}"
                disp_val = rg.get('code') if rg.get('code') is not None else sub_label
                v_norm = normalize_odk_cell_value(disp_val)

                p_col_idx = col_cursor
                c_col_idx = col_cursor + 1
                p_col_let = xu.xl_col_to_name(p_col_idx)
                c_col_let = xu.xl_col_to_name(c_col_idx)
                ws2.set_column(f"{p_col_let}:{c_col_let}", 13.0)

                # Row 1 (Excel Row 2): Sub-group header merged (e.g. F2:G2)
                if not sample_tabulation:
                    ws2.merge_range(1, p_col_idx, 1, c_col_idx, sub_label, c_sub_fmt)

                cut_subgroups.append({
                    'label': sub_label,
                    'val': disp_val,
                    'raw_val': v_norm,
                    'range_def': rg,
                    'is_range': True,
                    'pct_col_idx': p_col_idx,
                    'cnt_col_idx': c_col_idx
                })
                col_cursor += 2

            if cut_subgroups:
                end_col_idx = col_cursor - 1
                print(f"   -> Cut [{cut_idx+1}/{len(cut_vars)}]: '{c_label}' ({c_k}) -> {len(cut_subgroups)} custom ranges (Cols {xu.xl_col_to_name(start_col_idx)}-{xu.xl_col_to_name(end_col_idx)})", flush=True)

                if not sample_tabulation:
                    if start_col_idx < end_col_idx:
                        ws2.merge_range(0, start_col_idx, 0, end_col_idx, c_label, c_top_fmt)
                    else:
                        ws2.write(0, start_col_idx, c_label, c_top_fmt)

                all_cuts_info.append({
                    'key': c_k,
                    'label': c_label,
                    'subgroups': cut_subgroups,
                    'top_fmt': c_top_fmt,
                    'sub_fmt': c_sub_fmt,
                    'color_hex': c_color_hex
                })
                continue

        # Find choices for this cut from effective codebook
        c_choices = (
            effective_codebook.get(c_k) or
            effective_codebook.get(c_k_clean) or
            effective_codebook.get(c_leaf) or
            effective_codebook.get(c_leaf.lower()) or
            []
        )
        code_to_lbl = {}
        if isinstance(c_choices, dict):
            for cd, lb in c_choices.items():
                norm_cd = normalize_odk_cell_value(cd)
                if norm_cd is not None:
                    code_to_lbl[norm_cd] = str(lb.get('label') if isinstance(lb, dict) else lb).strip()
        elif isinstance(c_choices, list):
            for ch in c_choices:
                if isinstance(ch, dict):
                    norm_cd = normalize_odk_cell_value(ch.get('code'))
                    if norm_cd is not None:
                        code_to_lbl[norm_cd] = str(ch.get('label')).strip()
                    norm_raw = normalize_odk_cell_value(ch.get('raw_value'))
                    if norm_raw is not None and norm_raw not in code_to_lbl:
                        code_to_lbl[norm_raw] = str(ch.get('label')).strip()
                else:
                    norm_cd = normalize_odk_cell_value(ch)
                    if norm_cd is not None:
                        code_to_lbl[norm_cd] = str(ch).strip()

        # Collect distinct values and their frequency across data
        val_freq = Counter()
        for r in rows:
            is_dict = isinstance(r, dict)
            if is_dict and c_k in r:
                raw_v = r[c_k]
            else:
                raw_v = _get_outsource_row_val(r, c_k) if is_dict else None

            if raw_v not in (None, '', '-', '—', 'null', 'None'):
                v_norm = normalize_odk_cell_value(recode_export_value(c_k, raw_v))
                if v_norm is not None:
                    val_freq[v_norm] += 1

        distinct_vals = list(val_freq.keys())

        # Demographic categories ceiling
        MAX_CUT_CATEGORIES = 30
        if len(distinct_vals) > MAX_CUT_CATEGORIES:
            if c_choices:
                valid_codes = [normalize_odk_cell_value(ch.get('code') if isinstance(ch, dict) else ch) for ch in c_choices]
                distinct_vals = [c for c in valid_codes if c in val_freq][:MAX_CUT_CATEGORIES]
            else:
                if len(distinct_vals) > 45:
                    continue
                distinct_vals = [item[0] for item in val_freq.most_common(MAX_CUT_CATEGORIES)]

        def sort_val_key(x):
            try:
                return (0, float(x))
            except (ValueError, TypeError):
                return (1, str(x))

        sorted_vals = sorted(distinct_vals, key=sort_val_key)
        if not sorted_vals and c_choices:
            for ch in c_choices:
                raw_c = ch.get('code') if isinstance(ch, dict) else ch
                norm_c = normalize_odk_cell_value(raw_c)
                if norm_c is not None and norm_c not in sorted_vals:
                    sorted_vals.append(norm_c)
            sorted_vals.sort(key=sort_val_key)

        if not sorted_vals:
            continue

        if col_cursor + (len(sorted_vals) * 2) >= 16300:
            break

        start_col_idx = col_cursor
        cut_subgroups = []
        cut_scale_codes = []
        for sv in sorted_vals:
            try:
                cut_scale_codes.append(float(sv))
            except (ValueError, TypeError):
                pass
        for cb_c in code_to_lbl.keys():
            try:
                cut_scale_codes.append(float(cb_c))
            except (ValueError, TypeError):
                pass

        for val in sorted_vals:
            if col_cursor + 2 >= 16300:
                break
            v_norm = normalize_odk_cell_value(val)
            try:
                f = float(val)
                disp_val = int(f) if f.is_integer() else f
            except (ValueError, TypeError):
                disp_val = val
            v_str = str(val).strip()

            sub_label = (
                code_to_lbl.get(v_norm) or 
                code_to_lbl.get(v_str) or 
                code_to_lbl.get(str(disp_val)) or 
                DEFAULT_RESEARCH_DICTIONARY.get(c_k_clean, {}).get(disp_val) or
                DEFAULT_RESEARCH_DICTIONARY.get(c_k_clean, {}).get(v_str) or
                str(disp_val)
            )
            sub_label = normalize_jar_midpoint_label(sub_label, code=disp_val, scale_codes=cut_scale_codes)

            p_col_idx = col_cursor
            c_col_idx = col_cursor + 1
            p_col_let = xu.xl_col_to_name(p_col_idx)
            c_col_let = xu.xl_col_to_name(c_col_idx)
            ws2.set_column(f"{p_col_let}:{c_col_let}", 13.0)

            # Row 1 (Excel Row 2): Sub-group header merged (e.g. F2:G2)
            if not sample_tabulation:
                ws2.merge_range(1, p_col_idx, 1, c_col_idx, sub_label, c_sub_fmt)

            cut_subgroups.append({
                'label': sub_label,
                'val': disp_val,
                'raw_val': v_norm,
                'pct_col_idx': p_col_idx,
                'cnt_col_idx': c_col_idx
            })
            col_cursor += 2

        if not cut_subgroups:
            continue

        end_col_idx = col_cursor - 1
        print(f"   -> Cut [{cut_idx+1}/{len(cut_vars)}]: '{c_label}' ({c_k}) -> {len(cut_subgroups)} categories (Cols {xu.xl_col_to_name(start_col_idx)}-{xu.xl_col_to_name(end_col_idx)})", flush=True)

        if not sample_tabulation:
            if start_col_idx < end_col_idx:
                ws2.merge_range(0, start_col_idx, 0, end_col_idx, c_label, c_top_fmt)
            else:
                ws2.write(0, start_col_idx, c_label, c_top_fmt)

        all_cuts_info.append({
            'key': c_k,
            'label': c_label,
            'subgroups': cut_subgroups,
            'top_fmt': c_top_fmt,
            'sub_fmt': c_sub_fmt,
            'color_hex': c_color_hex
        })

    total_banner_cols = col_cursor - 5
    print(f"   -> [OK] Banner grid complete: {total_banner_cols} cut columns created across {len(all_cuts_info)} cut variables", flush=True)

    # Coordinated cell formats for column-wise coloring on Sheet 2
    cut_cell_fmts = {}
    for c_info in all_cuts_info:
        c_k = c_info['key']
        c_col = c_info.get('color_hex') or active_palette['secondary']
        cut_cell_fmts[c_k] = {
            'pct': wb.add_format({
                'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter',
                'bg_color': c_col if style_sheet2 else '#FFFFFF',
                'border': b_width, 'border_color': chosen_border_color,
                'num_format': '0%'
            }),
            'cnt': wb.add_format({
                'font_name': 'Calibri', 'font_size': 11, 'align': 'center', 'valign': 'vcenter',
                'bg_color': c_col if style_sheet2 else '#FFFFFF',
                'border': b_width, 'border_color': chosen_border_color,
                'num_format': '#,##0'
            }),
            'sub_hdr': wb.add_format({
                'font_name': 'Calibri', 'font_size': 11, 'bold': True, 'align': 'center', 'valign': 'vcenter',
                'bg_color': c_col if style_sheet2 else active_palette['secondary'],
                'font_color': '#000000',
                'border': b_width, 'border_color': chosen_border_color
            })
        }

    # =========================================================================
    # FAST VECTORIZED PRE-AGGREGATION FOR INSTANT O(1) COMPUTATION OVER 9000+ ROWS
    # =========================================================================
    cut_keys = [c['key'] for c in all_cuts_info]

    sys_meta_exclude = {'__id', 'id', 'uuid', 'meta/instanceid', 'instanceid', 'submission_id'}

    # Build lookup map for selected headers
    header_map = {}
    for h in selected_headers:
        hk = h.get('key') if isinstance(h, dict) else h
        if hk:
            header_map[str(hk)] = h
            header_map[str(hk).lower()] = h
            header_map[str(hk).lower().split('/')[-1].split('.')[-1]] = h

    # 1. Arrange cut headers FIRST in the exact same sequence as top banner columns (all_cuts_info)
    ordered_cut_headers = []
    seen_tab_keys = set()

    for c_info in all_cuts_info:
        ck = c_info['key']
        ck_clean = str(ck).lower().split('/')[-1].split('.')[-1]
        hdr = (
            header_map.get(str(ck)) or
            header_map.get(str(ck).lower()) or
            header_map.get(ck_clean) or
            {'key': ck, 'label': c_info.get('label') or ck.replace('_', ' ').title(), 'category': 'Banner Cuts'}
        )
        hk = hdr.get('key') if isinstance(hdr, dict) else hdr
        hk_leaf = str(hk).lower().split('/')[-1].split('.')[-1]
        if hk_leaf not in seen_tab_keys:
            seen_tab_keys.add(hk)
            seen_tab_keys.add(str(hk).lower())
            seen_tab_keys.add(hk_leaf)
            ordered_cut_headers.append(hdr)

    # 2. Append all remaining substantive survey questions in their original order
    remaining_headers = []
    for h in selected_headers:
        hk = h.get('key') if isinstance(h, dict) else h
        if not hk:
            continue
        hk_clean = str(hk).lower().strip()
        if hk_clean in sys_meta_exclude or hk_clean.startswith('__system'):
            continue
        hk_leaf = hk_clean.split('/')[-1].split('.')[-1]
        if hk not in seen_tab_keys and hk_clean not in seen_tab_keys and hk_leaf not in seen_tab_keys:
            seen_tab_keys.add(hk)
            seen_tab_keys.add(hk_clean)
            seen_tab_keys.add(hk_leaf)
            remaining_headers.append(h)

    # Combine: Top banner cuts tabulated first (aligned 1-to-1 with top columns), followed by all other survey questions
    tabulation_headers = ordered_cut_headers + remaining_headers
    member_groups = {m['key']: group for group in vertical_groups for m in group['members']}
    grouped_headers = []
    emitted_groups = set()
    for header in tabulation_headers:
        group = member_groups.get(header['key'])
        if group:
            if group['key'] not in emitted_groups:
                emitted_groups.add(group['key'])
                grouped_headers.append({**group, 'category': 'External screener'}
                                       if any(member['key'] in {h['key'] for h in screener_headers} for member in group['members']) else group)
        else:
            grouped_headers.append(header)
    grouped_headers.sort(key=lambda header: header.get('category') != 'External screener')
    tabulation_headers = align_rotated_columns(grouped_headers, selected_headers, header_rotations)
    groups_by_key = {group['key']: group for group in vertical_groups}
    tab_keys = [h.get('key') if isinstance(h, dict) else h for h in tabulation_headers]

    print(f"[5/6] Tabulating {len(tabulation_headers)} substantive questions across all cuts...", flush=True)

    overall_counts = defaultdict(Counter)
    cut_counts = defaultdict(lambda: defaultdict(Counter))
    question_bases = Counter()
    cut_bases = defaultdict(Counter)

    # Vectorized column-wise extraction with pre-allocated arrays
    tab_cols = {k: [None] * data_count for k in tab_keys}
    cut_cols = {k: [None] * data_count for k in cut_keys}

    # ODK select_multiple values contain space-separated codes, including when
    # some respondents selected only one option. Older cached forms lack types,
    # so also recognize numeric code lists and lists of known choice codes.
    response_types = cached_survey.get('question_types') or {}
    response_specs = {}
    multiple_response_keys = set(groups_by_key)
    for header in tabulation_headers:
        key = header['key']
        leaf = key.split('/')[-1].split('.')[-1]
        aliases = (key, key.lower(), leaf, leaf.lower(), leaf.upper())
        q_type = next((response_types[a] for a in aliases if response_types.get(a)), '')
        q_type = str(q_type or header.get('type') or '').lower().split()
        q_type = q_type[0] if q_type else ''
        definitions = next((effective_codebook[a] for a in aliases if effective_codebook.get(a)), [])
        codes = definitions.keys() if isinstance(definitions, dict) else (
            ch.get('code') if isinstance(ch, dict) else ch for ch in definitions
        )
        known_codes = {normalize_odk_cell_value(code) for code in codes}
        response_specs[key] = (q_type, known_codes)
        if q_type == 'select_multiple':
            multiple_response_keys.add(key)

    def response_selections(key, value):
        q_type, known_codes = response_specs[key]
        recode_parts = isinstance(value, (list, tuple))
        if isinstance(value, (list, tuple)):
            parts = value
            multiple_response_keys.add(key)
        else:
            norm = normalize_odk_cell_value(value)
            if norm is None:
                return None
            parts = norm.split()
            split_codes = q_type == 'select_multiple'
            if len(parts) > 1 and q_type not in ('select_multiple', 'select_one', 'select1', 'text'):
                # A generic OData 'string' type is not a questionnaire type.
                split_codes = (all(normalize_odk_cell_value(p) in known_codes for p in parts)
                               or all(re.fullmatch(r'[+-]?\d+(?:\.\d+)?', p) for p in parts))
            if not split_codes:
                parts = [norm]
            elif len(parts) > 1:
                multiple_response_keys.add(key)
                recode_parts = True
        selections = dict.fromkeys(normalize_odk_cell_value(recode_export_value(key, p) if recode_parts else p)
                                   for p in parts)
        selections.pop(None, None)
        return tuple(selections) or None

    for r_idx, r in enumerate(rows):
        is_dict = isinstance(r, dict)
        for ck in cut_keys:
            if is_dict and ck in r:
                raw_cv = r[ck]
            else:
                raw_cv = _get_outsource_row_val(r, ck) if is_dict else None

            if raw_cv not in (None, '', '-', '—', 'null', 'None'):
                cut_cols[ck][r_idx] = normalize_odk_cell_value(recode_export_value(ck, raw_cv))

        for k in tab_keys:
            if k in groups_by_key:
                selections = []
                answered = False
                for member in groups_by_key[k]['members']:
                    value = (r[member['key']] if member['key'] in r else _get_outsource_row_val(r, member['key'])) if is_dict else None
                    norm = normalize_odk_cell_value(value)
                    if norm is not None:
                        answered = True
                        if norm == normalize_odk_cell_value(member['value']):
                            selections.append(normalize_odk_cell_value(member['code']))
                # An empty tuple is an answered group with no selected items.
                tab_cols[k][r_idx] = tuple(selections) if answered else None
                continue
            if is_dict and k in r:
                raw_qv = r[k]
            else:
                raw_qv = _get_outsource_row_val(r, k) if is_dict else None

            if raw_qv not in (None, '', '-', '—', 'null', 'None'):
                tab_cols[k][r_idx] = response_selections(k, recode_export_value(k, raw_qv))

    # Vectorized cross-tabulation frequency calculations
    for qk, q_vals in tab_cols.items():
        for values in q_vals:
            if values is not None:
                question_bases[qk] += 1
                overall_counts[qk].update(values)
        for ck, c_vals in cut_cols.items():
            for values, cv in zip(q_vals, c_vals):
                if values is not None and cv is not None:
                    cut_bases[qk][(ck, cv)] += 1
                    for value in values:
                        cut_counts[qk][value][(ck, cv)] += 1

    # =========================================================================
    # Question Tabulation Blocks (starting at Excel Row 5 -> 0-indexed row 4)
    # =========================================================================
    curr_row = 4
    current_rotation = None

    if sample_tabulation:
        from .sample_tabulation import write_sample_tabulation
        try:
            write_sample_tabulation(
                wb, ws2, tabulation_headers, header_rotations, sample_product_codes,
                all_cuts_info, effective_codebook, normalized_cut_ranges, groups_by_key,
                overall_counts, cut_counts, question_bases, cut_bases, multiple_response_keys,
                normalize_odk_cell_value, resolve_header_label, resolve_question_metrics,
                DEFAULT_RESEARCH_DICTIONARY, response_selections,
                formats={
                    'banner': fmt_overall, 'code': fmt_qcode, 'base_label': fmt_calibri_c,
                    'base': fmt_cell_border, 'question': fmt_gray_qtext, 'subheader': fmt_sub_hdr,
                    'label': fmt_opt_mid_r, 'option_code': fmt_opt_mid_c,
                    'label_zebra': fmt_opt_lbl_zebra, 'code_zebra': fmt_opt_code_zebra,
                    'pct': fmt_cell_pct_white, 'count': fmt_cell_cnt_white,
                    'pct_zebra': fmt_cell_pct_zebra, 'count_zebra': fmt_cell_cnt_zebra,
                    'summaries': box_format_map, 'cut_cells': cut_cell_fmts,
                },
                style_rows=bool(style_sheet2 and coloring_direction == 'row_wise'),
                style_columns=bool(style_sheet2 and coloring_direction == 'column_wise'),
            )
        except ValueError as exc:
            wb.close()
            return Response({'error': str(exc)}, status=400)

    for q_idx, h in enumerate([] if sample_tabulation else tabulation_headers):
        if header_rotations and h['rotation_id'] != current_rotation:
            current_rotation = h['rotation_id']
            if current_rotation and h['rotation_title']:
                sample_header = next((item for item in selected_headers if item['key'] == h.get('sample_header')), None)
                sample_title = resolve_header_label(sample_header, h['rotation_title']) if sample_header else h['rotation_title']
                sample_title = sample_product_codes.get(current_rotation, sample_title)
                ws2.merge_range(curr_row, 1, curr_row, max(4, col_cursor - 1), sample_title, fmt_qcode)
                curr_row += 2
        k = h.get('key')
        leaf_code = k.split('/')[-1].split('.')[-1].upper()
        k_clean = k.lower().split('/')[-1].split('.')[-1]
        group = groups_by_key.get(k)
        label = group['label'] if group else resolve_header_label(h, k)

        disp_q_code = leaf_code if len(leaf_code) <= 12 else f"Q{q_idx+1}"
        if group:
            disp_q_code = group['heading']

        if (q_idx + 1) % 15 == 0 or (q_idx + 1) == len(tabulation_headers) or q_idx == 0:
            print(f"   -> Tabulating question [{q_idx+1}/{len(tabulation_headers)}]: {disp_q_code} ({label[:30]}...)", flush=True)

        custom_mapping = (
            effective_codebook.get(k) or 
            effective_codebook.get(k_clean) or 
            effective_codebook.get(leaf_code) or 
            effective_codebook.get(leaf_code.lower()) or 
            []
        )
        code_to_lbl = {}
        if isinstance(custom_mapping, dict):
            for cd, lb in custom_mapping.items():
                norm_cd = normalize_odk_cell_value(cd)
                if norm_cd is not None:
                    code_to_lbl[norm_cd] = str(lb.get('label') if isinstance(lb, dict) else lb).strip()
        elif isinstance(custom_mapping, list):
            for ch in custom_mapping:
                if isinstance(ch, dict):
                    norm_cd = normalize_odk_cell_value(ch.get('code'))
                    if norm_cd is not None:
                        code_to_lbl[norm_cd] = str(ch.get('label')).strip()
                else:
                    norm_cd = normalize_odk_cell_value(ch)
                    if norm_cd is not None:
                        code_to_lbl[norm_cd] = str(ch).strip()

        if k in multiple_response_keys and not group:
            # Old saved codebooks may contain the combined values as choices.
            code_to_lbl = {code: lbl for code, lbl in code_to_lbl.items()
                           if response_selections(k, code) == (code,)}

        r_defs = normalized_cut_ranges.get(k) or normalized_cut_ranges.get(k_clean)
        if group:
            options = [(m['label'], m['code'], normalize_odk_cell_value(m['code'])) for m in group['members']]
        elif r_defs:
            options = []
            for rg in r_defs:
                rg_code = rg.get('code') if rg.get('code') is not None else rg.get('label')
                rg_lbl = rg.get('label') or f"Code {rg_code}"
                rg_norm = normalize_odk_cell_value(rg_code)
                try:
                    f = float(rg_code)
                    disp_c = int(f) if f.is_integer() else f
                except (ValueError, TypeError):
                    disp_c = rg_code
                options.append((rg_lbl, disp_c, rg_norm))
        else:
            # Include defined choices even when no respondent selected them.
            # Keep observed values too, so an incomplete codebook cannot hide data.
            distinct_vals = list(code_to_lbl) + list(overall_counts[k])
            unique_opts = []
            seen = set()
            for v in distinct_vals:
                norm = normalize_odk_cell_value(v)
                if norm is not None and norm not in seen:
                    seen.add(norm)
                    unique_opts.append(norm)

            if len(unique_opts) > 40 and not code_to_lbl:
                continue

            def sort_opt_key(x):
                try:
                    return (0, float(x))
                except (ValueError, TypeError):
                    return (1, str(x))

            sorted_opts = sorted(unique_opts, key=sort_opt_key)

            q_scale_codes = []
            for sv in sorted_opts:
                try:
                    q_scale_codes.append(float(sv))
                except (ValueError, TypeError):
                    pass
            for cb_c in code_to_lbl.keys():
                try:
                    q_scale_codes.append(float(cb_c))
                except (ValueError, TypeError):
                    pass

            options = []
            for v in sorted_opts:
                v_norm = normalize_odk_cell_value(v)
                try:
                    f = float(v)
                    disp_c = int(f) if f.is_integer() else f
                except (ValueError, TypeError):
                    disp_c = v
                v_str = str(v).strip()

                lbl = (
                    code_to_lbl.get(v_norm) or 
                    code_to_lbl.get(v_str) or 
                    code_to_lbl.get(str(disp_c)) or 
                    DEFAULT_RESEARCH_DICTIONARY.get(k_clean, {}).get(disp_c) or
                    DEFAULT_RESEARCH_DICTIONARY.get(k_clean, {}).get(v_str) or
                    (f"Option {disp_c}" if str(disp_c).isdigit() else v_str)
                )
                lbl = normalize_jar_midpoint_label(lbl, code=disp_c, scale_codes=q_scale_codes)
                options.append((lbl, disp_c, v_norm))

        if not options:
            continue

        # ---------------------------------------------------------------------
        # 1. Question Code Row (B{curr_row+1})
        # ---------------------------------------------------------------------
        ws2.write(curr_row, 1, disp_q_code, fmt_qcode)

        # ---------------------------------------------------------------------
        # 2. Base Row (B{curr_row+2})
        # ---------------------------------------------------------------------
        base_row = curr_row + 1
        ws2.write(base_row, 1, 'Base', fmt_calibri_c)

        overall_base = question_bases[k]
        ws2.merge_range(base_row, 3, base_row, 4, overall_base, fmt_cell_border)

        for c_info in all_cuts_info:
            cut_k = c_info['key']
            for sub in c_info['subgroups']:
                p_idx = sub['pct_col_idx']
                c_idx = sub['cnt_col_idx']
                s_val = normalize_odk_cell_value(sub['raw_val'])
                s_base = cut_bases[k].get((cut_k, s_val), 0)
                sub['current_base'] = s_base
                ws2.merge_range(base_row, p_idx, base_row, c_idx, s_base, fmt_cell_border)

        # ---------------------------------------------------------------------
        # 3. Question Text Row (B{curr_row+3})
        # ---------------------------------------------------------------------
        q_row = curr_row + 2
        ws2.write(q_row, 1, label, fmt_gray_qtext)
        ws2.set_row(q_row, 40 if len(str(label)) > 45 else 22)

        ws2.write(q_row, 3, '%', fmt_sub_hdr)
        ws2.write(q_row, 4, '#', fmt_sub_hdr)

        for c_info in all_cuts_info:
            c_sub_hdr = cut_cell_fmts.get(c_info['key'], {}).get('sub_hdr', fmt_sub_hdr)
            for sub in c_info['subgroups']:
                ws2.write(q_row, sub['pct_col_idx'], '%', c_sub_hdr)
                ws2.write(q_row, sub['cnt_col_idx'], '#', c_sub_hdr)

        # ---------------------------------------------------------------------
        # 4. Option Rows
        # ---------------------------------------------------------------------
        first_opt_row = q_row + 1
        num_options = len(options)

        is_numeric_scale = k not in multiple_response_keys
        scale_ratings = []

        for o_idx, (opt_lbl, disp_c, raw_v) in enumerate(options):
            r_num = first_opt_row + o_idx

            is_zebra = bool(style_sheet2 and coloring_direction == 'row_wise' and (o_idx % 2 == 1))

            if is_zebra:
                b_fmt = fmt_opt_lbl_zebra
                c_fmt = fmt_opt_code_zebra
                ov_pct_fmt = fmt_cell_pct_zebra
                ov_cnt_fmt = fmt_cell_cnt_zebra
            else:
                if o_idx == 0:
                    b_fmt = fmt_opt_first_r
                    c_fmt = fmt_opt_first_c
                elif o_idx == num_options - 1:
                    b_fmt = fmt_opt_last_r
                    c_fmt = fmt_opt_last_c
                else:
                    b_fmt = fmt_opt_mid_r
                    c_fmt = fmt_opt_mid_c
                ov_pct_fmt = fmt_cell_pct_white
                ov_cnt_fmt = fmt_cell_cnt_white

            ws2.write(r_num, 1, opt_lbl, b_fmt)
            ws2.write(r_num, 2, disp_c, c_fmt)

            v_norm = normalize_odk_cell_value(raw_v)
            ov_cnt = overall_counts[k].get(v_norm, 0)
            ov_pct = (ov_cnt / overall_base) if overall_base > 0 else 0

            ws2.write(r_num, 3, ov_pct, ov_pct_fmt)
            ws2.write(r_num, 4, ov_cnt, ov_cnt_fmt)

            try:
                num_code = float(disp_c)
                scale_ratings.append((num_code, ov_cnt, {}))
            except (ValueError, TypeError):
                is_numeric_scale = False

            for c_info in all_cuts_info:
                cut_k = c_info['key']
                cut_fmt = cut_cell_fmts.get(cut_k)
                if is_zebra:
                    pct_fmt = fmt_cell_pct_zebra
                    cnt_fmt = fmt_cell_cnt_zebra
                elif style_sheet2 and coloring_direction == 'column_wise' and cut_fmt:
                    pct_fmt = cut_fmt['pct']
                    cnt_fmt = cut_fmt['cnt']
                else:
                    pct_fmt = fmt_cell_pct_white
                    cnt_fmt = fmt_cell_cnt_white

                for sub in c_info['subgroups']:
                    p_idx = sub['pct_col_idx']
                    c_idx = sub['cnt_col_idx']
                    s_val = normalize_odk_cell_value(sub['raw_val'])
                    s_base = sub.get('current_base', 0)

                    s_cnt = cut_counts[k][v_norm].get((cut_k, s_val), 0)
                    s_pct = (s_cnt / s_base) if s_base > 0 else 0

                    if is_numeric_scale and scale_ratings:
                        scale_ratings[-1][2][p_idx] = (s_cnt, s_base)

                    ws2.write(r_num, p_idx, s_pct, pct_fmt)
                    ws2.write(r_num, c_idx, s_cnt, cnt_fmt)

        last_row = first_opt_row + num_options - 1

        # ---------------------------------------------------------------------
        # 5. Rating Scale Summaries (Mean, Top 2 boxes, Top 3 boxes, NPS)
        # ---------------------------------------------------------------------
        if is_numeric_scale and scale_ratings:
            sorted_codes = sorted(sr[0] for sr in scale_ratings)
            cb_numeric_codes = []
            for cb_c in code_to_lbl.keys():
                try:
                    cb_numeric_codes.append(float(cb_c))
                except (ValueError, TypeError):
                    pass
            scale_all_codes = sorted(set(sorted_codes) | set(cb_numeric_codes)) if cb_numeric_codes else sorted_codes
            active_metrics = resolve_question_metrics(k, scale_all_codes)

            if active_metrics:
                summary_specs = []
                top2_codes = set(scale_all_codes[-2:]) if len(scale_all_codes) >= 2 else set(scale_all_codes)
                top3_codes = set(scale_all_codes[-3:]) if len(scale_all_codes) >= 3 else set(scale_all_codes)

                def _calc_mean(cnt_getter, base_val):
                    if base_val <= 0:
                        return 0
                    tot = sum(sr[0] * cnt_getter(sr) for sr in scale_ratings)
                    return round(tot / base_val, 2)

                def _calc_box_pct(target_codes, cnt_getter, base_val):
                    if base_val <= 0:
                        return 0
                    return sum(cnt_getter(sr) for sr in scale_ratings if sr[0] in target_codes) / base_val

                if 'mean' in active_metrics:
                    summary_specs.append((
                        'Mean',
                        'num',
                        lambda g, b: _calc_mean(g, b),
                    ))
                if 'top2' in active_metrics and len(sorted_codes) >= 2:
                    summary_specs.append((
                        'Top 2 boxes',
                        'pct',
                        lambda g, b, tc=top2_codes: _calc_box_pct(tc, g, b),
                    ))
                if 'top3' in active_metrics and len(sorted_codes) >= 3:
                    summary_specs.append((
                        'Top 3 boxes',
                        'pct',
                        lambda g, b, tc=top3_codes: _calc_box_pct(tc, g, b),
                    ))
                if 'nps' in active_metrics:
                    det_codes = {c for c in sorted_codes if c <= 6.0}
                    pas_codes = {c for c in sorted_codes if c in (7.0, 8.0)}
                    pro_codes = {c for c in sorted_codes if c >= 9.0}
                    summary_specs.extend([
                        ('Detractors', 'pct', lambda g, b, dc=det_codes: _calc_box_pct(dc, g, b)),
                        ('Passive', 'pct', lambda g, b, pc=pas_codes: _calc_box_pct(pc, g, b)),
                        ('Promoter', 'pct', lambda g, b, prc=pro_codes: _calc_box_pct(prc, g, b)),
                        (
                            'Net Promoter Score (NPS)',
                            'pct',
                            lambda g, b, dc=det_codes, prc=pro_codes: (
                                _calc_box_pct(prc, g, b) - _calc_box_pct(dc, g, b)
                            ),
                        ),
                    ])

                if summary_specs:
                    start_sum_row = last_row + 2
                    total_sum_rows = len(summary_specs)
                    ov_getter = lambda sr: sr[1]

                    for s_idx, (s_label, s_kind, calc_fn) in enumerate(summary_specs):
                        r_num = start_sum_row + s_idx
                        is_last_summary = (s_idx == total_sum_rows - 1)
                        pos = (
                            'single' if total_sum_rows == 1 else
                            'top' if s_idx == 0 else
                            'bot' if is_last_summary else
                            'mid'
                        )
                        if style_sheet2 and border_style_choice == 'header_totals' and is_last_summary:
                            fmts = {
                                'r': fmt_box_bot_double_r,
                                'num': fmt_box_bot_double_num,
                                'pct': fmt_box_bot_double_pct
                            }
                        else:
                            fmts = box_format_map[pos]

                        ws2.write(r_num, 1, s_label, fmts['r'])
                        ws2.write(r_num, 3, calc_fn(ov_getter, overall_base), fmts[s_kind])

                        for c_info in all_cuts_info:
                            for sub in c_info['subgroups']:
                                p_idx = sub['pct_col_idx']
                                s_base = sub.get('current_base', 0)
                                cut_getter = lambda sr, idx=p_idx: sr[2].get(idx, (0, 0))[0]
                                ws2.write(r_num, p_idx, calc_fn(cut_getter, s_base), fmts[s_kind])

                    last_row = start_sum_row + total_sum_rows - 1

        curr_row = last_row + 3

    print(f"   -> [OK] Finished calculating question frequencies, scale averages & NPS", flush=True)
    print(f"[6/6] Packaging XlsxWriter workbook into binary stream...", flush=True)
    wb.close()
    output_stream.seek(0)

    safe_filename = "".join(c for c in form_name if c.isalnum() or c in (' ', '_', '-')).strip()
    safe_filename = safe_filename.replace(' ', '_') or 'ODK_Tabulations_Report'

    elapsed = time.time() - start_t
    file_bytes = len(output_stream.getvalue())
    print(f"[DONE] Excel Tabulation successfully generated in {elapsed:.2f}s | Output file size: {file_bytes:,} bytes", flush=True)
    print(f"   -> Delivery filename: Tabulation_{safe_filename}.xlsx", flush=True)
    print(f"{'='*75}\n", flush=True)

    # Auto-save export settings for this project & form so they are remembered next time
    if project_id and form_id and not linkage_copy:
        try:
            current_saved = load_form_settings(project_id, form_id, request.user)
            auto_settings = {
                'selected_entity_list': (outsource_data.get('dataset_name') if outsource_data else None) or current_saved.get('selected_entity_list'),
                'comparison_mode': (outsource_data.get('comparison_mode') if outsource_data else None) or current_saved.get('comparison_mode', 'sub_vs_upload'),
                'source_a': (outsource_data.get('source_a') if outsource_data else None) or current_saved.get('source_a', 'submissions'),
                'source_b': (outsource_data.get('source_b') if outsource_data else None) or current_saved.get('source_b', 'uploaded_file'),
                'match_key_a': (outsource_data.get('match_key_a') or outsource_data.get('submission_match_key') if outsource_data else None) or current_saved.get('match_key_a'),
                'match_key_b': (outsource_data.get('match_key_b') or outsource_data.get('outsource_match_key') if outsource_data else None) or current_saved.get('match_key_b'),
                'sub_entity_match_key': (outsource_data.get('sub_entity_match_key') if outsource_data else None) or current_saved.get('sub_entity_match_key'),
                'entity_sub_match_key': (outsource_data.get('entity_sub_match_key') if outsource_data else None) or current_saved.get('entity_sub_match_key'),
                'selected_outsource_cuts': [c.get('key') if isinstance(c, dict) else str(c) for c in ((outsource_data or {}).get('selected_cuts', []))],
                'banner_cuts': banner_cut_keys if isinstance(banner_cut_keys, list) else [],
                'preserve_banner_cut_order': bool(payload.get('preserve_banner_cut_order')),
                'tabulation_groups': payload.get('tabulation_groups', []),
                'database_groups': payload.get('database_groups'),
                'database_column_order': payload.get('database_column_order', []),
                'header_rotations': payload.get('header_rotations'),
                'external_screener': screener_config,
                'custom_codebook': custom_codebook or current_saved.get('custom_codebook', {}),
                'cut_ranges': raw_cut_ranges or current_saved.get('cut_ranges', {}),
                'outsource_column_placement': payload.get('outsource_column_placement') or current_saved.get('outsource_column_placement', 'end'),
                'ordered_header_keys': payload.get('ordered_header_keys') or current_saved.get('ordered_header_keys', []),
                'excel_styling': styling_config or current_saved.get('excel_styling', {})
            }
            save_form_settings(project_id, form_id, auto_settings, request.user)
        except Exception as e:
            print(f"Could not save export preferences: {e}", flush=True)
            return Response({'error': 'Could not save export preferences to the database. Please retry.'}, status=503)

    # Archive export to project history (up to 20 files per project)
    saved_file_id = None
    if project_id:
        try:
            saved_file_id = _save_project_exported_file(
                project_id=project_id,
                form_id=form_id,
                form_name=form_name,
                excel_bytes=output_stream.getvalue(),
                payload={**payload, 'custom_codebook': custom_codebook,
                         'survey_codebook': effective_codebook, 'sample_product_codes': sample_product_codes,
                         'selected_headers': selected_headers, 'rows': rows},
                safe_filename=safe_filename,
                is_cleaned=bool(payload.get('is_cleaned', False))
            )
        except Exception as e:
            print(f"Could not archive export: {e}", flush=True)
            return Response({'error': 'Could not save this export to the database. Please retry.'}, status=503)

    response = HttpResponse(
        output_stream.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="Tabulation_{safe_filename}.xlsx"'
    if saved_file_id:
        response['X-Export-File-Id'] = saved_file_id
        response['Access-Control-Expose-Headers'] = 'Content-Disposition, X-Export-File-Id'
    return response


@api_view(['POST'])
@permission_classes([AllowAny])
def generate_codebook_template(request):
    """
    Generates a clean, pre-filled Excel template (.xlsx) listing all selected survey headers
    and their distinct response codes found in the data, with an empty column
    'Code Meaning / Label' for the user to fill in.
    """
    import io
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from django.http import HttpResponse

    payload = request.data or {}
    form_name = payload.get('form_name') or 'ODK_Survey'
    raw_selected_headers = payload.get('selected_headers', [])
    selected_headers = []
    for h in raw_selected_headers:
        if isinstance(h, dict) and h.get('key'):
            selected_headers.append(h)
        elif isinstance(h, str) and h:
            selected_headers.append({'key': h, 'label': h.replace('_', ' ').title()})

    rows = payload.get('rows', [])

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Codebook'
    ws.views.sheetView[0].showGridLines = True

    # Styling
    header_fill = PatternFill(start_color='1F4E79', end_color='1F4E79', fill_type='solid') # Navy blue
    header_font = Font(name='Calibri', size=11, bold=True, color='FFFFFF')
    font_bold = Font(name='Calibri', size=11, bold=True)
    font_regular = Font(name='Calibri', size=11)
    font_instruction = Font(name='Calibri', size=10, italic=True, color='595959')
    align_center = Alignment(horizontal='center', vertical='center', wrap_text=True)
    align_left = Alignment(horizontal='left', vertical='center', wrap_text=True)
    border_thin = Border(
        left=Side(style='thin', color='D9D9D9'),
        right=Side(style='thin', color='D9D9D9'),
        top=Side(style='thin', color='D9D9D9'),
        bottom=Side(style='thin', color='D9D9D9')
    )

    # Title / Instruction Banner in Row 1-2
    ws.merge_cells('A1:D1')
    ws['A1'] = f"SURVEY CODEBOOK TEMPLATE - {form_name.upper()}"
    ws['A1'].font = Font(name='Calibri', size=13, bold=True, color='1F4E79')
    ws['A1'].alignment = align_left

    ws.merge_cells('A2:D2')
    ws['A2'] = "Instructions: For each Variable and Response Code, enter its descriptive meaning in Column D ('Code Meaning / Label'). Save and upload this file back to generate tabulations."
    ws['A2'].font = font_instruction
    ws['A2'].alignment = align_left
    ws.row_dimensions[2].height = 24

    # Headers in Row 4
    col_headers = [
        ("A4", "Variable / Header Key"),
        ("B4", "Question Description"),
        ("C4", "Response Code (Found in Data)"),
        ("D4", "Code Meaning / Label (Fill In Here)")
    ]

    ws.row_dimensions[4].height = 26
    for pos, title in col_headers:
        cell = ws[pos]
        cell.value = title
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = align_center

    row_cursor = 5

    SURVEY_CODE_LABELS = {
        's1': {1: 'Yes', 2: 'No'},
        's2': {99: 'None of these', 1: 'Advertising / PR', 2: 'Market Research', 3: 'Journalism'},
        's3': {1: 'Yes', 2: 'No'},
        's4': {1: 'Under 25 years', 2: '25 - 37 years', 3: '38 - 50 years', 4: '50+ years'},
        's5': {1: 'Unmarried / Single', 2: 'Married', 3: 'Divorced', 4: 'Widowed'},
        's6': {1: 'Did not visit', 2: 'Less than once', 3: '2-5 times', 4: 'Weekly', 5: 'Monthly', 6: 'Bi - Monthly'},
        's7': {1: 'Did not visit', 2: 'Less than once', 3: '2-5 times', 4: 'Weekly', 5: 'Monthly', 6: 'Bi - Monthly'},
        's8': {1: 'Did not visit', 2: 'Less than once', 3: '2-5 times', 4: 'Weekly', 5: 'Monthly', 6: 'Bi - Monthly'},
        's9': {1: 'Myself', 2: 'Parents / Family', 3: 'Friends / Acquaintances', 4: 'Family Doctor', 5: 'Consultant'},
        's10': {1: 'Myself', 786: 'Others (Please Specify)'},
        'sec': {1: 'SEC A', 2: 'SEC B', 3: 'SEC C', 4: 'SEC D', 5: 'SEC E'},
        'gender': {1: 'Male', 2: 'Female'},
        'city': {1: 'Karachi', 2: 'Lahore', 3: 'Islamabad', 4: 'Rawalpindi', 5: 'Peshawar', 6: 'Multan'},
        'usership': {1: 'Regular User', 2: 'Occasional User', 3: 'Non-User'}
    }

    def is_numeric_code(v):
        if v is None:
            return False
        s = str(v).strip()
        if not s or s in ('-', '—', 'null', 'None'):
            return False
        if ':' in s or '/' in s or ('-' in s and len(s) >= 8 and s[:4].isdigit()):
            return False
        try:
            float(s)
            return True
        except (ValueError, TypeError):
            return False

    def normalize_code_display(c):
        try:
            f = float(c)
            if f.is_integer():
                return int(f)
            return f
        except (ValueError, TypeError):
            return c

    for h in selected_headers:
        k = h.get('key')
        label = h.get('label') or k
        k_clean = k.lower().split('/')[-1].split('.')[-1]

        raw_vals = [get_py_cell_value(r, k) for r in rows]
        valid_vals = [v for v in raw_vals if v not in (None, '', '-', '—', 'null', 'None')]

        # ONLY include variables whose responses in the data are numeric codes
        # Skip questions whose data are in strings because they already contain their meanings
        if not valid_vals or not all(is_numeric_code(v) for v in valid_vals):
            continue

        unique_vals = []
        for v in valid_vals:
            if v not in unique_vals:
                unique_vals.append(v)

        if len(unique_vals) > 35:
            continue

        def sort_key(x):
            try:
                return (0, float(x))
            except (ValueError, TypeError):
                return (1, str(x))

        sorted_codes = sorted(unique_vals, key=sort_key)
        if not sorted_codes and k_clean in SURVEY_CODE_LABELS:
            sorted_codes = list(SURVEY_CODE_LABELS[k_clean].keys())

        for c_val in sorted_codes:
            disp_code = normalize_code_display(c_val)

            ws[f"A{row_cursor}"] = k
            ws[f"A{row_cursor}"].font = font_bold
            ws[f"A{row_cursor}"].alignment = align_left
            ws[f"A{row_cursor}"].border = border_thin

            ws[f"B{row_cursor}"] = label
            ws[f"B{row_cursor}"].font = font_regular
            ws[f"B{row_cursor}"].alignment = align_left
            ws[f"B{row_cursor}"].border = border_thin

            ws[f"C{row_cursor}"] = disp_code
            ws[f"C{row_cursor}"].font = font_bold
            ws[f"C{row_cursor}"].alignment = align_center
            ws[f"C{row_cursor}"].border = border_thin

            # Pre-fill smart default if known
            default_label = ''
            if k_clean in SURVEY_CODE_LABELS:
                default_label = SURVEY_CODE_LABELS[k_clean].get(disp_code) or SURVEY_CODE_LABELS[k_clean].get(str(disp_code)) or ''
            elif str(disp_code) == '1':
                default_label = 'Yes'
            elif str(disp_code) == '2':
                default_label = 'No'

            ws[f"D{row_cursor}"] = default_label
            ws[f"D{row_cursor}"].font = font_regular
            ws[f"D{row_cursor}"].alignment = align_left
            ws[f"D{row_cursor}"].border = border_thin

            row_cursor += 1

    if row_cursor == 5:
        ws.merge_cells('A5:D5')
        ws['A5'] = "Notice: All selected columns already contain text/string responses. No numeric codes require definition."
        ws['A5'].font = font_instruction
        ws['A5'].alignment = align_left

    ws.column_dimensions['A'].width = 24
    ws.column_dimensions['B'].width = 45
    ws.column_dimensions['C'].width = 30
    ws.column_dimensions['D'].width = 45

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)

    safe_name = form_name.replace(' ', '_').lower()
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="Codebook_Template_{safe_name}.xlsx"'
    return response


@api_view(['POST'])
@permission_classes([AllowAny])
def parse_codebook_excel(request):
    """
    Parses an uploaded codebook or survey definition Excel file (.xlsx) and returns a structured mapping:
    { "s4": [{"code": "1", "label": "Under 25"}, ...], ... }
    Supports:
    1. XLSForms with 'survey' and 'choices' sheets (automatically extracts questions and their choices with codes & meanings)
    2. Standard 4-column Codebook templates
    """
    import openpyxl, io

    file_obj = request.FILES.get('file')
    if not file_obj:
        return Response({"error": "No file uploaded"}, status=status.HTTP_400_BAD_REQUEST)

    try:
        file_bytes = file_obj.read()
        fname = getattr(file_obj, 'name', 'codebook.xlsx')
        if fname.lower().endswith('.xml') or file_bytes.strip().startswith(b'<?xml') or file_bytes.strip().startswith(b'<'):
            parsed = parse_xform_xml_definition(file_bytes, filename=fname)
            codebook = parsed.get('choices', {})
            return Response({
                "success": True,
                "is_survey_file": True,
                "filename": fname,
                "variables_count": len(codebook),
                "codebook": codebook,
                "cuts": parsed.get('cuts', []),
                "labels": parsed.get('labels', {})
            })

        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
        sheet_names_lower = [str(s).strip().lower() for s in wb.sheetnames]

        # If it has a 'choices' or 'survey' sheet, use parse_survey_definition_file
        if 'choices' in sheet_names_lower or 'survey' in sheet_names_lower:
            parsed = parse_survey_definition_file(io.BytesIO(file_bytes), getattr(file_obj, 'name', 'survey.xlsx'))
            codebook = parsed.get('choices', {})
            return Response({
                "success": True,
                "is_survey_file": True,
                "filename": getattr(file_obj, 'name', 'survey.xlsx'),
                "variables_count": len(codebook),
                "codebook": codebook,
                "cuts": parsed.get('cuts', []),
                "labels": parsed.get('labels', {})
            })

        # Otherwise parse as standard 4-column Codebook template
        ws = wb.active
        codebook = {}
        header_row = 4
        for r in range(1, 10):
            val_a = str(ws.cell(row=r, column=1).value or '').lower()
            val_c = str(ws.cell(row=r, column=3).value or '').lower()
            if 'variable' in val_a or 'header' in val_a or 'code' in val_c:
                header_row = r
                break

        for row_idx in range(header_row + 1, ws.max_row + 1):
            key_val = ws.cell(row=row_idx, column=1).value
            code_val = ws.cell(row=row_idx, column=3).value
            label_val = ws.cell(row=row_idx, column=4).value

            if key_val is None or code_val is None:
                continue

            key_str = str(key_val).strip()
            code_str = str(code_val).strip()

            if any(term in key_str.lower() for term in ['variable', 'header key', 'survey codebook', 'instructions']):
                continue
            if 'response code' in code_str.lower():
                continue

            label_str = str(label_val).strip() if label_val is not None else code_str

            if key_str not in codebook:
                codebook[key_str] = []

            codebook[key_str].append({
                "code": code_val,
                "label": label_str or str(code_val)
            })

        return Response({
            "success": True,
            "variables_count": len(codebook),
            "codebook": codebook
        })
    except Exception as e:
        return Response({"error": f"Failed to parse Excel file: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([AllowAny])
def upload_questionnaire(request, project_id, form_id):
    """
    Accepts an uploaded XLSForm survey/form definition file (.xlsx),
    extracts the question names, questionnaire labels, and choices (with codes and their meanings),
    and updates the questionnaire cache for this form.
    """
    file_obj = request.FILES.get('file')
    if not file_obj:
        return Response({"error": "No file uploaded"}, status=status.HTTP_400_BAD_REQUEST)

    try:
        parsed = parse_survey_definition_file(file_obj, getattr(file_obj, 'name', 'survey_form.xlsx'))

        cache_key = f"{project_id}_{form_id}"
        FormData.objects.update_or_create(project_id=project_id, form_id=form_id, defaults={'questionnaire': parsed})
        FORM_QUESTIONNAIRE_CACHE[cache_key] = parsed

        labels = parsed.get('labels', {})
        choices = parsed.get('choices', {})
        cuts = parsed.get('cuts', [])

        return Response({
            "success": True,
            "message": f"Successfully parsed survey definition ({parsed.get('questions_count', 0)} questions, {len(cuts)} cuts, {parsed.get('choices_count', 0)} choices).",
            "filename": parsed.get("filename"),
            "labels_count": parsed.get("questions_count", 0),
            "choices_count": parsed.get("choices_count", 0),
            "labels": labels,
            "choices": choices,
            "cuts": cuts,
            "has_choices": bool(choices)
        })
    except Exception as e:
        return Response({"error": f"Failed to parse survey file: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET'])
@permission_classes([AllowAny])
def get_survey_choices(request, project_id, form_id):
    """
    Returns the choices and question labels parsed from the survey/form definition file.
    If not already in cache, attempts to fetch the form questionnaire definition from ODK Central.
    """
    cache_key = f"{project_id}_{form_id}"
    token = request.headers.get('X-ODK-Token') or request.GET.get('token')

    parsed = FORM_QUESTIONNAIRE_CACHE.get(cache_key)
    if not parsed or not isinstance(parsed, dict) or 'choices' not in parsed:
        _ = get_form_questionnaire_labels(project_id, form_id, token)
        parsed = FORM_QUESTIONNAIRE_CACHE.get(cache_key) or {}

    labels = parsed.get('labels', {}) if isinstance(parsed, dict) else (parsed or {})
    choices = parsed.get('choices', {}) if isinstance(parsed, dict) else {}
    cuts = parsed.get('cuts', []) if isinstance(parsed, dict) else []
    filename = parsed.get('filename') if isinstance(parsed, dict) else None

    return Response({
        "success": True,
        "has_choices": bool(choices),
        "filename": filename,
        "labels": labels,
        "choices": choices,
        "cuts": cuts
    })


def _parse_outsource_file_data(file_bytes, filename='outsource_file.xlsx'):
    """
    Robustly parses an Excel or CSV file bytes and returns a complete payload:
    {
        'success': True,
        'filename': filename,
        'total_rows': len(rows),
        'headers': headers,
        'header_stats': header_stats,
        'sample_rows': rows[:5],
        'rows': rows
    }
    Guarantees that ALL headers are detected, all datetimes/dates/floats are cleanly serialized,
    and no columns are missed.
    """
    import io, csv, datetime
    import openpyxl

    def _clean_val(v):
        if v is None:
            return ""
        if isinstance(v, (datetime.datetime, datetime.date)):
            return v.strftime('%Y-%m-%d %H:%M:%S') if isinstance(v, datetime.datetime) else v.strftime('%Y-%m-%d')
        if isinstance(v, datetime.time):
            return str(v)
        if isinstance(v, float):
            return int(v) if v.is_integer() else v
        return str(v).strip()

    headers = []
    rows = []
    is_csv = filename.lower().endswith('.csv')

    if not is_csv:
        try:
            wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
            ws = wb.active
            raw_grid = list(ws.iter_rows(values_only=True))
            if not raw_grid:
                return None

            # Detect the best header row within the first 35 rows
            # Score each row by the count of non-empty string cells
            best_row_idx = 0
            max_strings = 0
            for idx, r_vals in enumerate(raw_grid[:35]):
                str_count = sum(1 for v in r_vals if v is not None and isinstance(v, str) and str(v).strip())
                if str_count > max_strings:
                    max_strings = str_count
                    best_row_idx = idx

            # If no strings found, pick the row with the most non-empty values
            if max_strings == 0:
                for idx, r_vals in enumerate(raw_grid[:35]):
                    cnt = sum(1 for v in r_vals if v is not None and str(v).strip())
                    if cnt > max_strings:
                        max_strings = cnt
                        best_row_idx = idx

            header_row = raw_grid[best_row_idx]

            # Find the true last column with ANY non-empty cell across the sheet
            max_col_idx = 0
            for c_i, v in enumerate(header_row):
                if v is not None and str(v).strip():
                    max_col_idx = max(max_col_idx, c_i)

            for r in raw_grid[best_row_idx + 1:]:
                for c_i, v in enumerate(r):
                    if v is not None and str(v).strip():
                        max_col_idx = max(max_col_idx, c_i)

            # Build all header names up to max_col_idx
            headers = []
            for c_idx in range(max_col_idx + 1):
                val = header_row[c_idx] if c_idx < len(header_row) else None
                h_name = str(val).strip() if val is not None and str(val).strip() else f"Col_{c_idx+1}"
                base_h = h_name
                counter = 2
                while h_name in headers:
                    h_name = f"{base_h}_{counter}"
                    counter += 1
                headers.append(h_name)

            # Extract data rows
            for r_vals in raw_grid[best_row_idx + 1:]:
                if not any(v is not None and str(v).strip() for v in r_vals):
                    continue
                row_dict = {}
                for c_idx, h in enumerate(headers):
                    cell_v = r_vals[c_idx] if c_idx < len(r_vals) else None
                    row_dict[h] = _clean_val(cell_v)
                rows.append(row_dict)

        except Exception as e:
            print(f"[OUTSOURCE] openpyxl failed, falling back to CSV: {e}", flush=True)
            is_csv = True

    if is_csv:
        text = None
        for enc in ['utf-8-sig', 'utf-8', 'latin-1', 'cp1252']:
            try:
                text = file_bytes.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            text = file_bytes.decode('utf-8', errors='ignore')

        reader = csv.reader(io.StringIO(text))
        raw_rows = list(reader)
        if raw_rows:
            best_row_idx = 0
            max_cols = 0
            for idx, line in enumerate(raw_rows[:35]):
                non_empty = [c.strip() for c in line if c.strip()]
                if len(non_empty) > max_cols:
                    max_cols = len(non_empty)
                    best_row_idx = idx

            header_line = raw_rows[best_row_idx]
            max_col_idx = len(header_line) - 1
            for r in raw_rows[best_row_idx + 1:]:
                for c_i, v in enumerate(r):
                    if v.strip():
                        max_col_idx = max(max_col_idx, c_i)

            headers = []
            for c_idx in range(max_col_idx + 1):
                col = header_line[c_idx].strip() if c_idx < len(header_line) else ""
                h_name = col if col else f"Col_{c_idx+1}"
                base_h = h_name
                counter = 2
                while h_name in headers:
                    h_name = f"{base_h}_{counter}"
                    counter += 1
                headers.append(h_name)

            for line in raw_rows[best_row_idx + 1:]:
                if not any(c.strip() for c in line):
                    continue
                row_dict = {}
                for idx, h in enumerate(headers):
                    val = line[idx].strip() if idx < len(line) else ""
                    row_dict[h] = val
                rows.append(row_dict)

    if not headers:
        return None

    # Calculate statistics for each header
    header_stats = []
    for h in headers:
        distinct_vals = set()
        samples = []
        for r in rows:
            v = r.get(h)
            if v not in (None, "", "null", "None", "-"):
                s_val = str(v).strip()
                if s_val and s_val not in distinct_vals:
                    distinct_vals.add(s_val)
                    if len(samples) < 5:
                        samples.append(s_val)
        header_stats.append({
            "key": h,
            "label": h.replace('_', ' ').title(),
            "unique_count": len(distinct_vals),
            "sample_values": samples
        })

    return {
        "success": True,
        "filename": filename,
        "total_rows": len(rows),
        "headers": headers,
        "header_stats": header_stats,
        "sample_rows": rows[:5],
        "rows": rows
    }


@api_view(['POST'])
@permission_classes([AllowAny])
def parse_outsource_file(request):
    """
    Parses an uploaded external/outsource file (.xlsx, .xls, or .csv).
    Extracts headers, unique value statistics, sample records, and rows so the user
    can match headers between submissions and the outsource file, and choose new cut variables.
    """
    file_obj = request.FILES.get('file')
    if not file_obj:
        return Response({"error": "No file uploaded"}, status=status.HTTP_400_BAD_REQUEST)

    filename = getattr(file_obj, 'name', 'outsource_file.xlsx')
    file_bytes = file_obj.read()
    if not file_bytes:
        return Response({"error": "Uploaded file is empty"}, status=status.HTTP_400_BAD_REQUEST)

    outsource_payload = _parse_outsource_file_data(file_bytes, filename)
    if not outsource_payload or not outsource_payload.get('headers'):
        return Response({"error": "Could not detect headers in uploaded file."}, status=status.HTTP_400_BAD_REQUEST)

    project_id = request.data.get('project_id') or request.query_params.get('project_id')
    form_id = request.data.get('form_id') or request.query_params.get('form_id')
    if project_id and form_id:
        FormData.objects.update_or_create(project_id=project_id, form_id=form_id, defaults={
            'outsource_data': outsource_payload, 'source_filename': os.path.basename(filename), 'source_file': file_bytes,
        })

    return Response(outsource_payload)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_project_export_settings(request, project_id, form_id):
    outsource_data = FormData.objects.filter(project_id=project_id, form_id=form_id).values_list('outsource_data', flat=True).first()
    saved_settings = load_form_settings(project_id, form_id, request.user)
    return Response({
        'success': True, 'project_id': project_id, 'form_id': form_id,
        'has_outsource_file': bool(outsource_data), 'outsource_file_data': outsource_data,
        'selected_entity_list': saved_settings.get('selected_entity_list') or '', 'settings': saved_settings,
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def save_project_export_settings(request, project_id, form_id):
    updates = request.data
    if not isinstance(updates, dict):
        return Response({'error': 'Settings must be a JSON object.'}, status=400)
    if 'selected_headers' in updates and (not isinstance(updates['selected_headers'], list) or
            any(not isinstance(key, str) or not key for key in updates['selected_headers'])):
        return Response({'error': 'Selected headers must be an array of column keys.'}, status=400)
    saved = save_form_settings(project_id, form_id, updates, request.user)
    return Response({'success': True, 'settings': saved})


@api_view(['DELETE', 'POST'])
@permission_classes([IsAuthenticated])
def delete_outsource_file(request, project_id, form_id):
    FormData.objects.filter(project_id=project_id, form_id=form_id).update(
        outsource_data=None, source_filename='', source_file=None,
    )
    return Response({'success': True, 'message': 'Outsource file deleted successfully'})


# =============================================================================
# ODK CENTRAL ATTACHED ENTITY LISTS (DATASETS)
# =============================================================================

@api_view(['GET'])
@permission_classes([AllowAny])
def get_form_entity_lists(request, project_id, form_id):
    """Return only the datasets actually present on ODK Central."""
    token, _ = get_odk_session()
    raw_datasets = get_collection(f"{ODK_BASE_URL}/v1/projects/{project_id}/datasets", token, operation='loading entity lists')
    datasets = [{
        'name': ds.get('name'),
        'label': str(ds.get('name') or '').replace('_', ' ').title(),
        'entities_count': ds.get('entities', 0),
        'properties': [p.get('name') for p in ds.get('properties', []) if isinstance(p, dict)],
        'description': f"ODK Central Dataset ({ds.get('entities', 0)} entities)",
    } for ds in raw_datasets]

    return Response({
        "success": True,
        "project_id": project_id,
        "form_id": form_id,
        "entity_lists": datasets
    })


@api_view(['GET'])
@permission_classes([AllowAny])
def get_entity_list_data(request, project_id, form_id, dataset_name):
    """
    Retrieves the entity rows and properties for a specific Entity List / Dataset.
    Returns the exact structure as parse_outsource_file so the UI & matching pipeline
    work identically for both uploaded files and attached entity lists.
    """
    import urllib.parse
    import csv
    import io

    token, _ = get_odk_session()
    rows = []
    loaded = False
    last_error = None
    headers = []
    encoded_name = urllib.parse.quote(str(dataset_name))

    if token:
        # Priority 1: Streaming CSV export (/entities.csv or .csv)
        # ODK Central standard bulk export: fastest, lightweight (<2s for 10k rows),
        # and guaranteed to contain all custom property columns.
        csv_urls = [
            f"{ODK_BASE_URL}/v1/projects/{project_id}/datasets/{encoded_name}/entities.csv",
            f"{ODK_BASE_URL}/v1/projects/{project_id}/datasets/{encoded_name}.csv",
        ]
        for url in csv_urls:
            try:
                res_csv = request_response(
                    'get', url, operation='loading entity records',
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=TIMEOUT
                )
                if not res_csv.ok:
                    raise OdkError(f'ODK Central returned HTTP {res_csv.status_code} while loading entity records.')
                if res_csv.ok:
                    if res_csv.text.lstrip().lower().startswith(('<!doctype', '<html')):
                        raise OdkError('ODK Central returned HTML instead of entity CSV data.', 'odk_invalid_response')
                    loaded = True
                    reader = csv.DictReader(io.StringIO(res_csv.text))
                    for r in reader:
                        r_dict = {}
                        for k, v in r.items():
                            if not k or k.startswith('__system'):
                                continue
                            r_dict[k] = v
                        uid = r.get("__id") or r.get("name") or r.get("id") or r.get("uuid")
                        r_dict["__id"] = uid
                        if "id" not in r_dict or not r_dict["id"]:
                            r_dict["id"] = uid
                        if "uuid" not in r_dict or not r_dict["uuid"]:
                            r_dict["uuid"] = uid
                        if "name" not in r_dict or not r_dict["name"]:
                            r_dict["name"] = r.get("label") or uid
                        if "label" not in r_dict or not r_dict["label"]:
                            r_dict["label"] = r.get("label") or r_dict["name"]
                        rows.append(r_dict)
                    break
            except OdkError as exc:
                if getattr(exc, 'upstream_status', None) not in (404, 405):
                    raise
                last_error = exc
            except Exception:
                raise OdkError('Could not process the live entity records response.', 'odk_invalid_response') from None

        # Priority 2: ODK Central OData Entities feed (.svc/Entities) with parallel chunking
        # Standard OData service providing all custom entity properties via chunked concurrent requests
        if not loaded:
            try:
                base_entities_url = f"{ODK_BASE_URL}/v1/projects/{project_id}/datasets/{encoded_name}.svc/Entities"
                raw_val = fetch_odata_collection_chunked(base_entities_url, token, batch_size=2500, timeout=TIMEOUT, max_workers=4)
                loaded = True
                if raw_val:
                    for ent in raw_val:
                        if isinstance(ent, dict):
                            r_dict = {}
                            for k, v in ent.items():
                                if k.startswith('@odata.') or k.startswith('__system'):
                                    continue
                                r_dict[k] = v
                            uid = ent.get("__id") or ent.get("id") or ent.get("uuid") or ent.get("name")
                            r_dict["__id"] = uid
                            if "id" not in r_dict:
                                r_dict["id"] = uid
                            if "uuid" not in r_dict:
                                r_dict["uuid"] = uid
                            if "name" not in r_dict:
                                r_dict["name"] = ent.get("label") or uid
                            if "label" not in r_dict:
                                r_dict["label"] = ent.get("label") or uid
                            rows.append(r_dict)
            except OdkError as exc:
                if getattr(exc, 'upstream_status', None) not in (404, 405):
                    raise
                last_error = exc
            except Exception:
                raise OdkError('Could not process the live entity records response.', 'odk_invalid_response') from None

        # Priority 3: REST API /entities fallback
        if not loaded:
            try:
                res = request_response(
                    'get', f"{ODK_BASE_URL}/v1/projects/{project_id}/datasets/{encoded_name}/entities", operation='loading entity records',
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=TIMEOUT
                )
                if not res.ok:
                    raise OdkError(f'ODK Central returned HTTP {res.status_code} while loading entity records.')
                if res.ok:
                    loaded = True
                    raw_entities = res.json()
                    for ent in raw_entities:
                        r_dict = {
                            "__id": ent.get("uuid"),
                            "uuid": ent.get("uuid"),
                            "id": ent.get("uuid") or ent.get("id"),
                            "name": ent.get("label") or ent.get("uuid"),
                            "label": ent.get("label")
                        }
                        c_ver = ent.get("currentVersion") or {}
                        data_obj = ent.get("data") or ent.get("properties") or c_ver.get("data") or {}
                        r_dict.update(data_obj)
                        rows.append(r_dict)
            except OdkError as exc:
                if getattr(exc, 'upstream_status', None) not in (404, 405):
                    raise
                last_error = exc
            except Exception:
                raise OdkError('Could not process the live entity records response.', 'odk_invalid_response') from None

        if rows:
            h_seen = set()
            custom_headers = []
            sys_keys = {'__id', 'id', 'uuid', 'label', 'name', '__system'}
            audit_keys = {'__createdAt', '__creatorId', '__creatorName', '__updates', '__updatedAt', '__version', '__deletedAt'}

            # Collect all business property columns from across all entity rows
            for r in rows:
                for k in r.keys():
                    if k not in h_seen and not k.startswith('@') and not k.startswith('__system') and k not in audit_keys:
                        h_seen.add(k)
                        if k not in sys_keys:
                            custom_headers.append(k)

            # Prioritize custom business properties first, followed by system ID aliases
            headers = custom_headers + [k for k in ['name', 'label', 'id', 'uuid', '__id'] if k in h_seen and k not in custom_headers]

    if not loaded:
        if isinstance(last_error, OdkError):
            raise last_error
        raise OdkError('Unable to load ODK entity records. The server may be slow or unavailable. Please retry.')

    header_stats = []
    for h in headers:
        distinct_vals = set()
        samples = []
        for r in rows:
            v = r.get(h)
            if v not in (None, "", "null", "None", "-"):
                s_val = str(v).strip()
                if s_val and s_val not in distinct_vals:
                    distinct_vals.add(s_val)
                    if len(samples) < 5:
                        samples.append(s_val)
        header_stats.append({
            "key": h,
            "label": h.replace('_', ' ').title(),
            "unique_count": len(distinct_vals),
            "sample_values": samples
        })

    label = dataset_name.replace('_', ' ').title()
    return Response({
        "success": True,
        "source_type": "entity_list",
        "dataset_name": dataset_name,
        "filename": f"ODK Entity List: {label}",
        "total_rows": len(rows),
        "headers": headers,
        "header_stats": header_stats,
        "sample_rows": rows[:5],
        "rows": rows
    })


@api_view(['POST'])
@permission_classes([AllowAny])
def translate_headers(request):
    """Suggest English translations for Urdu survey or outsource headers."""
    payload = request.data or {}
    project_id = payload.get('project_id') or 1
    form_id = payload.get('form_id') or ''
    headers_list = payload.get('headers') or []
    force = bool(payload.get('force', False))

    cache_key = f"{project_id}_{form_id}"
    cached_survey = FORM_QUESTIONNAIRE_CACHE.get(cache_key) or {}
    english_labels = cached_survey.get("english_labels") if isinstance(cached_survey, dict) else {}
    english_choices = cached_survey.get("english_choices") if isinstance(cached_survey, dict) else {}

    results = translate_headers_batch(
        headers_list,
        english_labels=english_labels,
        english_choices=english_choices,
        force=force,
    )
    suggestions = {
        item['key']: {
            'is_urdu': item['is_urdu'],
            'suggestion': item['suggestion'],
            'source': item['source'],
            'original': item['text'],
        }
        for item in results
        if item.get('key')
    }
    return Response({
        "success": True,
        "suggestions": suggestions,
    })








# =============================================================================
# PROJECT EXPORT ARCHIVE & DATA CLEANING ENDPOINTS
# =============================================================================

def _archive_query(file_id, project_id=None):
    records = ArchivedExport.objects.filter(file_id=file_id)
    return records.filter(project_id=project_id) if project_id else records


@api_view(['GET'])
@permission_classes([AllowAny])
def get_project_exported_files(request, project_id):
    records = ArchivedExport.objects.filter(project_id=project_id)
    archive_total = records.count()
    if request.query_params.get('form_id'):
        records = records.filter(form_id=request.query_params['form_id'])
    search = request.query_params.get('search', '').strip()
    if search:
        records = records.filter(Q(summary__filename__icontains=search) | Q(summary__form_name__icontains=search))
    total = records.count()
    total_pages = max(1, (total + 4) // 5)
    try:
        page = min(max(1, int(request.query_params.get('page', 1))), total_pages)
    except ValueError:
        page = 1
    return Response({
        'success': True, 'project_id': project_id, 'total_files': total,
        'archive_total': archive_total, 'max_capacity': 20, 'page': page, 'total_pages': total_pages,
        'files': list(records.values_list('summary', flat=True)[(page - 1) * 5:page * 5]),
    })


@api_view(['GET'])
@permission_classes([AllowAny])
def download_exported_file(request, file_id):
    record = _archive_query(file_id, request.query_params.get('project_id')).values('content', 'summary').first()
    if record is None:
        return Response({'error': 'Exported file not found or expired'}, status=404)
    response = HttpResponse(bytes(record['content']), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    filename = record['summary'].get('filename') or f'Export_{file_id}.xlsx'
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@api_view(['GET'])
@permission_classes([AllowAny])
def get_exported_file_detail(request, file_id):
    records = _archive_query(file_id, request.query_params.get('project_id'))
    page_param = request.query_params.get('headers_page')
    if page_param is not None:
        headers = records.values_list('headers', flat=True).first()
        if headers is None:
            return Response({'error': 'Export snapshot not found'}, status=404)
        search = request.query_params.get('search', '').strip().casefold()
        matches = [h for h in headers if search in h['key'].casefold() or search in h['label'].casefold()]
        total_pages = max(1, (len(matches) + 19) // 20)
        try:
            page = min(max(1, int(page_param)), total_pages)
        except ValueError:
            page = 1
        return Response({'headers': matches[(page - 1) * 20:page * 20], 'page': page, 'total_pages': total_pages})
    snapshot = records.values_list('snapshot', flat=True).first()
    if snapshot is None:
        return Response({'error': 'Export snapshot not found'}, status=404)
    return Response({'success': True, 'snapshot': snapshot})


@api_view(['POST'])
@permission_classes([AllowAny])
def question_linkage(request, file_id):
    from .question_linkage import catalog, preview, records, validate_groups

    if not isinstance(request.data, Mapping):
        return Response({'error': 'Question linkage requires a JSON object.'}, status=400)
    snapshot = _archive_query(file_id, request.data.get('project_id')).values_list('snapshot', flat=True).first()
    if snapshot is None:
        return Response({'error': 'Original export snapshot not found'}, status=404)
    if snapshot.get('linkage_simulation'):
        return Response({'error': 'Open the source export to make further changes.'}, status=400)
    try:
        operation = request.data.get('operation')
        if operation == 'settings':
            saved = load_form_settings(snapshot['project_id'], snapshot['form_id'], request.user)
            return Response({'groups': saved.get('question_linkage', {}).get('groups',
                snapshot.get('linkage_history', [{}])[-1].get('groups', []) if snapshot.get('linkage_history') else [])})
        rows = records(request.data.get('rows'), 'Working rows')
        if operation == 'approve':
            audit, signed = _read_linkage_approval(request.data.get('approval'), file_id, 'question-linkage')
            if audit['kind'] != 'correction' or signed['result'] != _linkage_digest(rows):
                raise ValueError('The correction rows must match the approved preview.')
            audit = {**audit, 'approved_at': timezone.now().isoformat()}
            return Response({
                'audit': audit,
                'signature': signing.Signer(salt='question-linkage-correction').sign_object({
                    **signed, 'audit': _linkage_digest(audit),
                }),
            })
        cached = FORM_QUESTIONNAIRE_CACHE.get(f"{snapshot['project_id']}_{snapshot['form_id']}") or {}
        questions = catalog({
            **snapshot, 'survey_codebook': snapshot.get('survey_codebook') or cached.get('choices') or {},
        }, rows, get_py_cell_value)
        if operation == 'catalog':
            return Response({'questions': questions})
        groups = request.data.get('groups', [])
        if operation in ('validate', 'save-settings'):
            validate_groups(groups, questions)
            if operation == 'save-settings':
                save_form_settings(snapshot['project_id'], snapshot['form_id'], {
                    'question_linkage': {'groups': groups},
                }, request.user)
            return Response({'success': True})
        if operation != 'preview':
            raise ValueError('Unknown question linkage operation.')
        kind = request.data.get('kind')
        reason = request.data.get('reason')
        if kind not in ('correction', 'simulation'):
            raise ValueError('Choose evidence-based correction or distribution simulation.')
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError('Describe the evidence supporting the correction.')
        indices = request.data.get('original_indices')
        if (not isinstance(indices, list) or len(indices) != len(rows)
                or any(type(i) is not int or not 0 <= i < len(snapshot['rows']) for i in indices)
                or len(set(indices)) != len(indices)):
            raise ValueError('The working rows do not match the source row identifiers.')
        protected_rows = []
        edited_rows, changes, distributions = preview(
            rows, questions, groups, request.data.get('edits'), get_py_cell_value, protected_rows,
        )
        for protected in protected_rows:
            protected['source_row'] = indices[protected['row']] + 1
        for change in changes:
            change['source_row'] = indices[change['row']] + 1
        audit = {
            'kind': kind, 'reason': reason, 'source_file_id': file_id, 'groups': groups,
            'changes': changes, 'distributions': distributions, 'previewed_at': timezone.now().isoformat(),
            'protected_rows': protected_rows,
        }
        signature = signing.Signer(salt='question-linkage').sign_object({
            'audit': _linkage_digest(audit), 'result': _linkage_digest(edited_rows),
        })
        return Response({'audit': audit, 'signature': signature})
    except (ValueError, signing.BadSignature) as exc:
        return Response({'error': str(exc)}, status=400)


def _linkage_digest(value):
    # Browser JSON serialization writes integral numbers without a decimal part.
    def normalize(item):
        if isinstance(item, float) and item.is_integer():
            return int(item)
        if isinstance(item, list):
            return [normalize(entry) for entry in item]
        if isinstance(item, dict):
            return {key: normalize(entry) for key, entry in item.items()}
        return item

    return sha256(json.dumps(normalize(value), sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _read_linkage_approval(approval, file_id, salt):
    if not isinstance(approval, dict) or not isinstance(approval.get('audit'), dict) or not isinstance(approval.get('signature'), str):
        raise ValueError('A linkage approval is incomplete.')
    audit = approval['audit']
    signed = signing.Signer(salt=salt).unsign_object(approval['signature'])
    if audit.get('source_file_id') != file_id or signed['audit'] != _linkage_digest(audit):
        raise ValueError('The linkage approval does not match this preview.')
    return audit, signed


@api_view(['POST'])
@permission_classes([AllowAny])
def save_cleaned_export(request, file_id):
    from .question_linkage import records

    rows = request.data.get('rows')
    if not rows:
        return Response({'error': 'No cleaned rows provided'}, status=400)
    snapshot = _archive_query(file_id, request.data.get('project_id')).values_list('snapshot', flat=True).first()
    if snapshot is None:
        return Response({'error': 'Original export snapshot not found'}, status=404)
    if snapshot.get('linkage_simulation'):
        return Response({'error': 'Open the source export to make further changes.'}, status=400)
    payload = {
        **snapshot, 'rows': rows, 'is_cleaned': True,
        'excel_styling': request.data.get('excel_styling', snapshot.get('styling', {})),
    }
    for key in ('custom_codebook', 'custom_header_labels', 'banner_cuts', 'row_reductions'):
        if key in request.data:
            payload[key] = request.data[key]
    try:
        history = list(snapshot.get('linkage_history', []))
        simulation = None
        approvals = records(request.data.get('linkage_approvals', []), 'Linkage approvals')
        for index, approval in enumerate(approvals):
            is_simulation = isinstance(approval.get('audit'), dict) and approval['audit'].get('kind') == 'simulation'
            salt = 'question-linkage' if is_simulation else 'question-linkage-correction'
            audit, signed = _read_linkage_approval(approval, file_id, salt)
            if is_simulation:
                if index != len(approvals) - 1 or signed['result'] != _linkage_digest(rows):
                    raise ValueError('The simulation rows must match the approved preview.')
                simulation = {**audit, 'approved_at': timezone.now().isoformat()}
            else:
                history.append(audit)
    except (ValueError, signing.BadSignature) as exc:
        return Response({'error': 'Invalid linkage preview approval.' if isinstance(exc, signing.BadSignature) else str(exc)}, status=400)
    if history or simulation:
        payload.update(linkage_history=history, linkage_source=file_id, linkage_simulation=simulation, is_cleaned=not simulation)
    from rest_framework.test import APIRequestFactory, force_authenticate
    sub_request = APIRequestFactory().post('/api/odk/export-excel/', payload, format='json')
    sub_request._approved_linkage_copy = bool(history or simulation)
    if request.user.is_authenticated:
        force_authenticate(sub_request, user=request.user)
    return export_odk_excel(sub_request)


@api_view(['DELETE', 'POST'])
@permission_classes([AllowAny])
def delete_exported_file(request, file_id):
    project_id = request.data.get('project_id') or request.query_params.get('project_id')
    deleted, _ = _archive_query(file_id, project_id).delete()
    return Response({'success': bool(deleted), 'message': 'File removed from project archive'})


@api_view(['GET'])
@permission_classes([AllowAny])
def get_header_distinct_values(request, project_id, form_id):
    """
    Returns distinct values and frequency counts across the entire submissions database
    for a chosen question or header, mapped to survey choices if available.
    """
    project_id = int(project_id)
    header_key = (request.GET.get('header') or request.GET.get('question') or request.GET.get('key') or '').strip()
    cache_key = f"{project_id}_{form_id}"

    import time
    now = time.time()
    cached = FORM_SUBMISSIONS_CACHE.get(cache_key)
    all_rows = None
    headers = None
    survey_payload = None

    if cached and isinstance(cached, dict) and cached.get('source') == 'live_odk':
        all_rows = cached.get('rows')
        headers = cached.get('headers')
        survey_payload = cached.get('survey_payload')

    if all_rows is None:
        token, _ = get_odk_session()
        if token:
            try:
                import urllib.parse
                encoded_form_id = urllib.parse.quote(str(form_id))
                base_url = f"{ODK_BASE_URL}/v1/projects/{project_id}/forms/{encoded_form_id}.svc/Submissions"
                raw_rows = fetch_odata_collection_chunked(base_url, token, batch_size=2000, timeout=TIMEOUT, max_workers=4)
                if raw_rows is not None:
                    all_rows = [flatten_odk_dict(r) for r in raw_rows]
                    seen_set = set()
                    seen_keys = []
                    for r in all_rows:
                        for k in r.keys():
                            if k not in seen_set:
                                seen_set.add(k)
                                seen_keys.append(k)
                    headers = seen_keys
            except OdkError:
                raise
            except Exception:
                raise OdkError('Could not process live ODK records.', 'odk_invalid_response') from None

        if all_rows is not None:
            FORM_SUBMISSIONS_CACHE[cache_key] = {
                'rows': all_rows,
                'headers': headers,
                'survey_payload': survey_payload,
                'source': 'live_odk',
                'ts': now
            }

    if all_rows is None:
        all_rows = []

    # Retrieve questionnaire choices & labels
    q_labels = {}
    q_choices = {}
    cached_survey = FORM_QUESTIONNAIRE_CACHE.get(cache_key)
    if not cached_survey:
        token, _ = get_odk_session()
        _ = get_form_questionnaire_labels(project_id, form_id, token)
        cached_survey = FORM_QUESTIONNAIRE_CACHE.get(cache_key)

    if cached_survey and isinstance(cached_survey, dict):
        q_labels = cached_survey.get('labels', {})
        q_choices = cached_survey.get('choices', {})

    # Build available header summaries
    available_header_summaries = []
    if headers:
        for h in headers:
            h_key = h if isinstance(h, str) else (h.get('key') or h.get('name') or '')
            h_label = (h.get('label') or q_labels.get(h_key) or h_key) if isinstance(h, dict) else (q_labels.get(h_key) or h_key)
            if h_key:
                available_header_summaries.append({
                    'key': h_key,
                    'label': h_label
                })

    if not header_key and available_header_summaries:
        header_key = next(
            (h['key'] for h in available_header_summaries if h['key'].lower() not in ('id', '__id', 'meta/instanceid')),
            available_header_summaries[0]['key']
        )

    if not header_key:
        return Response({
            "success": False,
            "message": "No header or submissions found",
            "available_headers": []
        })

    # Choice mapping for this header_key
    leaf = header_key.split('/')[-1].split('.')[-1]
    choice_list = q_choices.get(header_key) or q_choices.get(header_key.lower()) or q_choices.get(leaf) or q_choices.get(leaf.lower()) or []
    choice_label_map = {}
    for ch in choice_list:
        if isinstance(ch, dict):
            c_code = str(ch.get('code') if ch.get('code') is not None else (ch.get('name') or ch.get('value') or ''))
            c_label = str(ch.get('label') or ch.get('text') or c_code)
            if c_code:
                choice_label_map[c_code] = c_label
                choice_label_map[c_code.lower()] = c_label

    total_rows = len(all_rows)
    answered_count = 0
    empty_count = 0
    counts = {}

    for row in all_rows:
        val = get_py_cell_value(row, header_key)
        if val is None or val == '' or str(val).strip() in ('', '—', 'null', 'None'):
            empty_count += 1
        else:
            answered_count += 1
            s_val = str(val).strip()
            counts[s_val] = counts.get(s_val, 0) + 1

    distinct_values = []
    for s_val, count in counts.items():
        mapped_label = choice_label_map.get(s_val) or choice_label_map.get(s_val.lower())
        pct_ans = round((count / answered_count) * 100, 1) if answered_count > 0 else 0
        pct_tot = round((count / total_rows) * 100, 1) if total_rows > 0 else 0
        distinct_values.append({
            'value': s_val,
            'label': mapped_label,
            'count': count,
            'percentage_answered': pct_ans,
            'percentage_total': pct_tot
        })

    distinct_values.sort(key=lambda x: x['count'], reverse=True)

    header_label = q_labels.get(header_key) or q_labels.get(leaf) or header_key

    return Response({
        "success": True,
        "project_id": project_id,
        "form_id": form_id,
        "header": header_key,
        "label": header_label,
        "total_rows": total_rows,
        "answered_count": answered_count,
        "empty_count": empty_count,
        "distinct_count": len(distinct_values),
        "values": distinct_values,
        "available_headers": available_header_summaries
    })
