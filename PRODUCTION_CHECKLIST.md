# Production Readiness Checklist

## (a) Automated and Verified

| Check | Command | Observed Result |
| :--- | :--- | :--- |
| Lint | `ruff check app` | `All checks passed!` |
| Formatting | `ruff format --check app` | `80 files already formatted` |
| Type checking | `mypy app --ignore-missing-imports` | `Success: no issues found in 75 source files` |
| Workflow schema | `check-jsonschema --builtin-schema vendor.github-workflows .github/workflows/ci.yml .github/workflows/deploy.yml .github/workflows/lock.yml` | `ok -- validation done` |
| Unit & integration suite + coverage | `pytest -q --cov=app --cov-fail-under=80` | `220 passed, 3 skipped, 3 deselected` (**81.33% coverage**) |
| Chaos SIGKILL recovery | `pytest -m chaos --no-cov -q` | `1 passed, 225 deselected` |
| GitHub Actions CI (Linux) | `ci.yml` on `production-hardening` ([Run #20](https://github.com/AshokSingodia-Codes/research-agent/actions/runs/48954138083)) | **ALL 4 JOBS GREEN**: `Lint & Format (ruff)`, `Typecheck (mypy)`, `Tests & Coverage Gate (>=80%)`, `Dependency, Secret & Container Scans` (`pip-audit`, `gitleaks`, `docker build`, import smoke test, `trivy`) |
| Dependency vulnerability audit (runtime) | `pip-audit -r requirements/runtime.txt` | `No known vulnerabilities found` |
| Hash-locked requirements compilation (Linux target) | `uv pip compile requirements/runtime.txt --python-platform x86_64-unknown-linux-gnu --python-version 3.12 --generate-hashes -o requirements/runtime.lock` (and `dev.lock`) | Resolved and generated `runtime.lock` and `dev.lock` |
| Secret scan across commits | `git rev-list origin/main..HEAD \| ForEach-Object { git grep -n -E "gsk_\|sk-ant-\|AIza\|tvly-\|xai-\|postgres(ql)?://[^:]+:[^@]+@" $_ }` | Only synthetic test strings (`tests/unit/test_llm_client.py:35`, `tests/unit/test_step3_gaps.py:56-57`); zero real secrets |

---

## (b) Manual Steps for the Owner (in Exact Order)

1. **Open the Pull Request**:
   Visit `https://github.com/AshokSingodia-Codes/research-agent/compare/main...production-hardening` and open the PR (`production-hardening` -> `main`).
2. **Confirm All CI Jobs Green**:
   CI Run #20 (`https://github.com/AshokSingodia-Codes/research-agent/actions/runs/48954138083`) is already **green** across all 4 jobs (`lint`, `typecheck`, `test`, `security`). Confirm the PR status check is green before merging.
3. **Configure Render Provider Keys & CORS**:
   In the Render Dashboard, set `GROQ_API_KEY`, `TAVILY_API_KEY` (and any optional fallback keys like `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENALEX_API_KEY`), and set `CORS_ORIGINS` as a JSON array with no `*` (e.g. `["https://research-agent-sooty-rho.vercel.app"]`) on `multiagent-research-api` and `multiagent-research-worker`.
4. **Sync the Render Blueprint**:
   Sync `render.yaml` in Render to provision `multiagent-research-db` (PostgreSQL), `multiagent-research-redis` (`noeviction`), `research-agent-secrets` (`envVarGroup`), `multiagent-research-api` (`preDeployCommand: alembic upgrade head`, `healthCheckPath: /health`), `multiagent-research-worker`, and `multiagent-research-retention` (daily cron).
5. **Create the First User via Admin CLI**:
   Open a shell on `multiagent-research-api` in Render and run:
   ```bash
   python -m app.admin create-user --email <your-email> --issue-key
   ```
   Save the printed `ra_...` API key (it is shown only once).
6. **Set GitHub Smoke Test Secrets**:
   In GitHub -> **Settings -> Secrets and variables -> Actions**, add repository secrets:
   - `SMOKE_BASE_URL`: your deployed Render API URL (e.g. `https://multiagent-research-api.onrender.com`)
   - `SMOKE_API_KEY`: the `ra_...` key issued in step 5
7. **Run Smoke Test Against Live URL**:
   ```bash
   SMOKE_BASE_URL=https://<your-render-api-url> SMOKE_API_KEY=<your-ra-key> python scripts/smoke_test.py
   ```
8. **Rotate Any Previously Public Keys**:
   Rotate any API key or secret that was ever committed or shared publicly (including `test-key-12345` or any old provider keys).
9. **Merge to `main`**:
   Once CI is green and the Render deployment is verified, merge the PR into `main` (which triggers `.github/workflows/deploy.yml` after `CI` passes on `main`).
