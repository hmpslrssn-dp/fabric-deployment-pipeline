# =============================================================================
# deploy.py
#
# This script is called by the GitHub Actions reusable workflow to deploy
# Power BI Reports and Semantic Models to a Fabric workspace.
#
# It uses the `fabric-cicd` Python package, which is Microsoft's open-source
# library for automating Fabric deployments. Under the hood it calls the
# Fabric REST API on your behalf, handling authentication and item publishing.
#
# In the multi-repo setup, this script lives in the central deployment repo
# but runs against artifact files checked out from a content repo. The path
# to those artifacts is passed in as an environment variable by the workflow —
# the script itself doesn't need to know or care which content repo it's
# deploying from.
#
# The script reads all configuration from environment variables injected by
# the GitHub Actions workflow — it contains no hardcoded credentials, workspace
# IDs, or file paths, making it safe to commit to source control.
#
# EXPECTED CONTENT REPO LAYOUT
# ----------------------------
# Content repos store their items under a single top-level source folder
# (default "src"), organised into one sub-folder per data source. Reports and
# semantic models for a given data source live side-by-side in the same
# sub-folder:
#
#   src/
#     health_and_safety/
#       Health and Safety Model.SemanticModel/
#       Injury Analysis.Report/
#       Hazards.Report/
#       Health and Safety Model.parameter.yml   ← optional, per-model
#     public_targets/
#       Public Targets.SemanticModel/
#       Public Targets.Report/
#       Public Targets.parameter.yml             ← optional, per-model
#
# WHY A STAGING DIRECTORY (AND WHY IT KEEPS THE FOLDER STRUCTURE)
# --------------------------------------------------------------
# fabric-cicd resolves "byPath" references in report definition files by
# looking up the referenced semantic model in the same FabricWorkspace
# instance's item registry. That registry is built from a single
# repository_directory — it only knows about items inside that one folder.
#
# fabric-cicd also turns every directory between repository_directory and an
# item folder into a Fabric WORKSPACE FOLDER. So the shape of the directory
# we hand it is the shape of the workspace.
#
# We therefore copy every deployable item under the source folder into one
# temporary directory (so all models and reports share a single registry and
# byPath lookups succeed) but we copy each item to the SAME RELATIVE PATH it
# has under the source folder. e.g. with SOURCE_PATH=.../src:
#
#   src/health_and_safety/Injury Analysis.Report
#     -> <staging>/health_and_safety/Injury Analysis.Report
#     -> workspace folder "health_and_safety" containing "Injury Analysis"
#
# Items sitting directly in the source folder land in the workspace root.
# =============================================================================

import json
import os
import re
import sys
import shutil
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

# PyYAML is used to read and merge the per-model parameter files into a single
# parameter.yml at the staging root (see section 4). It is installed as a
# dependency of fabric-cicd, and pinned explicitly in requirements.txt.
import yaml

# fabric_cicd is the Microsoft package that handles communication with the
# Fabric REST API. FabricWorkspace represents the target workspace and
# publish_all_items deploys everything in scope to it.
from fabric_cicd import FabricWorkspace, publish_all_items

# azure-identity provides authentication building blocks. ClientSecretCredential
# implements the OAuth 2.0 "client credentials" flow — the standard way for
# automated pipelines to authenticate without a human signing in interactively.
from azure.identity import ClientSecretCredential


# =============================================================================
# 1. Read configuration from environment variables
# =============================================================================
# os.environ["KEY"] reads a value set in the environment before this script
# was launched. The GitHub Actions workflow sets all of these from GitHub
# Secrets and Variables — they are never written into this file.
#
# SOURCE_PATH is the full absolute path to the top-level source folder on the
# runner, constructed by the workflow from the github.workspace path and the
# content repo's folder structure.
#
# If a required variable is missing we print a clear error and exit with
# sys.exit(1), which signals failure to GitHub Actions and marks the run red.
# "Fail fast" is better than letting the script crash deeper in the code with
# a confusing error message.

