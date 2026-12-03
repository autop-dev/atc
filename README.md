# atc

The Autop control plane: turns issues on a GitHub Projects board into leased jobs for runners, posts review verdicts and merges. FastAPI and PostgreSQL.

Part of [Autop](https://github.com/autop-dev/autop), the Development Autopilot.
**New here? Start at the [main repository](https://github.com/autop-dev/autop)** for
what Autop does, the architecture and how to get a first run.

- Ideas, missing workflows and setup problems: [tell us here](https://github.com/autop-dev/autop/issues/new/choose). A short description is enough.
- Security reports: see [SECURITY.md](SECURITY.md). Please do not open a public issue.
- Licence: [Apache-2.0](LICENSE).

- Working rules: [AGENTS.md](AGENTS.md)
- Deployment: [deploy/README.md](deploy/README.md)

## Development

```sh
python3.13 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/pytest -q
.venv/bin/uvicorn atc.app:app --port 8000
```
