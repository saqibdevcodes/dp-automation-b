"""Utilities for detecting Urdu survey headers and suggesting English header titles."""

from concurrent.futures import Future, ThreadPoolExecutor
import json
import os
import re
import sys
import threading
import time
import unicodedata
import requests

_URDU_CHAR_RE = re.compile(r'[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]')
_PUNCT_STRIP_RE = re.compile(r'^[؟،۔?!.,:\s]+|[؟،۔?!.,:\s]+$')

_TRANSLATION_CACHE = {}
_CACHE_LOCK = threading.Lock()
_PROVIDER_COOLDOWN_UNTIL = {}
_DISK_CACHE_PATH = os.path.join(os.path.dirname(__file__), '.translation_cache.json')
_DISK_CACHE_ENABLED = 'unittest' not in ' '.join(sys.argv).lower()
_DISK_CACHE_LOADED = False


def _ensure_disk_cache_loaded():
    global _DISK_CACHE_LOADED
    if not _DISK_CACHE_ENABLED or _DISK_CACHE_LOADED:
        return
    with _CACHE_LOCK:
        if _DISK_CACHE_LOADED:
            return
        _DISK_CACHE_LOADED = True
        if not os.path.exists(_DISK_CACHE_PATH):
            return
        try:
            with open(_DISK_CACHE_PATH, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k, v in data.items():
                    if isinstance(k, str) and isinstance(v, str) and v.strip():
                        _TRANSLATION_CACHE.setdefault((k, True), (v.strip(), 'translated'))
        except Exception:
            pass


def _save_disk_cache():
    if not _DISK_CACHE_ENABLED:
        return
    try:
        payload = {
            k[0]: v[0]
            for k, v in _TRANSLATION_CACHE.items()
            if isinstance(k, tuple) and len(k) == 2 and k[1] is True and v[0] and v[1] == 'translated'
        }
        tmp_path = f"{_DISK_CACHE_PATH}.tmp"
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, _DISK_CACHE_PATH)
    except Exception:
        pass


def _is_provider_available(name):
    with _CACHE_LOCK:
        until = _PROVIDER_COOLDOWN_UNTIL.get(name, 0.0)
    return time.monotonic() >= until


def _set_provider_cooldown(name, seconds):
    with _CACHE_LOCK:
        _PROVIDER_COOLDOWN_UNTIL[name] = max(
            _PROVIDER_COOLDOWN_UNTIL.get(name, 0.0),
            time.monotonic() + float(seconds),
        )