required_vars = [
    "AZURE_CLIENT_ID",        # The service principal's unique application ID
    "AZURE_CLIENT_SECRET",    # The service principal's password / secret key
    "AZURE_TENANT_ID",        # Your organisation's Azure Active Directory tenant ID
    "FABRIC_WORKSPACE_ID",    # The GUID of the Fabric workspace we're deploying into
    "ENVIRONMENT_NAME",       # The branch / environment name: dev, qa, or prod
    "SOURCE_PATH",            # Absolute path to the top-level source folder
]

missing = [var for var in required_vars if not os.environ.get(var)]
if missing:
    print(f"ERROR: The following required environment variables are not set: {missing}")
    print("These should be configured in the GitHub Actions workflow.")
    sys.exit(1)

client_id        = os.environ["AZURE_CLIENT_ID"]
client_secret    = os.environ["AZURE_CLIENT_SECRET"]
tenant_id        = os.environ["AZURE_TENANT_ID"]
workspace_id     = os.environ["FABRIC_WORKSPACE_ID"]
environment_name = os.environ["ENVIRONMENT_NAME"]   # e.g. "dev", "qa", "prod"
source_path      = Path(os.environ["SOURCE_PATH"])

# Optional: the GUID of this content repo's DEV workspace. Reports built as
# thin (byConnection) reports point at a model in that workspace; knowing its
# ID lets us verify which model a report really uses before rebinding it to
# the target environment (see rebind_byconnection_reports). Without it,
# byConnection reports are deployed unchanged.
dev_workspace_id = os.environ.get("DEV_WORKSPACE_ID", "").strip()


# =============================================================================
# 2. Validate the source folder exists
# =============================================================================
# Before attempting a deployment, confirm that the folder the workflow pointed
# us at actually exists on the runner. If it doesn't, it usually means the
# content repo doesn't follow the expected folder convention, or the
# source_path input was set incorrectly.

if not source_path.exists():
    print(f"ERROR: Source folder not found at: {source_path}")
    print("Check that the source_path input in your calling workflow matches")
    print("the actual top-level folder in your content repo (default: src).")
    sys.exit(1)


# =============================================================================
# 3. Authenticate with Azure / Fabric
# =============================================================================
# ClientSecretCredential implements the OAuth 2.0 "client credentials" flow.
# It does not log in interactively — instead it uses the client ID and secret
# to obtain a short-lived access token from Azure on demand. fabric-cicd calls
# this credential object whenever it needs to make an API request, and the
# library handles token renewal automatically when tokens expire.

print(f"Authenticating with Azure for environment: {environment_name}...")

credential = ClientSecretCredential(
    tenant_id=tenant_id,
    client_id=client_id,
    client_secret=client_secret,
)


# =============================================================================
# 4. Build a staging directory that mirrors the repo folder structure
# =============================================================================
# fabric-cicd requires all items it needs to cross-reference to be in the
# same repository_directory, so we gather the deployable item folders into one
# temporary directory. Crucially we do NOT flatten them: each item is copied to
# the same path, relative to the source folder, that it has in the content
# repo. fabric-cicd then creates matching folders in the Fabric workspace.
#
# We walk the source folder recursively and copy only folders whose names end
# in ".SemanticModel" or ".Report" — this matches fabric-cicd's own item-folder
# naming convention and naturally excludes everything else (loose .pbip project
# files, .pbi cache folders, localSettings.json, etc.) that is not a deployable
# item. We do not descend into an item folder once matched, so nested
# definition sub-folders are never mistaken for separate items.
#
# Parameter files are handled separately (see "Merge parameter files" below):
# each semantic model may have its own parameter file, and fabric-cicd only
# reads a single parameter.yml at the staging root, so we merge them all into
# one before deploying.
#
# tempfile.mkdtemp() creates an empty directory in the OS temp space and
# returns its path. We clean it up in the finally block whether the
# deployment succeeds or fails.

print("Building staging directory (preserving folder structure) for deployment...")


