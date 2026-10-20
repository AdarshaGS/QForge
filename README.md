# QForge

QForge is a desktop SQL client for exploring and working with **MySQL** and
**PostgreSQL** databases. Built with Python and PySide6, it combines a SQL
editor, schema browser, editable data grids, connection profiles, and
query-analysis tools in a focused native interface.

It is currently macOS-oriented: the included build script produces a macOS
app and user settings are stored under `~/Library/Application Support/QForge`.

## What you can do

- Connect to MySQL and PostgreSQL; keep several database connections open at
  once in separate top-level tabs.
- Connect to MySQL or PostgreSQL through an SSH tunnel using a password or
  private key, with per-connection SSL/TLS (require, verify CA, verify CA +
  hostname, client certificates).
- Fill a new connection from a pasted URL (`postgres://…`, `mysql://…`,
  `jdbc:` URLs included).
- Save, group, search, reorder, test, and reconnect connection profiles.
- Browse tables, views, functions, columns, indexes, and foreign keys.
- Open tables in paginated data views, sort columns, filter data, and follow
  foreign-key relationships.
- Write and run single statements or SQL scripts with multiple statements.
- Use syntax highlighting, schema-aware completion, SQL formatting, snippets,
  find/replace, line comments, and editor zoom.
- Edit result-grid rows inline, add or delete rows, preview generated changes,
  then commit or revert them.
- Create or alter tables from the UI.
- Import data into a query tab from CSV, JSON, or Excel, or import CSV/TSV
  rows directly into a table.
- Export query results as CSV, JSON, Excel, or SQL `INSERT` statements.
- Keep query history, pin query tabs for later sessions, and restore the last
  workspace.
- Compare two query results with the built-in verifier, including row/column
  differences, aggregates, timings, and available `EXPLAIN` plans.
- Chart query results (bar, line, area, pie, scatter), view and edit a row
  in a sidebar with JSON pretty-printing, and pick foreign-key values from
  the referenced table.
- Back up a database with `pg_dump`/`mysqldump`, watch and cancel server
  sessions, and manage users and privileges.
- Switch between light and dark themes, cancel running queries, and check for
  application updates.

## Free vs. Pro

QForge Free covers everyday database work with no license required and no
internet connection needed: unlimited connections, the SQL editor and result
grid, the schema explorer, the query analyzer (cost/profile and query
compare with `EXPLAIN`), and a basic ER diagram. A few things are capped or
reserved for Pro —

| | Free | Pro |
| --- | --- | --- |
| Saved connections | Unlimited | Unlimited |
| Query tabs per connection | 5 | Unlimited |
| Query history | 100 entries | Unlimited |
| ER diagram | First 10 tables | Full diagram |
| Schema Compare | — | ✓ |
| Data Compare | — | ✓ |
| Impact Analysis (find usages / dependents) | — | ✓ |

Reaching a limit, or opening a Pro-only feature, shows an in-app "Upgrade to
Pro" dialog explaining what's gated and why — it never blocks a basic
database operation you were already doing. Activate a purchased license from
**Help → License…**; it's verified fully offline (an Ed25519 signature, no
account or network call needed).

These limits live in `services/entitlement_config.py` (the model itself is in
`services/entitlements.py`, kept separate from every place that enforces it).
Every install also checks `entitlements-config.json` in this repo once at
startup and caches the result, so a limit or the price can be changed for
everyone without shipping a new release — editing that file is enough. A
failed or offline check simply falls back to the bundled/cached values, never
blocking the app.

## Quick start

### Prerequisites

- Python 3
- Access to a MySQL or PostgreSQL database
- `pip`

### Install and run

macOS, via Homebrew:

```bash
brew install AdarshaGS/qforge/qforge
```

From source (any platform, requires Python):

```bash
git clone https://github.com/AdarshaGS/QForge.git
cd QForge

python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

python main.py
```

On first launch, create a connection profile in the Connection Manager, test
it if desired, then select **Connect**.

## Core workflows

### Classify a connection's environment

Every connection profile has an **Environment** field in the Connection
Manager — Local, Development, Staging, or Production — set explicitly by you,
never guessed from the hostname. Profiles created before this field existed
default to **Unclassified** rather than silently being treated as safe.