# Curated offline survey & demographic Urdu-to-English fallback glossary.
URDU_SURVEY_GLOSSARY = {
    'نام': 'Name',
    'پورا نام': 'Full Name',
    'صارف کا نام': 'Respondent Name',
    'جواب دہندہ کا نام': 'Respondent Name',
    'عمر': 'Age',
    'جنس': 'Gender',
    'مرد': 'Male',
    'عورت': 'Female',
    'خاتون': 'Female',
    'شہر': 'City',
    'ضلع': 'District',
    'تحصیل': 'Tehsil',
    'صوبہ': 'Province',
    'علاقہ': 'Area',
    'دیہات': 'Village',
    'گاؤں': 'Village',
    'پتہ': 'Address',
    'موبائل نمبر': 'Mobile Number',
    'فون نمبر': 'Phone Number',
    'نمبر': 'Number',
    'ای میل': 'Email',
    'تاریخ': 'Date',
    'وقت': 'Time',
    'تعلیم': 'Education',
    'پیشہ': 'Occupation',
    'ملازمت': 'Employment',
    'عہدہ': 'Designation',
    'شعبہ': 'Department',
    'آمدنی': 'Income',
    'ماہانہ آمدنی': 'Monthly Income',
    'تنخواہ': 'Salary',
    'خاندان': 'Family',
    'گھرانہ': 'Household',
    'افراد': 'Members',
    'ازدواجی حیثیت': 'Marital Status',
    'شادی شدہ': 'Married',
    'رائے': 'Opinion',
    'تبصرہ': 'Comments',
    'تجاویز': 'Suggestions',
    'اطمینان': 'Satisfaction',
    'معیار': 'Quality',
    'قیمت': 'Price',
    'ذائقہ': 'Taste',
    'خوشبو': 'Aroma',
    'رنگ': 'Color',
    'پیکجنگ': 'Packaging',
    'برانڈ': 'Brand',
    'برینڈ': 'Brand',
    'مصنوعات': 'Product',
    'خریداری': 'Purchase',
    'استعمال': 'Usage',
    'تجربہ': 'Experience',
    'سروس': 'Service',
    'کسان': 'Farmer',
    'فصل': 'Crop',
    'زمین': 'Land',
    'پانی': 'Water',
    'آبپاشی': 'Irrigation',
    'جی ہاں': 'Yes',
    'ہاں': 'Yes',
    'نہیں': 'No',
    'معلوم نہیں': "Don't Know",
    'پتہ نہیں': "Don't Know",
    'کوئی نہیں': 'None',
    'دیگر': 'Other',
    'لاہور': 'Lahore',
    'کراچی': 'Karachi',
    'اسلام آباد': 'Islamabad',
    'راولپنڈی': 'Rawalpindi',
    'اسلام آباد / راولپنڈی': 'Islamabad / Rawalpindi',
    'گوجرانوالہ': 'Gujranwala',
    'ملتان': 'Multan',
    'فیصل آباد': 'Faisalabad',
    'پشاور': 'Peshawar',
    'کوئٹہ': 'Quetta',
    'حیدرآباد': 'Hyderabad',
    'سیالکوٹ': 'Sialkot',
    'سرگودھا': 'Sargodha',
    'بہاولپور': 'Bahawalpur',
    'سکھر': 'Sukkur',
    'ایبٹ آباد': 'Abbottabad',
    'غیر شادی شدہ': 'Single / Unmarried',
    'مکمل متفق': 'Strongly Agree',
    'متفق': 'Agree',
    'غیر جانبدار': 'Neutral',
    'غیر متفق': 'Disagree',
    'مکمل غیر متفق': 'Strongly Disagree',
    'بہت اچھا': 'Very Good',
    'اچھا': 'Good',
    'مناسب': 'Fair',
    'خراب': 'Poor',
    'بہت خراب': 'Very Poor',
    'مکمل مطمئن': 'Very Satisfied',
    'مطمئن': 'Satisfied',
    'غیر مطمئن': 'Dissatisfied',
    'بالکل مناسب': 'Just Right',
    'بالکل ٹھیک': 'Just Right',
    'بالکل درست': 'Just Right',
    'بالکل صحیح': 'Just Right',
    'مناسب ہے': 'Just Right',
    'نہ پسند نہ ناپسند': 'Neither liked nor disliked',
    'نہ تو پسند نہ ناپسند': 'Neither liked nor disliked',
    'نہ تو پسند اور نہ ہی ناپسند': 'Neither liked nor disliked',
    'نہ پسند کیا نہ ناپسند کیا': 'Neither liked nor disliked',
    'مقام': 'Location',
    'کیفیت': 'Condition',
    'حالت': 'Status',
    'تفصیل': 'Details',
    'سوال': 'Question',
    'آپ کا نام': 'Your Name',
    'آپ کا نام کیا ہے': 'What is your name',
    'آپ کی عمر': 'Your Age',
    'آپ کی عمر کیا ہے': 'What is your age',
    'آپ کی جنس': 'Your Gender',
    'آپ کا شہر': 'Your City',
    'آپ کا ضلع': 'Your District',
    'آپ کی تعلیم': 'Your Education',
    'آپ کی ماہانہ آمدنی': 'Your Monthly Income',
    'آپ کی ماہانہ آمدنی کتنی ہے': 'What is your monthly income',
    'آپ کا موبائل نمبر': 'Your Mobile Number',
    'آپ کا فون نمبر': 'Your Phone Number',
    'آپ کا پیشہ': 'Your Occupation',
    'خواتین': 'Female',
    'پاکستان': 'Pakistan',
    'مجموعی اطمینان': 'Overall Satisfaction',
    'مجموعی پسندیدگی': 'Overall Liking',
    'بہت زیادہ پسند': 'Liked Very Much',
    'پسند': 'Liked',
    'ناپسند': 'Disliked',
    'بہت ناپسند': 'Disliked Very Much',
    'انتہائی غیر مطمئن': 'Very Dissatisfied',
    'انتہائی مطمئن': 'Extremely Satisfied',
    'بہت زیادہ': 'Too Much',
    'کسی حد تک زیادہ': 'Somewhat Too Much',
    'کسی حد تک کم': 'Somewhat Too Little',
    'تھوڑا کم': 'Slightly Less',
    'تھوڑا زیادہ': 'Slightly More',
    'بہت کم': 'Too Little',
    'کبھی نہیں': 'Never',
    'شاذ و نادر': 'Rarely',
    'کبھی کبھار': 'Sometimes',
    'اکثر': 'Often',
    'ہمیشہ': 'Always',
    'روزانہ': 'Daily',
    'ہفتہ وار': 'Weekly',
    'ماہانہ': 'Monthly',
    'سالانہ': 'Yearly',
    'بالکل نہیں': 'Not At All',
    'یقینی طور پر': 'Definitely',
    'شاید': 'Maybe',
    'صنف': 'Gender',
    'عمر گروپ': 'Age Group',
    'کسٹمر': 'Customer',
    'صارف': 'Consumer',
    'برانچ': 'Branch',
    'سفارش': 'Recommendation',
}