def find_item_folders(root: Path):
    """Walk `root` and yield (path, suffix) for every deployable item folder.

    A deployable item folder is one whose name ends in ".SemanticModel" or
    ".Report". We prune the walk so we never descend INTO an item folder — its
    internal definition/ sub-folders are part of the item, not separate items.

    We also prune "archive" when it sits directly under `root` (e.g.
    src/archive), so items staged there for safekeeping are never deployed.
    """
    for current, dirs, _files in os.walk(root):
        if Path(current) == root and "archive" in dirs:
            dirs.remove("archive")
        matched = []
        for d in dirs:
            if d.endswith(".SemanticModel"):
                yield Path(current) / d, ".SemanticModel"
                matched.append(d)
            elif d.endswith(".Report"):
                yield Path(current) / d, ".Report"
                matched.append(d)
        # Modify dirs in place so os.walk does not recurse into matched items.
        dirs[:] = [d for d in dirs if d not in matched]


def find_parameter_files(root: Path):
    """Walk `root` and yield every parameter file alongside the items.

    A parameter file is named exactly "parameter.yml" or ends with
    ".parameter.yml" (e.g. "Health and Safety Model.parameter.yml"). The
    suffixed form lets a single data-source folder hold one parameter file per
    semantic model. We skip anything inside an item folder so a stray file that
    happens to live within a model's definition is never picked up.

    We also prune "archive" when it sits directly under `root` (e.g.
    src/archive), matching find_item_folders.
    """
    for current, dirs, files in os.walk(root):
        if Path(current) == root and "archive" in dirs:
            dirs.remove("archive")
        dirs[:] = [
            d for d in dirs
            if not (d.endswith(".SemanticModel") or d.endswith(".Report"))
        ]
        for f in files:
            if f == "parameter.yml" or f.endswith(".parameter.yml"):
                yield Path(current) / f


def remap_file_paths(rules, staged_item_paths):
    """Rewrite each rule's `file_path` so it matches the folder-preserving layout.

    Parameter authors write file_path starting with the item folder name, e.g.
    "My Model.SemanticModel/definition/tables/x.tmdl". That was correct when we
    flattened everything to the staging root. Now the item may live in a
    sub-folder (e.g. "sales/My Model.SemanticModel/..."), and fabric-cicd
    resolves file_path relative to the staging root, so we prepend the item's
    staged folder path here. Doing it in code means existing parameter files
    keep working unchanged.

    Paths that don't start with a known item folder (wildcards such as
    "**/*.tmdl", or paths already including the folder) are left untouched.
    """
    def fix(path):
        norm = path.replace("\\", "/")
        lead = "/" if norm.startswith("/") else ""
        first, _, rest = norm.lstrip("/").partition("/")
        staged = staged_item_paths.get(first)
        if staged is None:
            return path
        return lead + staged + ("/" + rest if rest else "")

    for rule in rules:
        if isinstance(rule, dict) and rule.get("file_path"):
            fp = rule["file_path"]
            rule["file_path"] = [fix(x) for x in fp] if isinstance(fp, list) else fix(fp)


def item_display_name(item_dir: Path) -> str:
    """Return the Fabric display name of an item folder.

    fabric-cicd names the deployed item after `metadata.displayName` in the
    item's .platform file, which normally matches the folder name minus its
    ".SemanticModel" / ".Report" suffix. We read .platform when it is there
    and fall back to the folder name otherwise.
    """
    platform_file = item_dir / ".platform"
    if platform_file.is_file():
        try:
            with open(platform_file, "r", encoding="utf-8-sig") as fh:
                name = json.load(fh).get("metadata", {}).get("displayName")
            if name:
                return name
        except (OSError, ValueError):
            pass
    return item_dir.name.rsplit(".", 1)[0]


def connection_catalog(connection_string: str):
    """Pull the model name out of a byConnection connection string.

    Power BI Desktop writes strings like:
      Data Source="powerbi://.../Sales Dev";initial catalog=Sales;...;semanticmodelid=...
    The `initial catalog` value is the semantic model's name. It may be quoted
    if it contains special characters. Only used to make log messages
    readable — matching is done on the model ID (see connection_model_id).
    """
    match = re.search(r'initial catalog\s*=\s*("([^"]*)"|[^;]*)',
                      connection_string or "", re.IGNORECASE)
    if not match:
        return None
    name = match.group(2) if match.group(2) is not None else match.group(1)
    return name.strip() or None


GUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"


