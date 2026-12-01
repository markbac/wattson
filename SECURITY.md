# Security policy

## Reporting a vulnerability

Please report security issues privately through GitHub: open the **Security** tab of this repository and choose **Report a vulnerability**. Don't open a public issue.

You can expect an acknowledgement within a week.

## Handling secrets

Wattson needs an Octopus API key, a Home Assistant token and MQTT credentials. Keep them in `.env`, which is git-ignored, and never in `config.yaml` or the code. Wattson doesn't log them.

## Supported versions

Only the latest release on `main` receives fixes.
