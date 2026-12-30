# Maker-Checker

A runner that polls GitHub issues labeled `needs-maker`, has one AI agent implement each and another verify it, and merges what passes. A small dashboard shows the state. Design: [maker-checker-spec.md](./maker-checker-spec.md). Current state and operations: [AGENTS.md](./AGENTS.md).

## Escalation emails

The runner emails Nick once each time `needs-nick` is put on an open issue or PR in a watched repo, through Cloudflare Email Sending. It sends no other email.

Settings are environment variables of the runner, read once when it starts:

| Variable | Needed | Meaning |
|---|---|---|
| `CLOUDFLARE_EMAIL_API_TOKEN` | yes | API token, see below. Secret: never commit or print it |
| `CLOUDFLARE_ACCOUNT_ID` | yes | The Cloudflare account that owns the sending domain |
| `MC_ALERT_TO_EMAIL` | yes | Recipient. On the Workers Free plan it must be a verified destination address in that account |
| `MC_ALERT_FROM_EMAIL` | no | Sender. Default `makerchecker@alerts.nickweseman.com` |
| `MC_ALERT_EMAIL_ENABLED` | no | On by default. `0`, `false`, `off` or `no` turns email off |

If a needed one is missing, email is off and everything else works as usual. The audit log says at each start whether email is on, or what is missing.

**Token:** Cloudflare dashboard → My Profile → API Tokens → Create Token → Create Custom Token. Permission: Account, **Email Sending**, **Edit**. Account Resources: include only the one account.

**Set them** as Windows user variables, then rerun the `MakerChecker-Runner` task. With the token on the clipboard, this stores it without showing it:

```powershell
[Environment]::SetEnvironmentVariable('CLOUDFLARE_EMAIL_API_TOKEN', (Get-Clipboard -Raw).Trim(), 'User')
```

## Tests

```powershell
python -m unittest discover -s tests
```
