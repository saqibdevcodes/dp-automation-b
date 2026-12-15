import hashlib
import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from api.models import ArchivedExport, FormData, LegacyImport
from api.persistence import snapshot_headers


class Command(BaseCommand):
    help = 'Import legacy form files and export archives into the database once. Original files are retained.'

    def add_arguments(self, parser):
        parser.add_argument('--source', default=str(settings.BASE_DIR / 'storage' / 'project_settings'))

    @transaction.atomic
    def handle(self, *args, **options):
        root = Path(options['source']).resolve()
        key = hashlib.sha256(str(root).encode()).hexdigest()
        if LegacyImport.objects.filter(pk=key).exists():
            self.stdout.write('Legacy workspace data was already imported.')
            return
        if not root.exists():
            self.stdout.write('No legacy workspace storage to import.')
            return

        def read_json(path, default):
            if not path.exists():
                return default
            try:
                return json.loads(path.read_text(encoding='utf-8'))
            except (ValueError, OSError) as error:
                raise CommandError(f'Could not import {path.name}: {error}') from error

        forms = exports = 0
        for project in root.glob('proj_*'):
            try:
                project_id = int(project.name[5:])
            except ValueError:
                continue
            for folder in project.iterdir():
                if not folder.is_dir() or folder.name == 'exports':
                    continue
                legacy_settings = read_json(folder / 'export_settings.json', {})
                outsource = read_json(folder / 'outsource_data.json', None)
                source_file = None
                filename = (outsource or {}).get('filename', '')
                if filename:
                    candidate = folder / Path(filename).name
                    if candidate.is_file():
                        source_file = candidate.read_bytes()
                record, created = FormData.objects.get_or_create(project_id=project_id, form_id=folder.name)
                if created or not record.legacy_settings:
                    record.legacy_settings = legacy_settings
                if record.outsource_data is None:
                    record.outsource_data = outsource
                    record.source_filename = Path(filename).name
                    record.source_file = source_file
                record.save()
                forms += 1
            archive = project / 'exports'
            for summary in read_json(archive / 'exports_manifest.json', []):
                file_id = summary.get('file_id')
                if not file_id or Path(file_id).name != file_id:
                    raise CommandError('Invalid legacy archive identifier.')
                workbook = archive / f'{file_id}.xlsx'
                snapshot = read_json(archive / f'snapshot_{file_id}.json', {})
                if not workbook.exists():
                    self.stderr.write(f'Skipped missing legacy workbook {file_id}.')
                    continue
                created_at = parse_datetime(summary.get('created_at') or '') or timezone.now()
                if timezone.is_naive(created_at):
                    created_at = timezone.make_aware(created_at)
                _, created = ArchivedExport.objects.get_or_create(file_id=file_id, defaults={
                    'project_id': project_id, 'form_id': summary.get('form_id') or snapshot.get('form_id') or 'form',
                    'summary': summary, 'snapshot': snapshot, 'headers': snapshot_headers(snapshot),
                    'content': workbook.read_bytes(), 'created_at': created_at,
                })
                exports += int(created)
        LegacyImport.objects.create(source_key=key)
        self.stdout.write(self.style.SUCCESS(f'Imported {forms} forms and {exports} saved exports into the database.'))