URDU_SURVEY_GLOSSARY.update({
    'ناخواندہ': 'Illiterate',
    'ان پڑھ': 'No formal education',
    'پرائمری سے کم': 'Below primary',
    'پانچویں سے آٹھویں جماعت تک': 'Class 5 to 8',
    'میٹرک/ او لیول': 'Matric / O Level',
    'انٹرمیڈیٹ/ اے لیول': 'Intermediate / A Level',
    'گریجویٹ': 'Graduate',
    'پوسٹ گریجویٹ': 'Postgraduate',
    'غیر ہنر مند مزدور': 'Unskilled worker',
    'پیٹی ٹریڈر (خوانچہ فروش / ٹھیلے والا)': 'Petty trader (hawker / street vendor)',
    'ہنر مند مزدور': 'Skilled worker',
    'نان ایگزیکٹو اسٹاف (کلرک /سیلز مین)': 'Non-executive staff (clerk / salesperson)',
    'سپروائزر لیول': 'Supervisor level',
    'افسر/ایگزیکٹو چھوٹے دکاندار': 'Officer / executive / small shopkeeper',
    'لوئر /مڈل افسر/ایگزیکٹو': 'Lower / middle officer / executive',
    'سیلف امپلائڈ/پیشہ ورانہ خدمات دینے والے(ڈاکٹر/وکیل)': 'Self-employed / professional (doctor / lawyer)',
    'درمیانے درجے کے کاروباری': 'Medium-sized business owner',
    'سینئر ایگزیکٹو/افسر': 'Senior executive / officer',
    'بڑے کاروباری/ فیکٹری اونر': 'Large business / factory owner',
    'ریٹائرڈ': 'Retired',
    'گھریلو خاتون': 'Homemaker',
    'طالب علم': 'Student',
})

_URDU_CHAR_NORMALIZE_MAP = str.maketrans({
    '\u064a': '\u06cc',  # Arabic Yeh -> Urdu Yeh
    '\u0649': '\u06cc',  # Alef Maksura -> Urdu Yeh
    '\u0626': '\u06cc',  # Yeh with Hamza -> Urdu Yeh
    '\u0643': '\u06a9',  # Arabic Kaf -> Urdu Keheh
    '\u06c0': '\u06c1',  # Heh with Yeh above -> Heh Goal
    '\u0629': '\u06c1',  # Teh Marbuta -> Heh Goal
    '\u0647': '\u06c1',  # Arabic Heh -> Heh Goal
    '\u0623': '\u0627',  # Alef with Hamza above -> Alef
    '\u0625': '\u0627',  # Alef with Hamza below -> Alef
})
_URDU_DIACRITICS_RE = re.compile(r'[\u064b-\u065f\u0670\u0640\u200c\u200d]')
_Q_PREFIX_RE = re.compile(r'^(?:Q?\d+[\.):\-]\s*)', re.IGNORECASE)


def _normalize_urdu_for_lookup(text):
    """Canonicalize Arabic/Urdu keyboard variants, diacritics, and ZWNJ for reliable lookup."""
    if not text:
        return ''
    cleaned = ' '.join(unicodedata.normalize('NFKC', str(text)).split()).strip()
    cleaned = _URDU_DIACRITICS_RE.sub('', cleaned)
    cleaned = cleaned.translate(_URDU_CHAR_NORMALIZE_MAP)
    return _PUNCT_STRIP_RE.sub('', cleaned).strip()


