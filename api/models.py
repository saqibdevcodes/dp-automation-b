from django.conf import settings
from django.db import models


class FormData(models.Model):
    project_id = models.PositiveBigIntegerField()
    form_id = models.CharField(max_length=255)
    legacy_settings = models.JSONField(default=dict)
    outsource_data = models.JSONField(null=True, blank=True)
    source_filename = models.CharField(max_length=255, blank=True)
    source_file = models.BinaryField(null=True, blank=True)
    questionnaire = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['project_id', 'form_id'], name='unique_form_data')]


class FormPreference(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    project_id = models.PositiveBigIntegerField()
    form_id = models.CharField(max_length=255)
    settings = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'project_id', 'form_id'], name='unique_user_form_preferences')]


class UserPreference(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    settings = models.JSONField(default=dict)


class ArchivedExport(models.Model):
    file_id = models.CharField(max_length=80, primary_key=True)
    project_id = models.PositiveBigIntegerField(db_index=True)
    form_id = models.CharField(max_length=255)
    summary = models.JSONField(default=dict)
    snapshot = models.JSONField(default=dict)
    headers = models.JSONField(default=list)
    content = models.BinaryField()
    created_at = models.DateTimeField()

    class Meta:
        ordering = ['-created_at', '-file_id']


class LegacyImport(models.Model):
    source_key = models.CharField(max_length=64, primary_key=True)
    imported_at = models.DateTimeField(auto_now_add=True)