def connection_model_id(by_connection: dict):
    """Return the ID of the semantic model a byConnection report points at.

    Current Desktop versions put it in the connection string as
    `semanticmodelid=<guid>`. Older PBIR files (version 1.0) carry it in the
    `pbiModelDatabaseName` field instead. Returns a lower-case GUID, or None.
    """
    match = re.search(rf'semanticmodelid\s*=\s*"?({GUID})',
                      by_connection.get("connectionString") or "", re.IGNORECASE)
    if match:
        return match.group(1).lower()
    legacy = by_connection.get("pbiModelDatabaseName") or ""
    if re.fullmatch(GUID, legacy):
        return legacy.lower()
    return None


def list_semantic_models(credential, workspace_id: str):
    """Return {model id (lower-case): display name} for a Fabric workspace.

    Calls the Fabric REST API (GET /workspaces/{id}/semanticModels) with the
    same service principal used for the deployment, following continuation
    links until every page has been read.
    """
    token = credential.get_token("https://api.fabric.microsoft.com/.default").token
    models = {}
    url = f"https://api.fabric.microsoft.com/v1/workspaces/{workspace_id}/semanticModels"
    while url:
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(request, timeout=60) as response:
            body = json.load(response)
        for model in body.get("value", []):
            models[model["id"].lower()] = model["displayName"]
        url = body.get("continuationUri")
    return models


def rebind_byconnection_reports(staging_root: Path, staged_item_paths,
                                credential, dev_workspace_id: str):
    """Turn staged byConnection reports into byPath reports.

    Report developers commit reports with a live "byConnection" reference to
    the semantic model in the DEV workspace, so they can work on thin reports
    locally (report-level measures stay in the report). Deployed as-is, those
    reports would keep pointing at the dev model in every environment.

    A report is rebound only when we can prove which model it uses:
      1. its connection carries a semantic model ID, and
      2. that ID belongs to a model in this repo's DEV workspace
         (DEV_WORKSPACE_ID), and
      3. that dev model has the same name as a semantic model being deployed.
    Matching on the ID, not just the name, means a report connected to a
    same-named model in some OTHER workspace is never redirected.

    For a report that passes, we rewrite the STAGED copy of definition.pbir to
    a byPath reference to the model. fabric-cicd then rebinds it to the model
    in the target workspace, exactly as it does for byPath reports. The files
    in the content repo are never changed. Every other byConnection report is
    deployed unchanged, with a warning saying why.
    """
    # Collect the staged byConnection reports first, so we only call the
    # Fabric API when there is something to check.
    candidates = []   # (staged report path, report folder, parsed pbir, byConnection)
    for rel in staged_item_paths.values():
        if not rel.endswith(".Report"):
            continue
        report_dir = staging_root / rel
        pbir_file = report_dir / "definition.pbir"
        if not pbir_file.is_file():
            continue
        with open(pbir_file, "r", encoding="utf-8-sig") as fh:
            pbir = json.load(fh)
        by_connection = (pbir.get("datasetReference") or {}).get("byConnection")
        if by_connection:
            candidates.append((rel, report_dir, pbir, by_connection))
        # byPath (or no reference): fabric-cicd handles it, nothing to do.

    if not candidates:
        return

    if not dev_workspace_id:
        print(f"  WARNING: {len(candidates)} report(s) use byConnection, but "
              "DEV_WORKSPACE_ID is not set, so they cannot be verified and "
              "will be deployed unchanged (still pointing at the model they "
              "were built against). Set the dev_workspace_id input to enable "
              "rebinding:")
        for rel, *_ in candidates:
            print(f"    - {rel}")
        return

    try:
        dev_models = list_semantic_models(credential, dev_workspace_id)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        # Without the dev model list we can't tell which reports are safe to
        # rebind. Stop rather than risk deploying reports that point at dev.
        print(f"ERROR: could not list semantic models in the dev workspace "
              f"{dev_workspace_id}: {exc}")
        print("The service principal needs at least Viewer access to the dev "
              "workspace so byConnection reports can be verified.")
        sys.exit(1)

    staged_models = {}   # lower-cased display name -> staged model folder
    for rel in staged_item_paths.values():
        if rel.endswith(".SemanticModel"):
            model_dir = staging_root / rel
            staged_models[item_display_name(model_dir).casefold()] = model_dir

    for rel, report_dir, pbir, by_connection in candidates:
        catalog = connection_catalog(by_connection.get("connectionString")) or "unknown"
        model_id = connection_model_id(by_connection)
        unchanged = "It will be deployed unchanged and keep pointing at that model."

        if model_id is None:
            print(f"  WARNING: report '{rel}' uses byConnection to model "
                  f"'{catalog}' but its connection has no semantic model ID, "
                  f"so it cannot be verified. {unchanged}")
            continue
        if model_id not in dev_models:
            print(f"  WARNING: report '{rel}' uses byConnection to model "
                  f"'{catalog}' ({model_id}), which is not in the dev "
                  f"workspace. {unchanged}")
            continue
        dev_name = dev_models[model_id]
        model_dir = staged_models.get(dev_name.casefold())
        if model_dir is None:
            print(f"  WARNING: report '{rel}' uses dev model '{dev_name}', "
                  f"which is not in this repo. {unchanged}")
            continue

        # Relative path from the report folder to the model folder, as
        # Desktop would write it for a byPath report (e.g. ../Sales.SemanticModel).
        model_rel = Path(os.path.relpath(model_dir, report_dir)).as_posix()
        pbir["datasetReference"] = {"byPath": {"path": model_rel}}
        with open(report_dir / "definition.pbir", "w", encoding="utf-8") as fh:
            json.dump(pbir, fh, indent=2)
        print(f"  Rebound report: {rel} → "
              f"{model_dir.relative_to(staging_root).as_posix()}")