_NORMALIZED_GLOSSARY = {}
for _g_k, _g_v in URDU_SURVEY_GLOSSARY.items():
    _norm_k = _normalize_urdu_for_lookup(_g_k)
    if _norm_k:
        _NORMALIZED_GLOSSARY.setdefault(_norm_k, _g_v)
    _NORMALIZED_GLOSSARY.setdefault(_PUNCT_STRIP_RE.sub('', _g_k).strip(), _g_v)

# Survey labels often contain layout spaces inside words (e.g. پرائمر ی).
# Match complete known labels without depending on those spaces.
_COMPACT_GLOSSARY = {re.sub(r'\s+', '', key): value for key, value in _NORMALIZED_GLOSSARY.items()}


def contains_urdu(text):
    """Return True if text contains Arabic/Urdu script characters."""
    if not text:
        return False
    return bool(_URDU_CHAR_RE.search(str(text)))


_JAR_EXACT_PHRASES = {
    'perfectly appropriate',
    'perfectly fitting',
    'perfectly fit',
    'perfectly suitable',
    'perfectly right',
    'perfectly okay',
    'perfectly ok',
    'perfectly fine',
    'perfectly balanced',
    'completely appropriate',
    'completely fitting',
    'completely fit',
    'completely suitable',
    'completely right',
    'totally appropriate',
    'totally fitting',
    'totally suitable',
    'totally right',
    'entirely appropriate',
    'entirely fitting',
    'absolutely appropriate',
    'absolutely fitting',
    'absolutely right',
    'exactly right',
    'exactly appropriate',
    'exactly fitting',
    'just about right',
    'about right',
    'just right',
    'spot on',
    'appropriate',
    'fitting',
    'just ideal',
}

_JAR_REGEX = re.compile(
    r'^(?:(?:perfectly|completely|totally|entirely|absolutely|exactly|just|quite|very)\s+)?'
    r'(?:appropriate|fitting|fit|suitable|right|balanced|ideal)$'
    r'|^just\s+about\s+right$'
    r'|^about\s+right$'
    r'|^neither\s+too\s+.+\s+nor\s+too\s+.+$',
    re.IGNORECASE,
)


def is_jar_midpoint_phrase(text):
    """Return True when text means 'Perfectly appropriate / Perfectly fitting / Just about right'."""
    if not text:
        return False
    cleaned = ' '.join(str(text).split()).strip()
    cleaned = re.sub(r'[.!?,;:\s]+$', '', cleaned).lower()
    if not cleaned:
        return False
    # Never alter Likert liking midpoints such as "Neither liked nor disliked"
    if 'liked' in cleaned or 'disliked' in cleaned:
        return False
    return cleaned in _JAR_EXACT_PHRASES or bool(_JAR_REGEX.match(cleaned))


