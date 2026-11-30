# QForge — AI Flush Context

Leave an accurate, **concise** handoff here when work pauses — a few bullets
per item, not exhaustive prose. This file tracks *current state*, not
history: full root-cause writeups and verification detail belong in the
relevant GitHub issue's comments (posted as each fix lands) and in commit
messages once committed — don't duplicate them here. Replace stale sections
outright rather than appending to them. Do not record passwords, tokens,
hostnames, customer data, or unredacted SQL.

## Current state (as of 2026-10-20)

**Branch:** `master`. Tier 1 "features users expect" (#351–#358) built in
the working tree. **Not committed. Tests are written but not run. The app
has not been launched, so no UI flow has been exercised.**
- #351 SSL/TLS: `utils/ssl_config.py`, `services/db_service.py`, connection dialog.
- #352 From URL: `utils/connection_url.py`, connection dialog.
- #353 Backup: `services/backup.py`, `ui/backup_dialog.py`.
- #354 Chart: `services/chart_model.py`, `ui/chart_dialog.py`. QtCharts was added to `QForge.spec`.
- #355 Row sidebar: `ui/row_detail_panel.py`. #356 FK picker: `services/fk_lookup.py`, `ui/fk_picker_dialog.py`.
- #357 Server Activity and #358 Users & Privileges: `services/server_activity.py`, `services/user_admin.py`, their dialogs, `ui/dedicated_db_worker.py`.
- Wiring: `ui/editable_table.py`, `ui/sql_tab.py`, `ui/table_view_widget.py`, `ui/connection_panel.py`, main.py Database menu. README is updated.
- Known, unfixed: `DbService.is_connected`/`kill_current_query` connect to the original host and bypass the SSH tunnel (this predates this work).
- #376 is still open: the user-facing copy still says Pro $49.
