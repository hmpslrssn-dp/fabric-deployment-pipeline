"""Finding the models to test, from the folder layout of a tests directory.

Each direct subfolder of the tests directory is named exactly like a semantic
model in the target workspace, and holds that model's test files:

    tests/
      Health and Safety Model/
        structure.tests.dax
        spefr.tests.dax
        baselines/spefr.yml       (baseline configs: not run by the tests)
      Industrial Hygiene/
        structure.tests.dax

Pairing tests with models by folder name means a test file can only ever run
against the model it sits under, with no mapping file to keep in sync, and the
dataset IDs are looked up by name at run time (see PowerBIClient.list_datasets).
"""

import pathlib


def model_folders(models_dir: pathlib.Path) -> list[pathlib.Path]:
    """Return the model folders in a tests directory, sorted by name.

    Folders whose names start with "." or "_" are skipped, so helper folders
    (e.g. "_shared") can live alongside model folders without being mistaken
    for a model.
    """
    return sorted(
        p for p in models_dir.iterdir()
        if p.is_dir() and not p.name.startswith((".", "_"))
    )


def test_files(model_folder: pathlib.Path) -> list[pathlib.Path]:
    """The *.dax test files directly inside a model folder, sorted so runs are repeatable.

    Subfolders (such as baselines/) are not searched.
    """
    return sorted(model_folder.glob("*.dax"))
