# Maker-Checker

A runner that polls GitHub issues labeled `needs-maker`, has one AI agent implement each and another verify it, and merges what passes. A small dashboard shows the state. Design: [maker-checker-spec.md](./maker-checker-spec.md). Current state and operations: [AGENTS.md](./AGENTS.md).

## Escalation emails

Emails go out through Cloudflare Email Sending:

- once each time `needs-nick` is put on an open issue or PR in a watched repo, after a second agent has looked at the question
- one reminder a day while something has waited for more than a day
- once for each merge that broke the default branch
- once when the runner has been quiet for 30 minutes (sent by the dashboard)

Settings are environment variables of the runner and the dashboard, read once when each starts:

| Variable | Needed | Meaning |
|---|---|---|
| `CLOUDFLARE_EMAIL_API_TOKEN` | yes | API token, see below. Secret: never commit or print it |
| `CLOUDFLARE_ACCOUNT_ID` | yes | The Cloudflare account that owns the sending domain |
| `MC_ALERT_TO_EMAIL` | yes | Recipient. On the Workers Free plan it must be a verified destination address in that account |
| `MC_ALERT_FROM_EMAIL` | no | Sender. Default `makerchecker@alerts.nickweseman.com` |
| `MC_ALERT_EMAIL_ENABLED` | no | On by default. `0`, `false`, `off` or `no` turns email off |

If a needed one is missing, email is off and everything else works as usual. The audit log says at each start whether email is on, or what is missing.

**Token:** Cloudflare dashboard → My Profile → API Tokens → Create Token → Create Custom Token. Permission: Account, **Email Sending**, **Edit**. Account Resources: include only the one account.

**Set them** as Windows user variables, then rerun the `MakerChecker-Runner` and `MakerChecker-Dashboard` tasks. With the token on the clipboard, this stores it without showing it:

```powershell
[Environment]::SetEnvironmentVariable('CLOUDFLARE_EMAIL_API_TOKEN', (Get-Clipboard -Raw).Trim(), 'User')
```

## Tests

```powershell
python -m unittest discover -s tests
```
