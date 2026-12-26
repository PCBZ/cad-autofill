# cad-autofill

[![codecov](https://codecov.io/gh/PCBZ/cad-autofill/graph/badge.svg)](https://codecov.io/gh/PCBZ/cad-autofill)

Fills Candata CAD entries from B/L, commercial invoice and EMF documents
received by email: Gmail intake, AI extraction, a generated invoice-lines
Excel import, and RPA that types the shipment header into the Candata Global
Windows client. A licensed broker reviews and submits every CAD; the program
always stops before submission.

Design: [wiki: Design](https://github.com/PCBZ/cad-autofill/wiki/Design) ([中文](https://github.com/PCBZ/cad-autofill/wiki/Design-zh))

## Accounts and API keys

### Local Gmail connection test

The interactive connection test is in `tests/test_gmail_connection.py`.
Run it from the project root:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-gmail-test.txt
.\.venv\Scripts\python.exe tests\test_gmail_connection.py --expected-email you@company.com --client-secrets secrets\gmail_client.json --token-file secrets\gmail_test_token.json
```

It requires a Desktop app OAuth client JSON at `secrets/gmail_client.json` (an API key
alone is insufficient). Before connecting, it requires explicit confirmation.
Replace `you@company.com` with the approved mailbox shown in the confirmation.
The returned account must match before the token is saved. Cached tokens must
already be bound to that mailbox and declare only `gmail.metadata`; older unbound
tokens, missing scopes, and broader scopes are rejected before reuse or refresh.
For a rejected cache, choose a new, separate test token path and authorize again;
do not manually relabel its mailbox or scopes. Keep this token separate from the
`gmail.readonly` token used for message intake.
It requests Gmail metadata permission and only calls `users.getProfile`; it
does not list messages, read bodies, download attachments, or send data to AI.
The local `secrets/gmail_test_token.json` token file is git-ignored. This is a manual live
connection test, not a mocked unit test, and is not run by GitHub Actions.

Run the separate offline safety regression tests (no Gmail access):

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_gmail_connection_safety.py -v
```

Step 0 below needs none of these. They are needed from M1 (extraction) on.

| Service | Needed for | Account | Credential | Where it goes |
| --- | --- | --- | --- | --- |
| OpenRouter | Extraction crew and Jev | OpenRouter account with credits | API key | `.env`: `OPENROUTER_API_KEY` |
| Gmail API | `main.py fetch` reads shipment emails | Google Cloud project, plus the mailbox that receives the documents | OAuth client (Desktop app) and a saved token | `secrets/gmail_client.json`, `secrets/gmail_token.json` |
| Candata Global | Header fill and invoice import | Existing broker login on the Candata machine | None. The RPA uses the logged-in client | None |
| GitHub | Code and issues | Access to the private `PCBZ/cad-autofill` repo | None | None |
| CrewAI | Orchestration | **No account.** Runs locally | None | Telemetry and tracing off (below) |
| Jev (TypeSafe AI) | Document type, HS check and unit mapping | **No account.** Called through OpenRouter | The OpenRouter key | None extra |

### OpenRouter

1. Sign up at [openrouter.ai](https://openrouter.ai) and buy credits. Each
   purchase carries a 5.5% fee (minimum $0.80); token prices have no markup.
2. Under Keys, create a key with a credit limit, and put it in `.env` as
   `OPENROUTER_API_KEY`.
3. In the account's privacy settings, allow only providers that do not train
   on prompts.

The same key is used for:

- the extraction crew through CrewAI and LiteLLM:
  `openrouter/anthropic/claude-haiku-5.5`;
- Jev through the TypeSafe SDK with base URL `https://openrouter.ai/api`,
  model `typesafe/jev-1.14`. No TypeSafe account or waitlist is needed.

Expected cost is about $0.011 per shipment (see the [design doc](https://github.com/PCBZ/cad-autofill/wiki/Design), cost
section).

### Gmail API

First confirm which mailbox and label receive the shipment documents, and
whether the mailbox is on Google Workspace.

1. In the [Google Cloud console](https://console.cloud.google.com), create a
   project and enable the **Gmail API**.
2. Configure the OAuth consent screen:
   - Workspace mailbox: user type **Internal**. No Google verification is
     needed and the token does not expire weekly. The Workspace admin may
     need to allow the app under API controls.
   - Personal @gmail.com mailbox: user type **External**, left in Testing
     mode, with the mailbox added as a test user. The token then expires
     every 7 days and someone has to sign in again. If that is not
     acceptable, use IMAP with an app password instead (see the design doc).
3. Add the scope `https://www.googleapis.com/auth/gmail.readonly` only. The
   program never sends, deletes or relabels mail.
4. Create an OAuth client ID of type **Desktop app**, download the JSON and
   save it as `secrets/gmail_client.json`.
5. Set `[gmail] mailbox` in `config/settings.toml` to the receiving address.
   The first `python main.py fetch` opens a browser. The mailbox owner signs
   in and approves read-only access; the token is saved to
   `secrets/gmail_token.json`, bound to that address. `fetch` refuses a token
   for another mailbox or a wider scope; delete the file to sign in again.

In Gmail, create a filter on the senders' addresses that applies the label
(for example `CAD/Incoming`). Set the same label and the allowed senders in
`config/settings.toml`, or, when the real mailbox, label or customer list is not
something to commit, in `.env` instead (`GMAIL_MAILBOX`, `GMAIL_LABEL`,
`GMAIL_ALLOWED_SENDERS`; see `.env.example`) — a value set there wins.

### Where the credentials go

- `.env` and `secrets/` sit at the project root on the machine that runs
  `fetch` and `extract`. Both are ignored by git; never commit them or paste
  keys or tokens into issues.
- The Candata machine only runs `main.py fill`. It needs no OpenRouter key or
  Gmail credentials unless it also runs `fetch` and `extract`.
- Always add these lines to `.env` so CrewAI sends no telemetry and no traces
  (traces can contain shipment text) and does not check pypi.org for updates:

  ```
  CREWAI_DISABLE_TELEMETRY=true
  CREWAI_TRACING_ENABLED=false
  CREWAI_DISABLE_VERSION_CHECK=true
  ```

### Before using real shipments

Shipment emails are read from Gmail, and document text is sent to OpenRouter
and the model providers behind it, including TypeSafe for Jev. Before
processing real shipments, get approval under the company's and clients' data
handling policies. Also confirm with Candata that UI automation of the client
is allowed under the service agreement (issue in milestone M0).

## Setup

Python 3.11–3.13 (3.12 recommended). 3.11 is the minimum because config files
are TOML, read with the standard library's `tomllib`; CrewAI does not support
3.14 yet.

On the computer that runs `fetch` and `extract` (any OS), create a virtual
environment with an installed 3.11, 3.12 or 3.13 interpreter and activate it.

macOS / Linux (replace `python3.12` with `python3.11` or `python3.13` if that
is what you have):

```bash
python3.12 -m venv .venv
```

```bash
source .venv/bin/activate
```

Windows (replace `-3.12` with `-3.11` or `-3.13` if needed):

```powershell
py -3.12 -m venv .venv
.venv\Scripts\activate
```

Then install the packages:

```bash
python -m pip install -r requirements-extract.txt
```

The Candata computer also installs `requirements-fill.txt` (it needs only
that file if it runs `fill` alone).

Then:

1. Copy `.env.example` to `.env` and set `OPENROUTER_API_KEY`.
2. Put the Gmail OAuth client in `secrets/gmail_client.json` (see "Gmail API" above).
3. Set the Gmail `mailbox`, `label` and `allowed_senders` in `config/settings.toml`.
4. Build the Customs Tariff table the HS check reads: `python tools/build_tariff.py`.
   It downloads CBSA's schedule (about 4 MB), writes `config/tariff/hs6.json` and
   deletes the download. The table is not committed (CBSA's terms do not allow
   redistributing it); rebuild it when CBSA issues a new edition (`[hs_check] source`).
   Without it `extract` still runs and skips the HS check.

Commands (with the virtual environment active, so `python` is the `.venv`
interpreter; without activating, use `.venv/bin/python` or
`.venv\Scripts\python.exe` instead):

| Command | What it does | Status |
| --- | --- | --- |
| `python main.py fetch` | Gmail label → `inbox/<YYYYMMDD>-<message id>/` with the PDFs and `email.json` (no email body) | Done. Runs without prompts (each shipment is still checked by a person at review and before submit). Processed messages are kept in `output/gmail_state.json`, so a rerun creates nothing new; skipped emails are in `output/fetch_log.jsonl`. One email is one shipment: documents split across several emails are flagged (not 3 PDFs) and regrouped by hand |
| `python main.py extract inbox/<shipment>` | PDFs → JSON, validation report, `invoice_lines.xlsx` for the Candata import. After a validation failure, fill in `output/<shipment>/corrections.toml` and run it again to continue. Re-running an unchanged shipment (same PDFs, prompts and model) reuses the saved extraction with no extraction call; add `--fresh` to call the model again. The HS check (`[hs_check]`) runs again on every run, so it still asks Jev (one small request per line). `--fresh` does not apply once the shipment is in review (`corrections.toml` or saved review entries): to start that shipment over, delete `output/<shipment>/` | Partly: reads the PDFs, runs the extraction crew (needs `OPENROUTER_API_KEY`), validates, resumes from corrections and writes the xlsx. The xlsx columns in `config/excel_template.toml` are a draft until checked against Candata's import template; Jev tells the PDFs apart (#18; `[documents] identify_by` in `settings.toml`) and checks each line's HS code against the Customs Tariff text of its first 6 digits, flagging lines in `validation_report.md` (#19; `[hs_check]`). The xlsx has each HS code with its dots and spaces removed (#81); a code that is then not 10 digits is a validation issue, and if it is accepted the xlsx has it as shown after that removal. `shipment.json` keeps every code as printed |
| `python main.py fill inbox/<shipment>` | On the Candata computer, from `output/<shipment>/` (copy the whole folder over if extract ran elsewhere: `fill_manifest.json` must match `shipment.json` and `invoice_lines.xlsx`, or fill refuses to start): asks you to open the header screen, then the CCI, then its Details tab, typing `go` before each; fills the header fields that have a filler, imports `invoice_lines.xlsx`, and stops before submit. Stops at the first problem, including Candata losing focus or a window that was not open when you typed `go`. Writes `output/<shipment>/fill_log.md` before the first stage and after every step (an interrupted run reads as not finished): what was filled, the fields to type by hand (shipper, consignee, vendor, purchaser, eta, vessel/voyage) and where it stopped. Never saves or submits | Written, not yet run on Candata (#28). Refuses to start until a person sets `automation_enabled = true` in `config/header_fields.toml` after the text and drop-down dry runs (#23, #24). Screenshots and review highlights come with #27 |

`main.py` forces these CrewAI switches even if `.env` says otherwise, and removes
`OTEL_SDK_DISABLED` (it would also switch off the program's own local run trace). To see
that no outside connection is attempted, run
`python tools/check_crewai_offline.py` (needs `requirements-extract.txt`).

### Tests

```bash
python -m pip install -r requirements-test.txt
```

```bash
python -m coverage run -m unittest discover -s tests
```

```bash
python -m coverage report
```

Tests use fakes, never real Gmail or model calls. CI runs them on Windows and
uploads coverage to [Codecov](https://codecov.io/gh/PCBZ/cad-autofill), which
comments on each pull request.

## Step 0: check that Candata's controls can be automated

Before any RPA code is written, confirm that the Candata client exposes its
fields to UI Automation. `tools/scan_candata_controls.py` does this. It is
read-only: it never clicks, types, focuses or moves a window.

### Requirements

- The Windows 10/11 machine where Candata runs. Running it on a machine that
  only shows Candata through Remote Desktop or Citrix shows nothing useful.
- 64-bit Python 3.10+ and `pip install pywinauto`
- Candata logged in, its window open and **not minimized**
- Display scaling at 100% (the scan still works otherwise, but the RPA design
  assumes 100%)

### Run

1. Open the screen to check, for example the shipment header.
2. Type recognizable **test** values into a few fields (text boxes and
   drop-downs). The scan reads them back to confirm read-back works.
3. Open a terminal at the **same privilege level as Candata**. If Candata was
   started "as administrator", open the terminal as administrator too.
4. From the project root, run:

   ```
   python tools/scan_candata_controls.py --screen header
   ```

5. Repeat for every screen the automation touches:

   ```
   python tools/scan_candata_controls.py --screen invoice
   python tools/scan_candata_controls.py --screen import_dialog
   ```

   `import_dialog` means the file dialog that opens after clicking the
   invoice import button.

If the window is not found, list the top-level windows and pick Candata by
process name or handle:

```
python tools/scan_candata_controls.py --list
python tools/scan_candata_controls.py --screen header --process candata
python tools/scan_candata_controls.py --screen header --handle 0x1A2B3C
```

If real shipment data is on screen, add `--mask-values` so field values are
not written to disk. It cannot be combined with `--tree`, since the tree dump
always includes the unmasked values.

### If a scan is slow

A scan reads at most 1500 controls or 120 seconds, checked before each control (so a
single slow read or the initial listing of the window's controls is not itself bounded),
prints progress every 50 controls, and writes each row as it is read. Press `Ctrl+C` to
stop early; everything read so far is kept and `summary.txt` says the scan was partial.
By default it uses the `uia` backend only, skips data-grid cells, and does not dump the
control tree.

Add options only when you need them:

```
python tools/scan_candata_controls.py --screen header --backend both
python tools/scan_candata_controls.py --screen invoice --max-controls 5000 --time-limit 600
python tools/scan_candata_controls.py --screen invoice --grids
python tools/scan_candata_controls.py --screen header --tree
```

`--backend both` (or `win32`) is for when `uia` exposes few inputs. `--grids` reads inside
data grids, which can be thousands of cells. `--tree` writes the full tree dump, which is
the slowest part and usually not needed.

### Output

Results go to `output/control_scans/<screen>/` (ignored by git):

| File | Contents |
| --- | --- |
| `summary.txt` | Environment, warnings, per-backend metrics, verdict, list of inputs |
| `uia_controls.csv` | Every control read: type, AutomationId, Name, parent, read-back value (only with `--backend uia` or `both`) |
| `win32_controls.csv` | The same, using the win32 backend (only with `--backend win32` or `both`) |
| `uia_tree.txt`, `win32_tree.txt` | Full control trees from pywinauto (only with `--tree`) |

### What to check

Open `summary.txt` first.

1. **Target window.** The `process` and `window title` lines must be the
   Candata client, not a browser tab or login window. If "Other matching
   windows" are listed, confirm the right one was scanned.
2. **Warnings.** Resolve any before reading the results:
   - *runs elevated but this script does not*: rerun as administrator.
   - *Remote Desktop / Citrix*: run the script on the remote machine.
   - *Display scale is not 100%*: fix before RPA runs. The scan result still holds.
3. **Verdict.**

   | Verdict | Meaning | RPA approach |
   | --- | --- | --- |
   | GOOD | 80%+ of inputs have an AutomationId or a stable Name | Locate by control (tier 1) |
   | PARTIAL | Inputs exposed, many without stable identifiers | Tab navigation from known controls for those fields (tier 2) |
   | POOR | Very few inputs exposed | Tab navigation or coordinates (tier 2/3), or wrong screen |
   | NONE | No inputs exposed | Check warnings and window first. If those are fine, the UI is likely custom-drawn |

4. **Header fields.** In `uia_controls.csv` (or `win32_controls.csv` after
   `--backend win32`), filter `kind` = `input`. Find
   each header field entered by hand today (B/L number, CCN, carrier code,
   port of entry, ETA, vendor, currency, ...). For each, note whether it has
   an AutomationId or a Name that is its label. A blank or repeated
   AutomationId and a Name equal to the field value are not usable locators.
5. **Read-back.** The `value` column should show the test values you typed.
   `unreadable` or `empty` on a filled field means the RPA cannot verify that
   field after typing it.
6. **Drop-downs.** Port, country and currency fields should appear as
   `ComboBox`. If they appear as `Edit` or `Custom`, note them: they need
   special handling.
7. **Import dialog.** The file name box and Open button should be found. This
   is normally a standard Windows dialog.

Send the `summary.txt` files (and the CSVs if the verdict is not GOOD) to the
developer. If a summary says PARTIAL, say so. They decide how `rpa_filler` and `rpa_importer` locate each field
and fill `config/header_fields.toml`.

`top classes` in the summary names the UI toolkit (for example
`WindowsForms10.*`, `Tcx*` for DevExpress VCL). It helps when the verdict is
not GOOD.