The active environment is always visible: a persistent colored badge above
the query tabs, and (except Unclassified, to keep older profiles looking as
they always have) in the connection tab text, window title, and Connection
Manager list. This is a visual safety aid, not an access-control mechanism —
database permissions are still what actually protects a database.

### Read-only mode

A connection profile can be marked **Read-only** in the Connection Manager.
QForge then blocks every write before it reaches the database: `INSERT`,
`UPDATE`, `DELETE`, `REPLACE`, `LOAD DATA`, and DDL (`CREATE`/`DROP`/`ALTER`/
`TRUNCATE`/`RENAME`/`GRANT`/`REVOKE`) are rejected whether typed directly,
run as part of a multi-statement script, generated by a result-grid commit,
or issued by a CSV import or the structure editor — there is no entry point
that bypasses this check. Stored procedure/function calls (`CALL`/`EXEC`/
`EXECUTE`) are blocked too, since QForge can't tell in advance whether the
routine mutates data.

Where the driver supports it, QForge also asks the database itself for a
read-only session (`SET SESSION TRANSACTION READ ONLY` on MySQL, a read-only
session on PostgreSQL) as a second layer. This
client-side checking is a convenience, not a security boundary — database
permissions are what actually protect a database, and Read-only is not a
substitute for a real read-only database user.

### Explore a database

Use the **Schema** sidebar to browse database objects. Click **All Tables**,
**Views**, or **Functions** to switch which category is listed — each shows
its live count, and the search box below filters within whichever category
is currently selected. Double-click a table or view to open it in a
paginated data tab. Right-click a table to open it, edit its structure,
import CSV data into it, or refresh the schema.

Use **Ctrl+P** for quick search across tables, columns, views, functions/
procedures, recent query history, and SQL snippets — selecting a table or
view opens it, other item types insert their name (or, for snippets/history,
their text) into the active SQL tab. Use **Ctrl+R** or **F5** to refresh the
current view.

### Run SQL

Open a query tab with **Ctrl+T**, write SQL, and click **Run**. QForge runs the
selected text when there is a selection; otherwise it runs the statement at
the cursor, falling back to the editor contents. Scripts with several
semicolon-separated statements produce a result tab for each statement.

The editor provides completion from the connected schema and supports reusable
SQL snippets. Enable **Auto-Format** to format SQL before it runs. The
**Diff** control highlights changes between the last two result sets, while
**Verify** compares the current query with an alternative query for equivalent
results and performance information.

### Control a transaction

Every query tab has **Begin Tx**, **Commit**, and **Rollback** buttons.
By default, every statement still commits immediately (autocommit) exactly
as before — nothing changes unless you click **Begin Tx**.

Clicking **Begin Tx** opens a dedicated connection for that tab and keeps it
open across subsequent **Run** clicks in the same tab, so you can run a
statement, inspect its results, and only then decide to **Commit** or
**Rollback**. Transactions are per-tab, not shared across tabs. If a
statement fails while a transaction is open, the transaction is left open
rather than silently rolled back, so you keep the choice. Closing a tab or
connection with an open transaction asks for confirmation first, since that
rolls back whatever hasn't been committed.

### Edit and move data

Run a `SELECT`, then edit cells in the result grid or use its context menu to
add or delete rows. QForge tracks unsaved changes. Choose **Commit Changes**
to review and apply them, or **Revert** to discard them. Step back through
individual edits — cell changes, added rows, deleted rows — with
**Ctrl+Z**/**Ctrl+Shift+Z** (Cmd+Z/Cmd+Shift+Z on macOS), or **Undo**/**Redo**
in the grid's context menu; a paste, bulk edit, or multi-row duplicate undoes
as one step. Undo history is per result set and resets on a fresh load,
revert, filter, or sort. Drag a column header to reorder columns for the
current view — copy, paste, and export all follow the new visual order.

Right-click a column header and choose **Freeze Up To "..."** to pin that
column and everything to its left so they stay visible while you scroll
horizontally through a wide result set — the pinned columns are still fully
editable. **Unfreeze Columns** from the same menu releases them. Column
reordering is disabled while a freeze is active (drag-to-reorder resumes once
unfrozen); freezing carries over across a filter or sort, but a freshly
loaded result set or table always starts unfrozen.