staging_dir = tempfile.mkdtemp(prefix="fabric_deploy_")

try:
    # ── Copy item folders into the staging directory, keeping their paths ─────
    # Each ".SemanticModel" / ".Report" folder is copied to
    #   <staging>/<its path relative to the source folder>/<item folder>
    # so report and model stay siblings (byPath "../Model.SemanticModel" keeps
    # working) and fabric-cicd recreates the same folders in the workspace.
    #
    # Fabric item names must be unique per item type within a workspace, no
    # matter which folder they sit in. The item folder name encodes both name
    # and type, so we still fail fast on a duplicate folder name rather than
    # letting one silently overwrite the other at publish time.
    models_copied = []
    reports_copied = []
    seen_names = {}           # item folder name -> repo path (duplicate check)
    staged_item_paths = {}    # item folder name -> posix path under staging root
    for item_path, suffix in find_item_folders(source_path):
        if item_path.name in seen_names:
            print(f"ERROR: Duplicate item folder name '{item_path.name}'.")
            print("Fabric requires item names to be unique per type within a")
            print("workspace, even across different folders. Rename one of them.")
            print(f"Conflicting paths: {seen_names[item_path.name]} and {item_path}")
            sys.exit(1)
        seen_names[item_path.name] = item_path

        rel_path = item_path.relative_to(source_path)   # e.g. sales/My Report.Report
        dest = Path(staging_dir) / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)  # create intermediate folders
        shutil.copytree(str(item_path), str(dest))
        staged_item_paths[item_path.name] = rel_path.as_posix()

        kind = "semantic model" if suffix == ".SemanticModel" else "report"
        (models_copied if suffix == ".SemanticModel" else reports_copied).append(item_path.name)
        print(f"  Staged {kind}: {rel_path.as_posix()}")

    # ── Rebind byConnection reports to the models being deployed ──────────
    # Reports built locally as thin reports carry a byConnection reference to
    # the dev workspace's model. Rewrite the staged copies to byPath so
    # fabric-cicd points them at the model in the target workspace. Must run
    # after every item is staged, so all models are known.
    rebind_byconnection_reports(Path(staging_dir), staged_item_paths,
                                credential, dev_workspace_id)

    # ── Merge parameter files into a single parameter.yml ──────────────────
    # fabric-cicd always looks for one parameter.yml at the root of
    # repository_directory. To support a separate parameter file per semantic
    # model, we read every parameter file found under the source folder and
    # merge their contents into one file at the staging root.
    #
    # The two top-level keys fabric-cicd understands (key_value_replace and
    # find_replace) are both lists of rules, so merging is just concatenating
    # the lists. Each rule stays scoped to its model on its own: key_value_replace
    # rules use `item_name`, and find_replace rules use a `file_path` that starts
    # with the item folder name. fabric-cicd resolves file_path relative to the
    # staging root, where items now sit in their original sub-folders, so we
    # rewrite those paths with remap_file_paths() while merging.
    parameter_files = list(find_parameter_files(source_path))
    merged_parameters = {}
    for pf in parameter_files:
        with open(pf, "r") as fh:
            data = yaml.safe_load(fh) or {}
        for rules in data.values():
            if isinstance(rules, list):
                remap_file_paths(rules, staged_item_paths)
        for key, value in data.items():
            if isinstance(value, list):
                merged_parameters.setdefault(key, []).extend(value)
            else:
                # Non-list keys are unexpected for fabric-cicd's schema; keep
                # the last one seen but warn so it isn't silently lost.
                if key in merged_parameters and merged_parameters[key] != value:
                    print(f"  WARNING: conflicting value for top-level key '{key}' "
                          f"in {pf.name}; keeping the most recently merged value.")
                merged_parameters[key] = value
        print(f"  Merged parameter file: {pf.name}")

    if merged_parameters:
        with open(Path(staging_dir) / "parameter.yml", "w") as fh:
            yaml.safe_dump(merged_parameters, fh, sort_keys=False, allow_unicode=True)
        print(f"  Wrote combined parameter.yml from {len(parameter_files)} file(s).")
    else:
        print("No parameter files found — deploying without parameter substitution.")

    print(f"Staging complete: {len(models_copied)} semantic model(s), "
          f"{len(reports_copied)} report(s).")


    # =========================================================================
    # 5. Deploy Semantic Models
    # =========================================================================
    # We deploy Semantic Models before Reports because Reports depend on
    # Semantic Models as their data source. Deploying in dependency order means
    # the Report always binds to an up-to-date model — there is no window where
    # a newly deployed Report is pointing at an outdated Semantic Model.
    #
    # Both deployments use the SAME staging_dir as repository_directory. This
    # is the key to byPath resolution: by having both item types in the same
    # directory, the reports workspace can look up the semantic model by its
    # local path when resolving "byPath" references in report definition files.
    #
    # item_type_in_scope restricts each call to one item type so that the
    # semantic model step doesn't accidentally try to deploy the report and
    # vice versa.

    print(f"\nDeploying Semantic Models to workspace {workspace_id}...")

    semantic_model_workspace = FabricWorkspace(
        workspace_id=workspace_id,
        token_credential=credential,
        repository_directory=staging_dir,      # ← the combined staging directory
        item_type_in_scope=["SemanticModel"],  # ← only deploy semantic models in this pass
        environment=environment_name,          # ← selects the right parameter.yml values
    )

    publish_all_items(semantic_model_workspace)
    print("Semantic Models deployed successfully.")


    # =========================================================================
    # 6. Deploy Reports
    # =========================================================================
    # Same staging_dir, same workspace instance pattern — just a different
    # item_type_in_scope. Because this workspace instance was initialised with
    # the same staging_dir that contains the semantic model folders, it can
    # find and resolve the "byPath" reference in definition.pbir, look up
    # the semantic model that was just deployed, and automatically rewrite
    # the connection to point at that model's ID in the target workspace.
    # Reports committed with byConnection reach this point as byPath too,
    # because rebind_byconnection_reports() rewrote their staged copies.

    print(f"\nDeploying Reports to workspace {workspace_id}...")

    report_workspace = FabricWorkspace(
        workspace_id=workspace_id,
        token_credential=credential,
        repository_directory=staging_dir,  # ← same combined staging directory
        item_type_in_scope=["Report"],     # ← only deploy reports in this pass
        environment=environment_name,
    )

    publish_all_items(report_workspace)
    print("Reports deployed successfully.")

finally:
    # =========================================================================
    # 7. Clean up the staging directory
    # =========================================================================
    # Always remove the temporary staging directory after deployment, whether
    # it succeeded or failed. shutil.rmtree removes the directory and all its
    # contents recursively — the equivalent of "rm -rf" on Linux.
    # The try/finally block guarantees this runs even if an exception is raised
    # above, so we never leave orphaned temp files on the runner.
    shutil.rmtree(staging_dir, ignore_errors=True)
    print("\nStaging directory cleaned up.")

print("Deployment complete.")