def normalize_jar_midpoint_label(label, code=None, scale_codes=None):
    """
    Normalize JAR midpoint labels ('Perfectly appropriate', 'Perfectly fitting', etc.)
    to 'Just Right' when at the central code of a 5-point or 7-point scale
    (or unconditionally when scale_codes is omitted during translation).
    """
    if not label:
        return label
    if scale_codes is not None:
        try:
            sorted_codes = sorted({float(c) for c in scale_codes})
        except (ValueError, TypeError):
            return label
        if len(sorted_codes) not in (5, 7):
            return label
        try:
            num_code = float(code)
        except (ValueError, TypeError):
            return label
        mid_code = sorted_codes[len(sorted_codes) // 2]
        if num_code != mid_code:
            return label

    if is_jar_midpoint_phrase(label):
        return 'Just Right'
    return label


def lookup_english_label(key, english_labels):
    """Find a non-Urdu English label matching key (full, lowercase, or leaf)."""
    if not key or not isinstance(english_labels, dict):
        return ''
    s_key = str(key).strip()
    leaf = s_key.split('/')[-1].split('.')[-1]
    for candidate in (s_key, s_key.lower(), leaf, leaf.lower()):
        val = english_labels.get(candidate)
        if val and str(val).strip() and not contains_urdu(val):
            return str(val).strip()
    return ''


def lookup_english_choice_label(q_key, code, english_choices):
    """Find a non-Urdu English choice label for (q_key, code) if present."""
    if not q_key or code is None or not isinstance(english_choices, dict):
        return ''
    s_key = str(q_key).strip()
    leaf = s_key.split('/')[-1].split('.')[-1]
    s_code = str(code).strip()
    for candidate in (s_key, s_key.lower(), leaf, leaf.lower()):
        q_map = english_choices.get(candidate)
        if isinstance(q_map, dict):
            val = q_map.get(s_code) or q_map.get(code)
            if not val:
                # XLSForm codes may be serialized as either 1 or 1.0.
                for saved_code, label in q_map.items():
                    try:
                        same_code = float(saved_code) == float(code)
                    except (ValueError, TypeError):
                        same_code = False
                    if same_code:
                        val = label
                        break
            if val and str(val).strip() and not contains_urdu(val):
                return str(val).strip()
    return ''


def _clean_translation(text):
    if not text:
        return ''
    cleaned = ' '.join(str(text).split()).strip()
    return cleaned


_ERROR_TRANSLATION_MARKERS = (
    'mymemory warning',
    'please select two distinct languages',
    'query length limit exceeded',
    'invalid language pair',
    'no query specified',
)


def _is_valid_english_translation(text):
    cleaned = _clean_translation(text)
    if not cleaned or contains_urdu(cleaned):
        return False
    low = cleaned.lower()
    return not any(marker in low for marker in _ERROR_TRANSLATION_MARKERS)


def _parse_clients5_entry(entry):
    if isinstance(entry, str):
        return _clean_translation(entry)
    if isinstance(entry, list):
        # Format with sl=auto is [translated_text, detected_lang]
        if entry and isinstance(entry[0], str):
            return _clean_translation(entry[0])
        parts = []
        for sub in entry:
            if isinstance(sub, str):
                parts.append(sub)
            elif isinstance(sub, list) and sub and isinstance(sub[0], str):
                parts.append(sub[0])
        return _clean_translation(' '.join(parts))
    return ''


def _translate_via_clients5_batch(texts, sl='ur'):
    """Translate a list of texts using clients5.google.com/translate_a/t JSON array endpoint."""
    if not texts or not _is_provider_available('clients5'):
        return {}
    try:
        res = requests.post(
            'https://clients5.google.com/translate_a/t',
            params={'client': 'dict-chrome-ex', 'sl': sl, 'tl': 'en'},
            data={'q': list(texts)},
            timeout=8,
        )
        if res.status_code in (403, 429):
            _set_provider_cooldown('clients5', 120)
            return {}
        if not res.ok:
            return {}
        data = res.json()
        if isinstance(data, list) and len(data) == len(texts):
            out = {}
            for src, item in zip(texts, data):
                cleaned = _parse_clients5_entry(item)
                if _is_valid_english_translation(cleaned) and cleaned != _clean_translation(src):
                    out[src] = cleaned
            return out
    except Exception:
        pass
    return {}


def _translate_via_google(text):
    # 1. Try multi/single clients5 endpoint first (significantly higher quota & exact JSON array output)
    if _is_provider_available('clients5'):
        res_map = _translate_via_clients5_batch([text], sl='ur')
        if res_map.get(text):
            return res_map[text]
        res_auto = _translate_via_clients5_batch([text], sl='auto')
        if res_auto.get(text):
            return res_auto[text]

    # 2. Fallback to translate.googleapis.com if not rate-limited
    if not _is_provider_available('google_gtx'):
        return ''
    try:
        res = requests.get(
            'https://translate.googleapis.com/translate_a/single',
            params={
                'client': 'gtx',
                'sl': 'ur',
                'tl': 'en',
                'dt': 't',
                'q': text,
            },
            timeout=6,
        )
        if res.status_code in (403, 429):
            _set_provider_cooldown('google_gtx', 120)
            return ''
        if not res.ok:
            return ''
        data = res.json()
        if isinstance(data, list) and data and isinstance(data[0], list):
            joined = ''.join(seg[0] for seg in data[0] if isinstance(seg, list) and seg and seg[0])
            cleaned = _clean_translation(joined)
            if _is_valid_english_translation(cleaned):
                return cleaned
    except Exception:
        pass
    return ''


def _translate_batch_google(texts):
    """Translate multiple unique strings cleanly in one or two batched HTTP calls."""
    if not texts:
        return {}
    if len(texts) == 1:
        val = _translate_via_google(texts[0])
        return {texts[0]: val} if val else {}

    out = {}
    if _is_provider_available('clients5'):
        out.update(_translate_via_clients5_batch(texts, sl='ur'))
        remaining = [t for t in texts if t not in out]
        if remaining and _is_provider_available('clients5'):
            out.update(_translate_via_clients5_batch(remaining, sl='auto'))
        if len(out) == len(texts):
            return out

    # Fallback newline-batch on google_gtx only for any items still untranslated
    missing = [t for t in texts if t not in out]
    if missing and _is_provider_available('google_gtx'):
        joined_query = '\n'.join(missing)
        try:
            res = requests.get(
                'https://translate.googleapis.com/translate_a/single',
                params={
                    'client': 'gtx',
                    'sl': 'ur',
                    'tl': 'en',
                    'dt': 't',
                    'q': joined_query,
                },
                timeout=8,
            )
            if res.status_code in (403, 429):
                _set_provider_cooldown('google_gtx', 120)
            elif res.ok:
                data = res.json()
                if isinstance(data, list) and data and isinstance(data[0], list):
                    full_text = ''.join(seg[0] for seg in data[0] if isinstance(seg, list) and seg and seg[0])
                    lines = [ln.strip() for ln in full_text.split('\n')]
                    while lines and not lines[-1] and len(lines) > len(missing):
                        lines.pop()
                    if len(lines) == len(missing):
                        for src, tgt in zip(missing, lines):
                            cleaned = _clean_translation(tgt)
                            if _is_valid_english_translation(cleaned):
                                out[src] = cleaned
        except Exception:
            pass
    return out


def _translate_via_mymemory(text):
    if not _is_provider_available('mymemory'):
        return ''
    try:
        res = requests.get(
            'https://api.mymemory.translated.net/get',
            params={'q': text, 'langpair': 'ur|en'},
            timeout=6,
        )
        if res.status_code in (403, 429):
            _set_provider_cooldown('mymemory', 1800)
            return ''
        if not res.ok:
            return ''
        data = res.json()
        translated = data.get('responseData', {}).get('translatedText', '')
        low = str(translated or '').lower()
        if any(marker in low for marker in _ERROR_TRANSLATION_MARKERS):
            _set_provider_cooldown('mymemory', 1800)
            return ''
        cleaned = _clean_translation(translated)
        if _is_valid_english_translation(cleaned):
            return cleaned
    except Exception:
        pass
    return ''


def _lookup_glossary_exact(text):
    """Match full text (with optional numeric/Q prefix preserved) against the normalized glossary."""
    cleaned = _clean_translation(text)
    if not cleaned:
        return ''
    candidates = [
        _PUNCT_STRIP_RE.sub('', cleaned),
        _normalize_urdu_for_lookup(cleaned),
    ]
    for cand in candidates:
        if cand in _NORMALIZED_GLOSSARY:
            return _NORMALIZED_GLOSSARY[cand]
        if cand in URDU_SURVEY_GLOSSARY:
            return URDU_SURVEY_GLOSSARY[cand]

    compact = re.sub(r'\s+', '', _normalize_urdu_for_lookup(cleaned))
    if compact in _COMPACT_GLOSSARY:
        return _COMPACT_GLOSSARY[compact]

    m_pref = _Q_PREFIX_RE.match(cleaned)
    if m_pref:
        rest = cleaned[m_pref.end():].strip()
        for cand in (_PUNCT_STRIP_RE.sub('', rest), _normalize_urdu_for_lookup(rest)):
            if cand in _NORMALIZED_GLOSSARY:
                return f"{m_pref.group(0).strip()} {_NORMALIZED_GLOSSARY[cand]}"
    return ''


def _translate_via_glossary(text):
    exact = _lookup_glossary_exact(text)
    if exact:
        return exact

    # Whole-phrase/complete-word substitution fallback when offline:
    # only accept when every Urdu token was successfully matched so partial fragments
    # never drop half the sentence silently.
    remaining = _normalize_urdu_for_lookup(text)
    if not remaining:
        return ''
    sorted_terms = sorted(_NORMALIZED_GLOSSARY.keys(), key=len, reverse=True)
    translated_parts = []
    matched_any = False

    while remaining:
        remaining = remaining.lstrip()
        if not remaining:
            break
        matched_term = None
        for term in sorted_terms:
            if remaining.startswith(term):
                after = remaining[len(term):]
                if not after or after[0].isspace() or after[0] in '؟،۔?!.,:':
                    matched_term = term
                    break
        if matched_term:
            translated_parts.append(_NORMALIZED_GLOSSARY[matched_term])
            remaining = remaining[len(matched_term):]
            matched_any = True
        else:
            next_space = remaining.find(' ')
            token = remaining if next_space == -1 else remaining[:next_space]
            if contains_urdu(token):
                return ''
            translated_parts.append(token)
            remaining = '' if next_space == -1 else remaining[next_space + 1:]

    if not matched_any:
        return ''
    return _clean_translation(' '.join(translated_parts))


def suggest_english_header(
    text,
    key='',
    english_labels=None,
    allow_network=True,
    force=False,
    question_key='',
    choice_code=None,
    english_choices=None,
):
    """Suggest an English header or response label for an Urdu (or forced) string."""
    raw_text = _clean_translation(text)
    is_urdu = contains_urdu(raw_text)

    # 1. Questionnaire's own English translation column (choice label or question label)
    if question_key and choice_code is not None:
        q_eng = lookup_english_choice_label(question_key, choice_code, english_choices)
        if q_eng and (is_urdu or force):
            return {
                'key': key,
                'text': raw_text,
                'is_urdu': is_urdu,
                'suggestion': normalize_jar_midpoint_label(q_eng),
                'source': 'questionnaire_en',
            }
    else:
        q_eng = lookup_english_label(key, english_labels)
        if q_eng and (is_urdu or force):
            return {
                'key': key,
                'text': raw_text,
                'is_urdu': is_urdu,
                'suggestion': q_eng,
                'source': 'questionnaire_en',
            }

    if not raw_text or (not is_urdu and not force):
        return {
            'key': key,
            'text': raw_text,
            'is_urdu': is_urdu,
            'suggestion': '',
            'source': 'none',
        }

    _ensure_disk_cache_loaded()
    norm_cache_text = _normalize_urdu_for_lookup(raw_text) or raw_text
    cache_key = (norm_cache_text, bool(allow_network))
    if not force:
        with _CACHE_LOCK:
            cached = _TRANSLATION_CACHE.get(cache_key)
        if cached is not None and cached[0]:
            sug_val = cached[0]
            if sug_val and (question_key or choice_code is not None):
                sug_val = normalize_jar_midpoint_label(sug_val)
            return {
                'key': key,
                'text': raw_text,
                'is_urdu': is_urdu,
                'suggestion': sug_val,
                'source': cached[1],
            }

    suggestion = ''
    source = 'none'

    # Check exact/normalized glossary match first when text is a known term
    exact_glossary = _lookup_glossary_exact(raw_text)
    if exact_glossary:
        suggestion = exact_glossary
        source = 'glossary'
    elif allow_network:
        suggestion = _translate_via_google(raw_text) or _translate_via_mymemory(raw_text)
        if suggestion:
            source = 'translated'

    if not suggestion:
        suggestion = _translate_via_glossary(raw_text)
        if suggestion:
            source = 'glossary'

    # Normalize JAR midpoint translations (e.g. "Perfectly appropriate" / "Perfectly fitting" -> "Just Right")
    if suggestion and (question_key or choice_code is not None):
        suggestion = normalize_jar_midpoint_label(suggestion)

    # Never poison the cache with empty rate-limit/network failures
    if suggestion:
        with _CACHE_LOCK:
            _TRANSLATION_CACHE[cache_key] = (suggestion, source)
            if source == 'translated':
                _save_disk_cache()

    return {
        'key': key,
        'text': raw_text,
        'is_urdu': is_urdu,
        'suggestion': suggestion,
        'source': source,
    }


def translate_headers_batch(
    items,
    english_labels=None,
    english_choices=None,
    allow_network=True,
    force=False,
):
    """Translate a list of {key, text} header or response descriptors reliably with deduplication."""
    valid_items = [it for it in (items or []) if isinstance(it, dict) and it.get('key')]
    if not valid_items:
        return []

    _ensure_disk_cache_loaded()
    batch_resolved = {}

    # Pre-warm cache using chunked batch requests for unique uncached texts
    if allow_network:
        unique_texts = []
        seen_norm = set()
        for item in valid_items:
            raw_text = _clean_translation(item.get('text', ''))
            if not raw_text:
                continue
            is_urdu = contains_urdu(raw_text)
            if not is_urdu and not force:
                continue
            q_key = item.get('question_key', '')
            c_code = item.get('code')
            if q_key and c_code is not None and lookup_english_choice_label(q_key, c_code, english_choices):
                continue
            if not (q_key and c_code is not None) and lookup_english_label(item.get('key', ''), english_labels):
                continue
            if _lookup_glossary_exact(raw_text):
                continue
            norm_k = _normalize_urdu_for_lookup(raw_text) or raw_text
            if norm_k in seen_norm:
                continue
            seen_norm.add(norm_k)
            if not force:
                with _CACHE_LOCK:
                    cached = _TRANSLATION_CACHE.get((norm_k, True))
                if cached and cached[0]:
                    continue
            unique_texts.append((raw_text, norm_k))

        chunk_size = 15
        saved_any = False
        for start in range(0, len(unique_texts), chunk_size):
            chunk_pairs = unique_texts[start:start + chunk_size]
            batch_map = _translate_batch_google([p[0] for p in chunk_pairs])
            if batch_map:
                with _CACHE_LOCK:
                    for raw_txt, norm_k in chunk_pairs:
                        translated_txt = batch_map.get(raw_txt)
                        if translated_txt:
                            _TRANSLATION_CACHE[(norm_k, True)] = (translated_txt, 'translated')
                            batch_resolved[norm_k] = translated_txt
                            saved_any = True
        if saved_any:
            with _CACHE_LOCK:
                _save_disk_cache()

    fallback_results = {}
    fallback_lock = threading.Lock()

    def _worker(item):
        raw_text = _clean_translation(item.get('text', ''))
        norm_k = _normalize_urdu_for_lookup(raw_text) or raw_text
        q_key = item.get('question_key', '')
        c_code = item.get('code')
        # A shared Urdu phrase may have different questionnaire English labels.
        questionnaire_english = (lookup_english_choice_label(q_key, c_code, english_choices)
                                 if q_key and c_code is not None else
                                 lookup_english_label(item.get('key', ''), english_labels))
        if questionnaire_english:
            return suggest_english_header(
                raw_text, key=item.get('key', ''), english_labels=english_labels,
                english_choices=english_choices, question_key=q_key, choice_code=c_code,
                allow_network=False, force=force,
            )
        if norm_k in batch_resolved:
            q_key = item.get('question_key', '')
            c_code = item.get('code')
            sug_val = batch_resolved[norm_k]
            if q_key or c_code is not None:
                sug_val = normalize_jar_midpoint_label(sug_val)
            return {
                'key': item.get('key', ''),
                'text': raw_text,
                'is_urdu': contains_urdu(raw_text),
                'suggestion': sug_val,
                'source': 'translated',
            }
        # Share even failed fallback attempts within this request. Without this,
        # repeated options each repeated the same slow provider timeouts.
        with fallback_lock:
            owner = norm_k not in fallback_results
            future = fallback_results.setdefault(norm_k, Future())
        if owner:
            try:
                future.set_result(suggest_english_header(raw_text, allow_network=allow_network, force=force))
            except Exception as error:
                future.set_exception(error)
        resolved = future.result()
        suggestion = resolved['suggestion']
        if q_key or c_code is not None:
            suggestion = normalize_jar_midpoint_label(suggestion)
        return {**resolved, 'key': item.get('key', ''), 'text': raw_text, 'suggestion': suggestion}

    workers = min(3, len(valid_items))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        return list(executor.map(_worker, valid_items))


def translate_response_codebook(codebook, question_keys, english_choices=None):
    """Translate remaining Urdu labels, preserving codes, raw values and English edits."""
    result = dict(codebook)
    items = []
    targets = {}
    for key in dict.fromkeys(question_keys):
        leaf = str(key).split('/')[-1].split('.')[-1]
        definitions = next((codebook.get(alias) for alias in
                            (key, str(key).lower(), leaf, leaf.lower(), leaf.upper())
                            if codebook.get(alias)), [])
        if isinstance(definitions, dict):
            definitions = [dict(label, code=code) if isinstance(label, dict)
                           else {'code': code, 'label': label}
                           for code, label in definitions.items()]
        if not isinstance(definitions, list):
            continue
        choices = [dict(ch) if isinstance(ch, dict) else {'code': ch, 'label': str(ch)}
                   for ch in definitions]
        for index, choice in enumerate(choices):
            label = choice.get('label')
            if choice.get('code') is None or not contains_urdu(label):
                continue
            item_key = f'resp::{key}::{index}'
            items.append({'key': item_key, 'text': label, 'question_key': key, 'code': choice['code']})
            targets[item_key] = choice
        if choices:
            result[key] = choices
    for item in translate_headers_batch(items, english_choices=english_choices):
        suggestion = item.get('suggestion')
        if _is_valid_english_translation(suggestion):
            targets[item['key']]['label'] = suggestion
    return result