When browsing a table's data directly (not a query result), refreshing
(**Ctrl+R**/**F5**), changing page, sorting, or filtering all reload from the
database. If you have uncommitted edits at that point they're discarded —
QForge doesn't block the reload, but a toast notification confirms what was
discarded rather than losing it without any indication.

Use **File → Export Data…** to save the current query's results as CSV, JSON,
Excel, or SQL inserts. Right-click a result grid for **Export result...**
(everything) or **Export Selected Rows...** (just the highlighted rows).
**File → Import Data…** loads CSV, JSON, or Excel data into the current
query tab. To insert a CSV/TSV into an existing table, right-click the table
in the schema browser and choose **Import CSV into Table…**.

Exporting a whole database or a single table is independent of any query
tab: use **File → Export Database…**, or right-click a table and choose
**Export Table…**. Either way, you first choose what to include — structure
only, data only, or both — and for a database export, which tables. Data-only
table exports keep the full CSV/JSON/Excel/SQL format choice; structure
(alone or with data) always writes a single SQL dump, since schema DDL
doesn't fit the other formats.

### Secure and quick connections

In the connection dialog, **SSL / TLS** picks how the connection is
encrypted. **Driver default** behaves exactly as before (PostgreSQL's own
default, no TLS for MySQL). **Require** insists on TLS without checking the
certificate; **Verify CA** also checks it against a CA file; **Verify CA +
hostname** checks the server name too. Optional CA, client certificate, and
client key files can be set; profiles store only the file paths. When a
mode requires TLS and the server doesn't negotiate it, the connection fails
instead of continuing in plaintext. Through an SSH tunnel, PostgreSQL still
checks the real hostname; MySQL can't, so use **Verify CA** there.

**🔗 From URL…** next to the database type fills host, port, user,
password, database, and SSL settings from a connection URL such as
`postgres://user:pass@host:5432/db?sslmode=require`.

### Chart, inspect, and look up values

Right-click a result grid and choose **📈 Chart Results…** (or press
**Ctrl+Shift+G**) to chart the current results in a separate window. Pick
the chart type, X column, and one or more numeric Y columns; **Export
PNG…** saves the chart. **Copy chart comment** copies a line such as
`-- chart: line x=month y=revenue,cost`. Put that comment in the query and
the chart opens with those settings next time. Charts draw at most 2,000
points, sampled evenly from larger results.

**Ctrl+Shift+B** (or **Row Details Sidebar** in the grid's context menu)
shows the current row as a vertical list of fields beside the grid. JSON
values are pretty-printed. Edits made there, including setting a value to
NULL with ∅, become normal tracked grid changes that you commit or revert
as usual.

On a foreign-key cell, **🔎 Pick …** in the context menu (or
**Ctrl+Shift+K**) opens a searchable list of rows from the referenced
table. Choosing one writes its key into the cell as a tracked edit.

### Back up, monitor, and manage users

**Database → Backup Database…** runs `pg_dump` (custom archive or plain
SQL) or `mysqldump` (plain SQL) for a chosen database, through the
connection's SSH tunnel and SSL settings. It shows the tool's output and
the file size as it runs, and can be cancelled. The tools are found on
`PATH`, in the usual Homebrew/Postgres.app locations, or at a path you set
in the dialog. Install them with `brew install libpq` or
`brew install mysql-client` if needed. The password is passed through the
environment (PostgreSQL) or a private temporary option file (MySQL). It is
never put on the command line.

**Database → Server Activity…** lists the server's sessions, refreshed
every 3 seconds. You can filter them, hide idle ones, and **Cancel Query**
or **Terminate Session** on the selected session. **Database → Users &
Privileges…** lists users/roles and their privileges. It can create users,
change passwords, drop users, and grant or revoke privileges. Both tools
show the exact SQL first, with any password masked, and ask for
confirmation. They also follow the connection's Read-only setting and the
Staging/Production confirmation. What you can actually see or change is
still decided by your database account's own privileges.

### Explore an ER diagram

Choose **Database → ER Diagram** to open a read-only entity-relationship
diagram of the current database — tables as boxes (primary keys marked 🔑,
foreign keys 🔗), with lines connecting each foreign key to the primary key
it references. It never modifies the database or your connection: it
builds its own dedicated connection to read metadata, the same way schema
loading does.

Scroll to zoom, drag empty canvas space to pan, and use **Fit to Screen**
to reset the view. Click a table to highlight it and its relationships;
click again to clear the highlight. Type in the filter box to narrow which
tables are shown. Double-click a table (or right-click → **Open Table**)
to open it in a new tab, or right-click → **View Structure** to inspect its
columns. **🔄 Refresh** re-reads the schema if it's changed since the
diagram was opened. Table layout is automatic and not yet manually
repositionable or savable.

### Compare schemas

Choose **Database → Compare Schemas…** to open a read-only structural diff
between any two saved connections — pick a **Source** and **Target**, then
**Compare**. Like the ER diagram, it never modifies either database: it
builds its own dedicated connection to each side just to read metadata.

Tables are grouped into **Added**, **Removed**, and **Modified**. Expand a
modified table to drill into its changed columns, indexes, and foreign
keys; expand a modified column or index further to see the exact field
that changed (type, nullability, default, uniqueness, ...) with its old and
new values side by side. Type in the filter box to narrow which tables are
shown.

## Keyboard shortcuts

| Shortcut | Action |
| --- | --- |
| `Ctrl+N` | Open a connection |
| `Ctrl+T` | New query tab |
| `Ctrl+W` | Close current tab / dialog |
| `Ctrl+R` or `F5` | Refresh current view |
| `Ctrl+P` | Search tables, columns, views, functions, history, snippets |
| `Ctrl+F` | Find in the current query |
| `Ctrl+Alt+F` | Find and Replace in the current query |
| `Ctrl+E` | Export current query results |
| `Ctrl+Shift+E` | Import data into the current query tab |
| `Ctrl+Z` / `Ctrl+Shift+Z` | Undo / redo in the result grid |
| `Ctrl+D` | Duplicate selected row(s) in the result grid |
| `Ctrl+Backspace` | Delete selected row(s) in the result grid |
| `Ctrl+Shift+G` | Chart the current results |
| `Ctrl+Shift+B` | Toggle the row details sidebar |
| `Ctrl+Shift+K` | Pick a value for the current foreign-key cell |
| `Ctrl+Q` | Quit |
| `Ctrl++` / `Ctrl+-` / `Ctrl+0` | Zoom in / out / reset |

On macOS, Qt automatically maps `Ctrl` to `Cmd` for every shortcut above
(e.g. `Ctrl+N` is `Cmd+N`), since all shortcuts are defined with the
portable `Ctrl` modifier.

## Supported databases

| Database | Driver | SSH tunnel |
| --- | --- | --- |
| MySQL | `pymysql` | Yes |
| PostgreSQL | `psycopg2-binary` | Yes |

## Local data and credentials

QForge keeps its application data in:

```text
~/Library/Application Support/QForge/
```

This includes saved connection metadata, snippets, pinned tabs, and session
state. Query history is stored as `query_history.json` in the directory from
which QForge is launched. Logs are created in `~/.qforge/logs/` (one file per
day).

Passwords are not written into connection profiles. QForge stores them in the
platform keyring (e.g. macOS Keychain) instead. There is no encrypted-file
fallback: if the keyring is unavailable when saving, QForge keeps the
password in `connections.json` in plain text rather than losing it, and
warns you so you can fix your keyring setup. Treat exported profiles, logs,
and query history appropriately: SQL text can still contain sensitive
information.

### macOS: one-time re-auth after a signing change

macOS ties keychain item ownership to the code signature of the app that
stored it. If you upgrade from an ad-hoc-signed build of QForge to a build
signed with a real Apple Developer ID (or vice versa), the first time the
new build touches a password saved by the old one:

- **Reading** a saved password may show a one-time macOS "QForge wants to
  use your confidential information stored in ... keychain" prompt. Choose
  **Always Allow** and the password loads normally from then on.
- **Saving/updating** a password under the new signature clears out the
  old, now-inaccessible keychain item and stores a fresh one automatically
  — no dialog, no lost data.

This is a one-time transition per changed signature, not something that
recurs on every launch. If a password ever comes up unexpectedly empty
after such an upgrade, re-enter it once in the connection dialog and save.

### Uninstalling (Homebrew)

```bash
brew uninstall --cask qforge         # removes QForge.app, keeps your data
brew uninstall --zap --cask qforge   # also removes all data listed above
```

### Updating

QForge detects whether it was installed via Homebrew or downloaded directly,
and routes "Update QForge" accordingly: a Homebrew-managed install runs
`brew upgrade --cask qforge` instead of replacing the app bundle itself, so
Homebrew's own install state never falls out of sync with what's actually on
disk. A direct install replaces the bundle in place, verifying the download
against the published checksum first.

## Project layout

```text
.
├── main.py                 # Application entry point and main window
├── services/
│   ├── db_service.py           # Database connections, queries, schema access
│   ├── query_history.py        # Persistent query history
│   ├── query_verifier.py       # Query-result and EXPLAIN comparison
│   ├── entitlements.py         # Free/Pro model — limits, feature gates
│   ├── entitlement_config.py   # Every tunable limit/price/URL, in one place
│   └── license_manager.py      # Local license file, Ed25519 verification
├── ui/
│   ├── connection_dialog.py  # Connection profile manager
│   ├── connection_panel.py   # Per-connection workspace
│   ├── sql_tab.py            # SQL editor and result grid
│   ├── table_view_widget.py  # Paginated table browser
│   ├── structure_editor.py   # Create/alter table UI
│   ├── upgrade_dialog.py     # "Upgrade to Pro" gate + require_pro()
│   └── license_dialog.py     # Activate/view a Pro license
├── utils/                  # Credentials, logging, update and session helpers
├── scripts/
│   └── issue_license.py    # Offline dev tool: sign a Pro license key
├── entitlements-config.json  # Live Free/Pro override, fetched at startup
├── query_analyzer.py       # Standalone MySQL query-plan analysis CLI
├── requirements.txt
├── build.sh                # macOS app/DMG build script
└── deploy.sh               # GitHub release and Homebrew-tap helper
```

## Standalone query analyzer

`query_analyzer.py` is a separate, MySQL-focused command-line tool. It reads
SQL files, runs `EXPLAIN` (and `EXPLAIN ANALYZE` when supported), identifies
common performance concerns, and writes an HTML report plus optimized-query
output.

```bash
python query_analyzer.py --conn "My connection" --queries ./queries --out ./optimized_queries
```

It expects a connection profile in `connections.json`; use `--help` for all
options. Review its output before running any generated SQL in production.

## Build a macOS app locally

The repository includes a PyInstaller-based build script that creates
`dist/QForge.app` and a `QForge.dmg` installer, using the checked-in
`QForge.spec`.

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
./build.sh
```

The script installs PyInstaller into the active virtual environment if needed.
It uses macOS utilities such as `hdiutil`, so run it on macOS.

## Testing

Tests live under `tests/` and run with `pytest`. When adding a new feature
or fix, add one main test covering the core implementation — not a full
suite of tests for every edge case.

## Releases (macOS, Windows, Linux)

Pushing a `vX.Y.Z` tag runs `.github/workflows/build-release.yml`, which
builds QForge from that exact commit on clean macOS/Windows/Linux runners
(from the same `QForge.spec` used locally) and attaches the three artifacts
— `QForge.dmg`, `QForge-windows.zip`, `QForge-linux.tar.gz` — plus a
`SHA256SUMS.txt` to a GitHub Release. You can also trigger the workflow
manually ("Run workflow" in the Actions tab) on any branch to validate the
build matrix without cutting a real release.

The macOS build is ad-hoc signed only (no Apple Developer ID / notarization),
so first launch still requires bypassing Gatekeeper (right-click → Open, or
`xattr -cr`). Windows and Linux binaries are unsigned as well.

## Dependencies

- PySide6
- pandas
- pymysql
- psycopg2-binary
- sshtunnel
- sqlparse
- openpyxl
- cryptography

See [requirements.txt](requirements.txt) for version constraints.

## License

Proprietary — see [LICENSE](LICENSE). QForge is commercial software; the
source is not open for redistribution or reuse. Third-party dependencies
(see [requirements.txt](requirements.txt)) remain under their own licenses.
