[![Usage Statistics](https://github.com/synman/OctoPluginStats/actions/workflows/get-data.yaml/badge.svg)](https://synman.github.io/OctoPluginStats/#uploadmanagertabContainer)
# Upload Manager Tab Plugin for Octoprint

Shows OctoPrint's Upload Manager in a tab instead of a dialog.

OctoPrint's bundled Upload Manager opens as a pop-up window over the page. This plugin moves that same
window into its own **Upload Manager** tab, so your printer's files stay one click away with nothing
covering the page. It adds no new file features. Printing, moving and removing files all work the way
OctoPrint already does them, with one click less: after you copy, move or delete several files, the progress
box closes by itself when every file worked.

![The Upload Manager in its own tab](docs/images/live20-tab.png)

Here are some of Upload Manager Tab's capabilities:

* Shows OctoPrint's bundled Upload Manager in a tab, with nothing covering the page
* Stretches the file list to fill the tab across, down, or both
* Hides names you never want to see, such as `@eaDir` on a NAS share, using simple patterns
* Reopens your last folder and list style when you come back
* Closes the progress box by itself after a copy, move or delete of several files, unless a file failed
* Shows or hides the Uploaded, Last Printed and Size columns
* Grays or hides the Files panel's folder icon
* Works on OctoPrint 1.11 and 2.0, and with UI Customizer

## Prerequisites

- OctoPrint 1.11.0 or newer. Version 0.1.2 is tested on 1.11.0, 1.11.8 and 2.0.3 (proof: `tests/uploadmanagertab-probe.py` run on each). Other versions are expected to work but are not tested.
- The bundled **Upload Manager** plugin enabled (it ships with OctoPrint).

## Dependencies

Everything this plugin uses that is not in this repository.

**Always needed**

| Dependency | Version | Needed by | Proof |
|---|---|---|---|
| OctoPrint, with its bundled Upload Manager plugin | 1.11.0 or newer | everything: it runs the plugin and owns the window the tab shows | `octoprint_uploadmanagertab/__init__.py`, `octoprint_uploadmanagertab/static/js/uploadmanagertab.js` |
| Python | 3.7 or newer, below 4 | the plugin, inside OctoPrint's own Python | `pyproject.toml` |

jQuery, Bootstrap and Knockout come with OctoPrint. The plugin installs no Python package of its own.

**Needed only for**

| For | Dependency | Version | Proof |
|---|---|---|---|
| Install and build | setuptools | 68 or newer | `pyproject.toml` |
| Install from the URL, and update notices | github.com | none | `get_update_information` in `octoprint_uploadmanagertab/__init__.py` |
| Update notices | OctoPrint's bundled Software Update plugin | none | `octoprint_uploadmanagertab/__init__.py` |
| Tests | Playwright with its Chromium browser | none | `tests/uploadmanagertab-probe.py` |
| Tests | pytest | none | `tests/test_probe.py`, `tests/test_readme_dependencies.py` |

`pyproject.toml` lists the test packages as the extra named `test`.

## Install

Install from the OctoPrint Plugin Manager using this URL:

```
https://github.com/synman/OctoPrint-UploadManagerTab/archive/main.zip
```

Full steps, uninstall and upgrade notes are in [docs/install-guide.md](docs/install-guide.md).

## Usage

Open the **Upload Manager** tab at the top of OctoPrint. Use the eight settings under
**Settings > Upload Manager Tab** to choose the columns, the layout and what is hidden.

The day-to-day guide, with a printer example for every setting, is
[docs/operators-guide.md](docs/operators-guide.md).

Something not right? See [docs/troubleshooting.md](docs/troubleshooting.md). Unfamiliar word? See
[docs/glossary.md](docs/glossary.md).

## Known limits

- **Hide by pattern** applies to this tab only. The Files panel and the copy dialog still show every file.
- **Remember view** is stored in each browser, not on the printer. A new browser or a cleared browser
  starts from OctoPrint's default view.
- Apart from its folder icon, the Files panel is unchanged. The copy dialog is unchanged.
- The progress box after **Refresh thumbnails** on several files, which only OctoPrint 2.0 has, still waits for **Close**.
- Closing the progress box relies on a part of OctoPrint that is not a public interface. If a later OctoPrint drops it,
  the box waits for **Close** again and nothing else changes.

## Project structure

```
octoprint_uploadmanagertab/   the plugin package
  __init__.py                 settings defaults, tab and settings templates, update hook
  static/js/uploadmanagertab.js   moves the bundled dialog into the tab
  static/css/uploadmanagertab.css
  templates/                  the settings form (the tab template is empty by design)
docs/                         operator, install, troubleshooting and glossary guides
docs/images/                  screenshots used in this file and in GitHub issues
tests/uploadmanagertab-probe.py   live browser probe (development only)
tests/test_probe.py           pytest wrapper for the probe, one test per check
tests/test_readme_dependencies.py   checks the Dependencies section against pyproject.toml
pyproject.toml, setup.py, MANIFEST.in   packaging
```

## Development

The probe drives a running OctoPrint with a headless Chromium browser through Playwright.

```
pip install playwright pytest
playwright install chromium
UMT_BASE=http://127.0.0.1:5000 UMT_RIG=<folder holding an apikey file> python3 tests/uploadmanagertab-probe.py
```

`python3 -m pytest tests` runs the same probe with one result per check. It needs the same two variables, and
skips every probe test without them. It ignores `UMT_ONLY` and runs every check. A part
the OctoPrint under test cannot run, such as the storage selector on 1.11, shows as a warning.

- `UMT_BASE` is the URL of the OctoPrint instance under test.
- `UMT_RIG` is the folder that holds a text file named `apikey` with that instance's API key.
- The probe creates test files, folders, a group and three users, and sets this plugin's settings to the defaults for the run. It removes what it made and puts your settings back at the end, also after an error, Ctrl-C, `SIGTERM` or a closed terminal. Anything it could not remove shows as a `FAIL cleanup` line. A closed terminal cannot show it, so send the output to a file if you may close the terminal. The run stops then, with `nohup` too, because Playwright closes its browsers. A file or folder that already has one of its names is used as it is and left alone. Run one probe at a time against a server, because two share those names. Point it at a test instance, never a printer in use.
- `UMT_ONLY` (optional) is a comma list of check numbers to run.

The probe prints one PASS, FAIL or SKIP line per check, plus a SKIP line for each part it could not run, and
exits non-zero on any FAIL.

A `NOTE OctoPrint sent an empty file list` line is not a failure. OctoPrint 2.0.3 answers a file list request with an empty local list when a folder is removed at that moment, and logs `Error while fetching storage entries for local`. The probe removes folders while other pages load, so it asks again.

Checks 10 to 14 change files or users on the rig, so they run after checks 1 to 9.

- Check 10 (drag and drop) drops a file on the drop zone and removes it afterwards. It needs nothing else.
- Check 11 (SD storage) needs a virtual printer with a ready SD card and the rig's `basedir/virtualSd` folder. It writes one file there and removes it. Without them the check prints SKIP.
- Check 12 (copy and move) creates two files and a folder at the root and removes them afterwards.
- Check 13 (limited users) creates one group and two users and removes them afterwards.
- Check 14 (progress box) creates nine files, a folder and a user, then copies, moves and deletes several files at once. It removes what is left afterwards.

To build an installable zip, run `python3 -m py_compile octoprint_uploadmanagertab/*.py setup.py`
and then zip the repository, excluding `.git`, under one top folder.

## Keeping the docs current

Update `docs/operators-guide.md` when `get_settings_defaults` or the settings template changes. Update the Dependencies section when `pyproject.toml` or an import changes; `tests/test_readme_dependencies.py` fails when a package in `pyproject.toml` is missing from it. Update the tested versions here and in `docs/install-guide.md` after running the probe on a new OctoPrint release.

## Contributing

Open an issue or a pull request on GitHub. Keep changes to the plugin's behaviour in step with the
guides in `docs/`. Leave the bundled Upload Manager's own behaviour alone: closing the progress box is the one
exception.

## Screenshots

**Stock OctoPrint 2.0**

![Upload Manager tab on stock OctoPrint 2.0](docs/images/live20-tab.png)

![Upload Manager Tab settings on stock OctoPrint 2.0](docs/images/live20-settings.png)

**OctoPrint 1.11.8 with UI Customizer, on a CNC machine**

![Upload Manager tab on a CNC machine](docs/images/qbp-octo-tab.png)

![Upload Manager Tab settings on a CNC machine](docs/images/qbp-octo-settings.png)

**OctoPrint 1.11.8 with UI Customizer, on a laser**

![Upload Manager tab on a laser](docs/images/atom-octo-tab.png)

![Upload Manager Tab settings on a laser](docs/images/atom-octo-settings.png)

## License

AGPLv3. See [LICENSE](LICENSE).
