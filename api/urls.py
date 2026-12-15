from django.urls import path
from .views import health_check, status_info, register_user, login_user, logout_user, current_user, user_preferences
from .odk_views import (
    get_odk_projects,
    get_odk_forms,
    get_odk_submissions,
    get_external_screener,
    export_odk_excel,
    generate_codebook_template,
    parse_codebook_excel,
    upload_questionnaire,
    get_survey_choices,
    parse_outsource_file,
    get_form_entity_lists,
    get_entity_list_data,
    get_project_export_settings,
    save_project_export_settings,
    delete_outsource_file,
    translate_headers,
    get_project_exported_files,
    download_exported_file,
    get_exported_file_detail,
    save_cleaned_export,
    question_linkage,
    delete_exported_file,
    get_header_distinct_values
)

urlpatterns = [
    # Core API & Auth
    path('health/', health_check, name='health-check'),
    path('status/', status_info, name='status-info'),
    path('auth/register/', register_user, name='auth-register'),
    path('auth/login/', login_user, name='auth-login'),
    path('auth/logout/', logout_user, name='auth-logout'),
    path('auth/me/', current_user, name='auth-me'),
    path('auth/preferences/', user_preferences, name='user-preferences'),

    # ODK Central Endpoints
    path('odk/projects/', get_odk_projects, name='odk-projects'),
    path('odk/projects/<int:project_id>/forms/', get_odk_forms, name='odk-forms'),
    path('odk/projects/<int:project_id>/forms/<str:form_id>/submissions/', get_odk_submissions, name='odk-submissions'),
    path('odk/projects/<int:project_id>/forms/<str:form_id>/screener-data/', get_external_screener, name='odk-screener-data'),
    path('odk/projects/<int:project_id>/forms/<str:form_id>/upload-questionnaire/', upload_questionnaire, name='odk-upload-questionnaire'),
    path('odk/projects/<int:project_id>/forms/<str:form_id>/survey-choices/', get_survey_choices, name='odk-survey-choices'),
    path('odk/projects/<int:project_id>/forms/<str:form_id>/entity-lists/', get_form_entity_lists, name='odk-form-entity-lists'),
    path('odk/projects/<int:project_id>/forms/<str:form_id>/entity-lists/<str:dataset_name>/', get_entity_list_data, name='odk-entity-list-data'),
    path('odk/export-excel/', export_odk_excel, name='odk-export-excel'),
    path('odk/codebook-template/', generate_codebook_template, name='odk-codebook-template'),
    path('odk/parse-codebook/', parse_codebook_excel, name='odk-parse-codebook'),
    path('odk/parse-outsource-file/', parse_outsource_file, name='odk-parse-outsource-file'),
    path('odk/projects/<int:project_id>/forms/<str:form_id>/export-settings/', get_project_export_settings, name='odk-get-export-settings'),
    path('odk/projects/<int:project_id>/forms/<str:form_id>/save-settings/', save_project_export_settings, name='odk-save-export-settings'),
    path('odk/projects/<int:project_id>/forms/<str:form_id>/delete-outsource/', delete_outsource_file, name='odk-delete-outsource'),
    path('odk/translate-headers/', translate_headers, name='odk-translate-headers'),
    path('odk/projects/<int:project_id>/exported-files/', get_project_exported_files, name='odk-project-exported-files'),
    path('odk/exported-files/<str:file_id>/download/', download_exported_file, name='odk-download-exported-file'),
    path('odk/exported-files/<str:file_id>/detail/', get_exported_file_detail, name='odk-exported-file-detail'),
    path('odk/exported-files/<str:file_id>/save-cleaned/', save_cleaned_export, name='odk-save-cleaned-export'),
    path('odk/exported-files/<str:file_id>/question-linkage/', question_linkage, name='odk-question-linkage'),
    path('odk/exported-files/<str:file_id>/delete/', delete_exported_file, name='odk-delete-exported-file'),
    path('odk/projects/<int:project_id>/forms/<str:form_id>/distinct-values/', get_header_distinct_values, name='odk-distinct-values'),
]

