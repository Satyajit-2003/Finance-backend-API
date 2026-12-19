# Gmail transaction polling on Render

The Flask server can poll Gmail every five minutes and save matching transactions to the app's Google Sheets workbook. It uses the existing generic parser and monthly sheet layout. Polling is off by default.

## Configure the Render web service

In your Render web service, set the Build Command to `pip install -r requirements.txt` and use this Start Command from the repository root.

```sh
python production.py --mode light --gmail-poll
```

Waitress starts the Flask API on Render's `PORT`. A daemon thread starts immediately and sleeps for 300 seconds between checks. With an empty checkpoint, its first check only saves the current Gmail history ID. Subsequent checks process newly added mail, save only debit transactions to Sheets, and skip previously imported messages. Purchases made with credit cards still count as debits. The poller logs parsed credits and transactions with an unknown direction under `non_debit_skipped`. [Render port binding](https://render.com/docs/web-services#port-binding)

Add these variables under **Environment** on the Render web service. Choose **Save only** if you want the variables to take effect on the next Git-triggered deploy. [Render environment variables](https://render.com/docs/configure-environment-variables)

| Variable | Value |
| --- | --- |
| `GMAIL_POLL_ENABLED` | Optional when using `--gmail-poll`. Set to `true` to enable imports with the regular startup command. |
| `GMAIL_ACCOUNT` | Gmail address authorized by the OAuth token |
| `GMAIL_CLIENT_ID` | Existing Gmail Desktop OAuth client ID |
| `GMAIL_CLIENT_SECRET` | Secret for that OAuth client |
| `GMAIL_REFRESH_TOKEN` | Refresh token for the configured mailbox |
| `GMAIL_POLL_TIMEZONE` | An IANA time zone for received timestamps, such as `Asia/Kolkata`. Defaults to `UTC`. |
| `GMAIL_FORWARDER_CONFIG` | Optional repository-relative rules file path. The bundled YAML is the default. |

The existing API uses its current `API_KEY`, `GSHEET_SHARED_WORKBOOK_ID`, and Google Sheets service-account variables. Missing Gmail settings cause the background thread to log `gmail_poll_config_error` and exit. Waitress continues serving the API with its existing settings.

## Gmail Sync tab

On its first run, the poller creates a hidden `Gmail Sync` tab in the existing workbook for the configured mailbox. The tab uses exactly five cells.

| Cell | Value |
| --- | --- |
| `A1` | Gmail history ID, stored as text |
| `A2` | Time of the last successful poll |
| `A3` | Current lease owner and named-range ID used to verify ownership |
| `A4` | Lease expiration time |
| `A5` | Reauthorization flag for the rejected credential, represented by a digest |

Use the same workbook and mailbox across deploys. The poller checks lease ownership and rotates its named range in one atomic Sheets batch. Transaction writes check ownership in the same batch as the append and reuse the existing `gmail_` deduplication markers. The state tab stays at five cells as imports accumulate. [Google Sheets batch updates](https://developers.google.com/workspace/sheets/api/guides/batch)

When Gmail expires an existing cursor, the poller scans from the last successful check with a short overlap. If that timestamp is missing, it uses `sync.fallback_scan_hours` or `gmail.lookback_hours`. [Gmail sync and recovery](https://developers.google.com/workspace/gmail/api/guides/sync)

Each tick screens headers and snippets before reading candidate text. Imports require a visible three- or four-digit card or account suffix. Debit alerts without one are counted under `missing_account_number_skipped`. Imports use the Gmail receipt time to the minute and the usual Sheet columns. Rows with a non-default currency include the currency in Notes. A Sheets write marker allows the app to reconcile a retry when the original write committed but its reply was lost. Poll logs record aggregate counts and status codes.

## OAuth and local preview

The poller uses the `gmail.readonly` grant and Google's fixed OAuth endpoints. Use the same variable names in the repository-root `.env` for local development. A token rejected by Gmail pauses imports for that credential. Replace `GMAIL_REFRESH_TOKEN` and restart or redeploy to resume from the prior checkpoint. [Gmail scopes](https://developers.google.com/workspace/gmail/api/auth/scopes)

If you need a fresh token, set `GMAIL_ACCOUNT`, `GMAIL_CLIENT_ID`, and `GMAIL_CLIENT_SECRET` in `.env`, then authorize the Desktop OAuth client locally. The helper verifies the mailbox and updates `.env` with owner-only permissions.

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m gmail_forwarder.oauth_setup
python -m gmail_forwarder --dry-run --report --timezone Asia/Kolkata
```

The preview shows matched debits in the private 23-column report. For custom parsing, copy `config.example.yaml` to `config.local.yaml`, set `GMAIL_FORWARDER_CONFIG`, and edit the filter keywords, currency aliases, or optional regex rules. Rules can capture `amount`, `currency`, `direction`, `merchant`, `date`, and `instrument_suffix`. For an instrument suffix, declare `CARD` or `ACCOUNT`.

Local server runs keep polling disabled unless `GMAIL_POLL_ENABLED=true`. To exercise the polling thread locally, configure a development workbook and start the server with `python run.py`. Render free web services sleep after 15 minutes without inbound traffic. Polling runs while the app is up. [Render free services](https://render.com/docs/free)

## Tests

```sh
python -m unittest discover -s gmail_forwarder/tests
```

The suite covers simultaneous lease acquisition, takeover after expiry, rejection of writes from stale owners, and deduplication with synthetic Gmail and Sheets data.
