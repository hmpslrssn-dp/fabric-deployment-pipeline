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
# WHY A COMBINED STAGING DIRECTORY?
# ---------------------------------
# fabric-cicd resolves "byPath" references in report definition files by
# looking up the referenced semantic model in the same FabricWorkspace
# instance's item registry. That registry is built from a single
# repository_directory — it only knows about items inside that one folder.
#
# Our content repos spread items across per-data-source sub-folders. If we
# pointed a FabricWorkspace instance at one of those sub-folders, it would only
# know about that data source's items, and a byPath lookup that crossed folders
# would fail with "Semantic model not found in the repository."
#
# The solution is to copy every deployable item we find under the source folder
# into a single temporary directory before deploying, then point ONE
# FabricWorkspace instance at that combined directory. All semantic models and
# reports are now in the same registry, so byPath lookups succeed and
# fabric-cicd can automatically rebind each report to the correct semantic
# model in the target workspace.
# =============================================================================

import os
import sys
import shutil
import tempfile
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
# 4. Build a combined staging directory
# =============================================================================
# fabric-cicd requires all items it needs to cross-reference to be in the
# same repository_directory. Because our repo spreads items across per-data-
# source sub-folders, we create a temporary flat directory that contains only
# the deployable item folders gathered from everywhere under the source folder.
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

print("Building combined staging directory for deployment...")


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


staging_dir = tempfile.mkdtemp(prefix="fabric_deploy_")

try:
    # ── Copy item folders into the flat staging directory ──────────────────
    # Both ".SemanticModel" and ".Report" folders are copied to the staging
    # root so they sit side-by-side, exactly as fabric-cicd expects for byPath
    # resolution. If two items anywhere under the source folder share the same
    # folder name they would collide in the flat staging dir — we detect that
    # and fail with a clear message rather than silently overwriting.
    models_copied = []
    reports_copied = []
    for item_path, suffix in find_item_folders(source_path):
        dest = Path(staging_dir) / item_path.name
        if dest.exists():
            print(f"ERROR: Duplicate item folder name '{item_path.name}'.")
            print("Two items under the source folder share the same name, which")
            print("collides when staged into a single flat directory. Rename one")
            print(f"of them. Conflicting path: {item_path}")
            sys.exit(1)
        shutil.copytree(str(item_path), str(dest))
        if suffix == ".SemanticModel":
            models_copied.append(item_path.name)
            print(f"  Staged semantic model: {item_path.name}")
        else:
            reports_copied.append(item_path.name)
            print(f"  Staged report: {item_path.name}")

    # ── Merge parameter files into a single parameter.yml ──────────────────
    # fabric-cicd always looks for one parameter.yml at the root of
    # repository_directory. To support a separate parameter file per semantic
    # model, we read every parameter file found under the source folder and
    # merge their contents into one file at the staging root.
    #
    # The two top-level keys fabric-cicd understands (key_value_replace and
    # find_replace) are both lists of rules, so merging is just concatenating
    # the lists. Each rule stays scoped to its model on its own: key_value_replace
    # rules use `item_name`, and find_replace rules use a `file_path` prefixed
    # with the item folder name. Those file_path values are relative to the
    # staging root, and because every item folder is staged at that root, the
    # existing paths continue to work unchanged.
    parameter_files = list(find_parameter_files(source_path))
    merged_parameters = {}
    for pf in parameter_files:
        with open(pf, "r") as fh:
            data = yaml.safe_load(fh) or {}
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
