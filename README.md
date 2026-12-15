# Backend persistence

Accounts, form preferences, external uploads, questionnaire definitions, and saved workbooks are stored in Django's configured database. Header selections and export preferences are scoped to the signed-in account, project, and form. Uploaded source data and the export archive belong to the project/form workspace.

After updating or deploying the backend, run from this directory:

```powershell
venv/Scripts/python.exe manage.py migrate --noinput
venv/Scripts/python.exe manage.py import_workspace_storage
```

The import copies existing `storage/project_settings` files into the active database once and keeps the originals. Running it again does not restore exports deleted after import. Back up the database separately after this migration.

Check `/api/health/` to confirm which database the running process uses. The current settings fall back to SQLite when MySQL cannot be reached, so run migration commands with access to the same database as the application server.

Sign in again after upgrading from the old placeholder login tokens. Existing database accounts remain valid. The API now issues database-backed authentication tokens.

For a separately hosted backend, configure the frontend's `VITE_API_BASE_URL` (for example, `https://your-server.example/api`). Without that setting, the frontend uses its own hostname on backend port 8000.

Database columns follow Tabulation groups by default: selected member fields become one column containing their assigned group codes. Customize Database Groups to define nested groups, add named output copies showing codes, labels, or both, and optionally retain source fields. Multiple matches use `; ` by default; unmatched groups remain blank. `database_groups: null` follows Tabulation groups, while `database_groups: []` keeps the original source columns. Nested groups contribute their own code to their parent and can also export their detailed member codes in separate output columns. Layouts are stored with form preferences and export snapshots.

For a multi-select question such as S14, choose **Split question into option columns** in Database Groups. Select the question to load its codebook options and observed codes, then edit the option labels, source codes, export codes and column order. Each selection goes in its matching fixed option column; unselected options remain blank. The question heading spans the option columns in both the preview and Excel, with an additional heading row when rotations are enabled. Options may display assigned codes, labels, or both, and the original response column can be retained. Unknown response codes stop export with the row and missing option so no selections are silently dropped. This layout uses a `question_options` entry inside `database_groups` and is saved with existing form preferences and export snapshots.

Drag Database preview headers to reorder the exported columns. Drag a question heading to move its entire option block; drag option headers within that block to reorder its choices. Headers stay within their rotation. Focus a header and use Alt + Left/Right for keyboard reordering, or use Reset column order to restore the generated layout. The output order is saved per account and form as `database_column_order` and included in export snapshots, separately from source-field placement.

Validation:

```powershell
venv/Scripts/python.exe manage.py test api.test_persistence
venv/Scripts/python.exe -m unittest test_outsource_export_codes test_tabulation_choices test_tabulation_groups test_database_groups test_header_customization test_response_translation test_question_metrics test_header_rotations
```

In Configure Columns, answer OK to the rotations question, enter a count from 1 to 100, and confirm OK. Click each numbered bubble to select and order its headers. Common columns appear first, followed by the numbered blocks; a header selected in multiple bubbles appears in each block. The Database preview and Excel export follow this layout, and Tabulation uses matching rotation sections. Selections are saved per account and form. Complete every rotation before exporting; reducing the count returns headers used only by removed rotations to Common columns.
