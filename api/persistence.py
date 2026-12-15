from django.db import transaction
from .models import FormData, FormPreference


def load_form_settings(project_id, form_id, user=None):
    defaults = FormData.objects.filter(project_id=project_id, form_id=form_id).values_list('legacy_settings', flat=True).first() or {}
    if user is not None and user.is_authenticated:
        own = FormPreference.objects.filter(user=user, project_id=project_id, form_id=form_id).values_list('settings', flat=True).first() or {}
        return {**defaults, **own}
    return defaults


@transaction.atomic
def save_form_settings(project_id, form_id, updates, user=None):
    if user is not None and user.is_authenticated:
        record, _ = FormPreference.objects.get_or_create(user=user, project_id=project_id, form_id=form_id)
        record = FormPreference.objects.select_for_update().get(pk=record.pk)
        record.settings = {**record.settings, **updates}
        record.save(update_fields=['settings', 'updated_at'])
        return record.settings
    record, _ = FormData.objects.get_or_create(project_id=project_id, form_id=form_id)
    record = FormData.objects.select_for_update().get(pk=record.pk)
    record.legacy_settings = {**record.legacy_settings, **updates}
    record.save(update_fields=['legacy_settings', 'updated_at'])
    return record.legacy_settings


def snapshot_headers(snapshot):
    labels = dict(snapshot.get('custom_header_labels') or {})
    for source in (snapshot.get('selected_headers'), snapshot.get('all_headers')):
        for item in source if isinstance(source, list) else ():
            if isinstance(item, dict):
                key = item.get('key') or item.get('name') or item.get('id')
                label = item.get('label') or item.get('text') or item.get('title')
                if key and label and not labels.get(str(key)):
                    labels[str(key)] = str(label)
    keys = {}
    headers = snapshot.get('selected_headers', snapshot.get('ordered_header_keys', []))
    for item in headers if isinstance(headers, list) else ():
        key = (item.get('key') or item.get('name') or item.get('id')) if isinstance(item, dict) else item
        if key:
            keys[str(key)] = None
    return [{'key': key, 'label': str(labels.get(key) or key)} for key in keys]
