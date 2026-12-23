# Fabric Deployment Pipeline

A reusable GitHub Actions pipeline for deploying Power BI Reports and Semantic Models to Microsoft Fabric workspaces. All deployment logic lives in this central repo — content repos each call it with a single thin workflow, so improvements here are picked up everywhere automatically.

---

## How it works

This repo follows a **multi-repo pattern**:

```
fabric-deployment-pipeline/          ← this repo (central)
  .github/workflows/deploy.yml       ← reusable workflow (called by content repos)
  scripts/deploy.py                  ← Python deployment logic
  examples/content-repo-workflow.yml ← template to copy into each content repo

pbi-sales-reports/                   ← example content repo
  .github/workflows/deploy.yml       ← thin workflow that calls the central one
  src/
    sales/                           ← one sub-folder per data source
      Sales-model.SemanticModel/
      sales-report.Report/
      Sales-model.parameter.yml      ← optional, per-model
    finance/
      Finance-model.SemanticModel/
      finance-report.Report/
```

Reports and semantic models are grouped **by data source**, not by item type — each data source gets its own sub-folder under `src/`, holding both its `.SemanticModel` and its `.Report` folders together. The pipeline walks `src/` recursively, so you can add as many data-source folders as you like. **The folder structure is preserved on deployment:** each sub-folder under the source folder becomes a folder in the Fabric workspace (see [Workspace folders](#workspace-folders)).

Each content repo has three long-lived branches that map to three Fabric workspaces. A push to any of those branches automatically deploys the content on that branch to the matching workspace. The `main` branch is treated as the production environment:

```
push to dev  →  deploy to dev  Fabric workspace
push to qa   →  deploy to qa   Fabric workspace
push to main →  deploy to prod Fabric workspace  (requires manual approval)
```

The template workflow maps the branch name to the environment name before deployment, so `main` triggers the `prod` GitHub Environment (protection rules, approval gate, `FABRIC_WORKSPACE_ID`), and fabric-cicd uses the `prod:` values from parameter files. The GitHub Environments themselves must still be named **`dev`**, **`qa`**, and **`prod`**.

---

## Prerequisites

Before setting up any content repo you need:

1. **An Azure service principal** with access to your Fabric workspaces (see [Create a service principal](#1-create-an-azure-service-principal) below).
2. **Three Fabric workspaces** — one each for dev, qa, and prod — with the service principal added as a **Member** or **Admin** on each.
3. **This repo set to public** (or "Accessible from repositories in the organisation" enabled in Settings → Actions → General → Access). Content repos use `GITHUB_TOKEN` as the checkout credential and can only access this repo if it is public or explicitly shared.

---

## One-time setup

### 1. Create an Azure service principal

A service principal is an automated identity that the pipeline uses to authenticate to Fabric. You only need to create one — it is shared across all content repos.

1. In the [Azure Portal](https://portal.azure.com), open **Microsoft Entra ID → App registrations → New registration**.
2. Give it a name (e.g. `fabric-deployment-sp`) and register it.
3. Note down the **Application (client) ID** and **Directory (tenant) ID** from the Overview page.
4. Go to **Certificates & secrets → New client secret**. Copy the secret value immediately — it is only shown once.
5. In each Fabric workspace, open **Manage access** and add the service principal as a **Member**.

### 2. Store secrets in GitHub

Secrets can be stored at the **organisation level** (recommended — shared across all repos) or at the individual content repo level.

| Secret name          | Value                                      |
|---------------------|--------------------------------------------|
| `AZURE_CLIENT_ID`   | Application (client) ID from step 1        |
| `AZURE_CLIENT_SECRET` | Client secret value from step 1          |
| `AZURE_TENANT_ID`   | Directory (tenant) ID from step 1          |

To add org-level secrets: **GitHub org → Settings → Secrets and variables → Actions → New organisation secret**.  
Select "All repositories" or restrict to specific repos.

---

## Setting up a new content repo

### 1. Create the folder structure

Power BI Desktop's **Save to PBIP format** option generates the right item folders automatically. Export each report and semantic model in PBIP format, then organise the output into one sub-folder per data source under `src/`:

```
src/
  health_and_safety/              ← one sub-folder per data source
    Health and Safety Model.SemanticModel/   ← exported by Power BI Desktop
      definition.pbism
      definition/
        ...
    Injury Analysis.Report/                  ← exported by Power BI Desktop
      definition.pbir
      definition/
        ...
    Hazards.Report/
    Health and Safety Model.parameter.yml    ← optional (see Parameter substitution)
  public_targets/
    Public Targets.SemanticModel/
    Public Targets.Report/
```

The pipeline walks `src/` recursively and stages every `.SemanticModel` and `.Report` folder it finds, at the same relative path it has in the repo — so the only rule is that item folders keep their `.SemanticModel` / `.Report` suffixes.

> **Tip:** When saving as PBIP in Power BI Desktop, you get a `.pbip` project file alongside the item folders. You can commit the item folders (`.Report/`, `.SemanticModel/`) to the repo and ignore the `.pbip` file and the `.pbi/` cache folder — they are local Power BI Desktop artefacts and do not affect deployments.

> **Note:** Item folder names must be unique across the whole of `src/`, even across different data-source folders. Fabric requires item names to be unique per item type within a workspace regardless of folder, so the deploy fails fast with a clear message if it finds two items with the same folder name.

### 2. Connect reports to their semantic model

The pipeline supports two ways for a report to reference its model, and you can mix them in the same repo. Each semantic model should have **one `byPath` report** for model work. All other reports can be **`byConnection`** (thin) reports.

#### `byPath`: the model's own report, used for model work

This is the report Power BI Desktop creates next to the model when you save a `.pbix` as a Power BI project. Its `definition.pbir` points at the model folder by relative path:

```json
{
  "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definitionProperties/2.0.0/schema.json",
  "version": "4.0",
  "datasetReference": {
    "byPath": {
      "path": "../My-Model.SemanticModel"
    }
  }
}
```

Opening this report's `.pbip` in Desktop loads the model too, so you can edit Power Query, relationships and measures. **Anything you add here is saved into the semantic model**, which is what you want for model work and not what you want for report work.

The path `../My-Model.SemanticModel` means: go up one level from the report item folder and then into the semantic model folder. The deployment script stages items at the same relative path they have in the repo, so the path is resolved exactly as it is on disk.

#### `byConnection`: thin reports, used for report work

For every other report, connect live to the model in the **dev** workspace: in Power BI Desktop choose **Get data → Power BI semantic models**, pick the model, build the report, and save it as a Power BI project into the data-source folder. Desktop writes a `byConnection` reference:

```json
"datasetReference": {
  "byConnection": {
    "connectionString": "Data Source=\"powerbi://api.powerbi.com/v1.0/myorg/Sales Dev\";initial catalog=Sales;integrated security=ClaimsToken;semanticmodelid=..."
  }
}
```

This is a thin report: you can't change the model, and **measures you create are report-level measures saved in the report**. Report developers need access to the dev workspace (at least Build permission on the model), and a model must be deployed to dev before anyone can build `byConnection` reports on it.

**How the pipeline deploys `byConnection` reports.** Deployed as they are, these reports would keep pointing at the dev model in qa and prod. While staging, the deploy script rewrites the **staged copy** of `definition.pbir` to a `byPath` reference to the right model, and `fabric-cicd` then points the report at that model in the target workspace. The files in your repo are never changed, so local development keeps working.

A report is only rewritten when the script can prove which model it uses. Matching on the model name alone isn't safe, because two workspaces can each have a model called `Sales`. So the script checks the model's **ID**:

1. It reads the model ID from the report's connection string (`semanticmodelid=...`).
2. It asks the Fabric API which semantic models are in this repo's **dev** workspace (`DEV_FABRIC_WORKSPACE_ID`, see [step 4](#4-create-github-environments)), using the same service principal as the deployment.
3. If the ID belongs to a dev model with the same name as a semantic model in the repo (the `displayName` in its `.platform` file, ignoring case), the report is rebound to that model.

The log shows each one:

```
  Rebound report: sales/Sales Overview.Report → sales/Sales.SemanticModel
```

Every other `byConnection` report is deployed unchanged and the log shows a `WARNING` saying why. That covers a report connected to a model in another workspace, one whose dev model isn't in this repo, and one whose connection has no model ID. Such a report keeps pointing at whichever model it was built against, in every environment. If `DEV_FABRIC_WORKSPACE_ID` isn't set, no `byConnection` reports are rebound. If the dev workspace can't be read, the deployment stops instead of guessing.

### 3. Add the workflow file

Copy `examples/content-repo-workflow.yml` from this repo into your content repo at `.github/workflows/deploy.yml` and update the two placeholders:

```yaml
# Replace this:
uses: your-org/fabric-deployment-pipeline/.github/workflows/deploy.yml@main

# With your actual org name:
uses: hmpslrssn-dp/fabric-deployment-pipeline/.github/workflows/deploy.yml@main
```

The `source_path` input defaults to `src` — only change it if your top-level source folder has a different name.

### 4. Create GitHub Environments

In the content repo, go to **Settings → Environments** and create three environments named exactly **`dev`**, **`qa`**, and **`prod`**.

> **Note:** The environments must be named `dev`, `qa`, and `prod` even though the production branch is called `main`. The template workflow contains an expression that maps `main → prod` so GitHub loads the correct environment protection rules and variables.

For each environment:
- Add a variable: `FABRIC_WORKSPACE_ID` = the GUID of the matching Fabric workspace.  
  (Find the workspace GUID in the Fabric URL: `app.powerbi.com/groups/<GUID>/...`)
- On **prod** only: add a required reviewer under **Protection rules → Required reviewers**. This pauses the deployment and waits for a manual sign-off before proceeding.

If you use thin (`byConnection`) reports, also add a **repository** variable (not an environment variable) under **Settings → Secrets and variables → Actions → Variables**: `DEV_FABRIC_WORKSPACE_ID` = the GUID of the **dev** workspace. It has to be a repository variable so that qa and prod deployments can read it too. Then pass it to the reusable workflow in your content repo's workflow, next to `workspace_id`:

```yaml
    with:
      workspace_id: ${{ needs.gate.outputs.workspace_id }}
      dev_workspace_id: ${{ vars.DEV_FABRIC_WORKSPACE_ID }}
```

The service principal needs at least **Viewer** access to the dev workspace. It already has more than that if it deploys there.

Make sure the three Azure secrets (`AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET`, `AZURE_TENANT_ID`) are accessible from this repo — either inherited from the org or added directly under **Settings → Secrets and variables → Actions**.

### 5. Create the branches and push

```bash
git checkout -b dev && git push -u origin dev
git checkout -b qa  && git push -u origin qa
# main already exists in most repos — just push to it rather than creating it
git push -u origin main
```

Push a change to the `dev` branch to trigger the first deployment.

---

## Parameter substitution

Use a parameter file to swap values inside Semantic Model definition files depending on which environment is being deployed to.

Because items are now grouped by data source rather than in one shared `semantic-models/` folder, each semantic model gets its **own** parameter file placed alongside it. Name it either:

- `parameter.yml` — if the data-source folder has a single model, or
- `<Model-name>.parameter.yml` — when a folder holds more than one model (the suffix keeps the filenames distinct).

```
src/
  health_and_safety/
    Health and Safety Model.SemanticModel/
    Health and Safety Model.parameter.yml   ← parameters for this model
  public_targets/
    Public Targets.SemanticModel/
    parameter.yml                            ← single model, plain name is fine
```

The pipeline finds every parameter file under `src/` and **merges** them into a single `parameter.yml` at the staging root before deploying (this is what `fabric-cicd` expects). Merging is just list concatenation, and every rule stays scoped to its own model — `key_value_replace` rules via `item_name`, and `find_replace` rules via the item-folder-prefixed `file_path` — so files never interfere with each other.

There are two substitution strategies:

### `key_value_replace` (recommended)

Targets a specific key in a JSON or TMDL file using a [JSONPath](https://goessner.net/articles/JsonPath/) expression. Only that key's value is changed — nothing else in the file is affected even if the same string appears elsewhere.

```yaml
key_value_replace:
  - find_key: "$.connectionDetails.server"
    replace_value:
      dev:  "dev-sql.database.windows.net"
      qa:   "qa-sql.database.windows.net"
      prod: "prod-sql.database.windows.net"
```

To scope a rule to a specific model, add `item_name`:

```yaml
key_value_replace:
  - find_key: "$.connectionDetails.database"
    replace_value:
      dev:  "dev_sales_db"
      qa:   "qa_sales_db"
      prod: "prod_sales_db"
    item_name: "My-Model"
```

### `find_replace`

Plain text search-and-replace across an entire file. Use this only when the value is embedded in a free-text blob that has no accessible JSON key (for example, a Power BI parameter stored as a TMDL table).

```yaml
find_replace:
  - find_value: "dev-value-to-replace"
    replace_value:
      qa:   "qa-replacement-value"
      prod: "prod-replacement-value"
    file_path: "My-Model.SemanticModel/definition/tables/my_parameter.tmdl"
```

**Important:** `file_path` is not relative to the item folder. Always start it with the item folder name. You do not need to include the data-source folder — the pipeline adds it automatically when staging, so the same parameter file works wherever the item lives:

```
My-Model.SemanticModel/definition/tables/my_parameter.tmdl
^^^^^^^^^^^^^^^^^^^^^^^
item folder name — required prefix
```

**Tip:** If you only need a value to change in qa and prod but not in dev, you can omit the `dev` key entirely. The dev value is whatever is committed to the `dev` branch — the pipeline only substitutes it when deploying to qa or prod.

---

## Deployment flow

```
developer pushes to dev branch
         │
         ▼
  gate job runs
  (reads FABRIC_WORKSPACE_ID from the "dev" environment variable,
   passes it as an output to the next job)
         │
         ▼
  deploy job runs (calls this repo's reusable workflow)
    1. checks out content repo  →  content/
    2. checks out this repo     →  deployment/
    3. installs Python deps from deployment/requirements.txt
    4. runs deployment/scripts/deploy.py:
         a. walks src/ for .SemanticModel folders  ┐ into a temp staging dir,
         b. walks src/ for .Report folders         ├ keeping each item's
         c. merges all parameter files → parameter.yml ┘ relative folder path
         d. deploys semantic models (with parameter substitution)
         e. deploys reports (byConnection reports are first rewritten to
            byPath, then all are rebound to the correct semantic model)
         f. deletes staging dir
```

---

## Workspace folders

The folder layout under the source folder is recreated in the Fabric workspace, so:

```
src/                                    Fabric workspace
  health_and_safety/                      health_and_safety/
    Health and Safety Model.SemanticModel   Health and Safety Model
    Injury Analysis.Report                  Injury Analysis
  public_targets/                         public_targets/
    Public Targets.SemanticModel            Public Targets
    Public Targets.Report                   Public Targets
```

This is fabric-cicd's default behaviour (it can be turned off with the `disable_workspace_folder_publish` feature flag, which this pipeline does not set). Deployed items are matched by name and type, so an item that moves to a different folder in the repo is moved in the workspace on the next deployment rather than duplicated.

---

## Semantic model testing

Content repos can test their semantic models on every pull request, before the change is merged. The tests are DAX queries kept in the content repo; this repo holds the code that runs them.

### How it works

```
PR opened against dev or qa
         │
         ▼
  deploy job (deploy.yml, environment "ci", content_branch = PR merge commit)
    deploys the PR's version of the content to the shared CI workspace
         │
         ▼
  test job (run-tests.yml)
    1. refreshes each tested model and waits      (scripts/refresh_dataset.py)
    2. runs tests/<model>/*.dax against the model (scripts/run_tests.py)
       of the same name
    3. writes a failure table to the run page and uploads JUnit XML
```

The comparisons happen inside the model, in DAX. Each test file returns rows with the columns `TestName | Expected | Actual | Passed`, usually built with assertion UDFs such as `Test.AreClose`. The runner sends each file and checks the `Passed` column. A test file gives the same result in DAX query view as in the pipeline, which makes failures easy to debug.

### Test file rules

- Give each semantic model its own folder under `tests/`, named **exactly** like the model in the workspace (names are case-sensitive), and put its test files in it as `*.dax`:

  ```
  tests/
    Health and Safety Model/
      structure.tests.dax
      spefr.tests.dax
      baselines/spefr.yml     ← baseline config, not run
    Industrial Hygiene/
      structure.tests.dax
  ```

  The scripts look up each model's dataset ID by folder name, so no IDs need storing, and a test file can only run against the model it sits under. A folder that matches no model in the workspace is reported as a **failure** (with the closest name found), so a typo or a renamed model can't make tests quietly stop running. Folders starting with `_` or `.` are ignored, and a model folder with no `.dax` files yet is skipped with a warning.
- Each file contains exactly **one** `EVALUATE`. The Power BI Execute Queries API runs one query per request.
- Each file returns the four standard columns: `TestName`, `Expected`, `Actual` and `Passed`.
- A file that errors, is missing a column, or returns no rows counts as a **failure**, never as a pass.

### Setting up a content repo

1. Copy `examples/content-repo-tests-workflow.yml` to `.github/workflows/test.yml` in the content repo and follow the setup notes at the top of the file. You'll need a `ci` GitHub environment, `ci` values in the model's parameter file, and the service principal on the CI workspace.
2. Add the assertion UDFs, e.g. `Test.AreClose`, to the semantic model so the test files can call them.
3. Start with `fail_on_error: false`. Once the tests have run reliably for a while, switch it to `true` and make the test job a required status check on `dev` and `qa`. Also turn on **Require branches to be up to date before merging**, so the tests rerun if the target branch moves.

Tests run on PRs into `dev` (every change) and `qa` (all of dev's changes together, since separately tested changes can still break in combination). PRs into `main` are skipped because they promote already-tested content. If hotfixes merge straight into `main`, add it to the workflow's triggers.

### Generating a regression baseline

`scripts/generate_measure_baseline.py` snapshots measure values from a trusted model and writes data-driven test files. Each **suite** (SPEFR, TRIFR, actions, ...) has its own YAML config in the content repo, so the script stays generic:

```
content-repo/
  tests/
    Health and Safety Model/
      baselines/              ← suite configs for this model (you edit these)
        spefr.yml
        trifr.yml
      spefr.tests.dax         ← generated test files (never edited by hand)
      trifr.tests.dax
```

Each generated file is written to the folder above its config, i.e. into the model's own test folder, so a baseline always ends up next to the model it was taken from.

A config sets the suite's **dimensions** (the grain: one test per combination, e.g. site × month), its **filters**, and its **measures**. See `examples/baselines/` for annotated examples, including one with a different grain.

Run it by hand from the content repo root, not in the pipeline:

```bash
# Requires AZURE_CLIENT_ID / AZURE_CLIENT_SECRET / AZURE_TENANT_ID in the environment
pip install -r <path-to>/fabric-deployment-pipeline/requirements.txt

# One suite (the model is found by name; --dataset-id <guid> also works)
python <path-to>/fabric-deployment-pipeline/scripts/generate_measure_baseline.py \
    --workspace-id <guid> --dataset-name "Health and Safety Model" \
    --config "tests/Health and Safety Model/baselines/spefr.yml"

# Every suite for a model
python <path-to>/fabric-deployment-pipeline/scripts/generate_measure_baseline.py \
    --workspace-id <guid> --dataset-name "Health and Safety Model" \
    --config-dir "tests/Health and Safety Model/baselines"
```

All configs are validated before any query runs, so a typo is reported with the file name straight away. Commit the generated files. Re-run a suite only after confirming a legitimate data change, and commit the result in a PR so reviewers can see exactly which expected values moved.

### Running tests locally

```bash
python scripts/run_tests.py --workspace-id <guid> --models-dir <content-repo>/tests
```

Exit codes: `0` passed, `1` tests failed or a test file errored, `2` setup problem (e.g. missing credentials).

---

## Troubleshooting

**`Secret GH_PAT is required, but not provided`**  
Make sure your content repo workflow passes `GH_PAT: ${{ secrets.GITHUB_TOKEN }}` explicitly under `secrets:`. Do not use `secrets: inherit`.

**`Not Found` when checking out the deployment repo**  
This repo must be public, or "Accessible from repositories in the organisation" must be enabled under Settings → Actions → General → Access. `GITHUB_TOKEN` from a content repo cannot access a private repo that belongs to a different repo.

**`FABRIC_WORKSPACE_ID is not set`**  
Environment-level variables are only accessible in jobs that have `environment:` set. The deploy job uses `uses:` for the reusable workflow and cannot also use `environment:`. The gate job reads `vars.FABRIC_WORKSPACE_ID` and passes it as `outputs.workspace_id` — make sure your content repo workflow's gate job has `outputs: workspace_id: ${{ vars.FABRIC_WORKSPACE_ID }}` and the deploy job references it as `workspace_id: ${{ needs.gate.outputs.workspace_id }}`.

**`Error loading parameter.yml`**  
Check the YAML is valid — no tabs, no `[]` after the top-level key, and list items indented correctly under their parent key. The `file_path` inside each rule must start with the item folder name, not `definition/`.

**Items deployed to the workspace root instead of a folder**  
Folders are created for sub-folders *between* `source_path` and the item. If a content repo workflow passes a per-site `source_path` (e.g. `src/site_a`), items directly inside `site_a` land in the workspace root; only deeper sub-folders become workspace folders. Items already deployed to the root by an earlier (flattened) run are moved into their folder on the next deployment, because fabric-cicd compares each deployed item's folder with the repo and moves it if they differ.

**`Semantic model not found in the repository`**  
This means `definition.pbir` uses `byPath` but the report's workspace instance can't find the semantic model. It usually means the `byPath` path is wrong. Check that the path in `definition.pbir` is `../My-Model.SemanticModel` (one level up, then the model folder name). The `..` navigates from inside the report item folder up to the folder that contains the model folder, so the report and model must sit in the same folder (or the path must point to wherever the model really is).

**`The report is still pointing at the wrong workspace after deployment`**  
Check the deploy log for a `WARNING` about that report. It says why the report was not rebound:
- *DEV_WORKSPACE_ID is not set*: add the `DEV_FABRIC_WORKSPACE_ID` repository variable and pass it as `dev_workspace_id` (see [step 4](#4-create-github-environments)).
- *not in the dev workspace*: the report is connected to a model in a different workspace. Reconnect it in Desktop to the model in this repo's dev workspace and push again.
- *which is not in this repo*: the dev model the report uses has no matching semantic model folder in the repo, usually because one of them was renamed.
- *has no semantic model ID*: reconnect the report in a current version of Power BI Desktop and save it again.

**`could not list semantic models in the dev workspace`**  
The service principal can't read the dev workspace. Check that `DEV_FABRIC_WORKSPACE_ID` is the right GUID and that the service principal has at least Viewer access to that workspace.

---

## Repository structure

```
.github/
  workflows/
    deploy.yml          reusable workflow (called by content repos via workflow_call)
    run-tests.yml       reusable workflow that refreshes a model and runs its DAX tests
examples/
  content-repo-workflow.yml         template — deployment workflow for each content repo
  content-repo-tests-workflow.yml   template — PR test workflow for content repos that opt in
  workspace-mapping.json            example folder → workspace mapping for content repos
  baselines/                        example baseline suite configs
scripts/
  deploy.py                     Python script that performs the actual deployment
  run_tests.py                  runs tests/<model>/*.dax against each deployed model
  refresh_dataset.py            refreshes a model and waits for it to finish
  generate_measure_baseline.py  creates regression baseline test files from suite configs (run by hand)
  pbi_testing/                  shared code for the testing scripts
    client.py                   auth + Power BI API calls (queries, refresh), with retries
    dax.py                      helpers for safely building DAX text
    log.py                      shared logging setup (one format, --verbose)
    models.py                   finds model test folders (tests/<model name>/)
requirements.txt        Python dependencies (fabric-cicd, azure-identity, PyYAML, requests)
```
