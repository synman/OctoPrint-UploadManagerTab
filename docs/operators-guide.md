# Operators Guide

This guide is for running the Upload Manager Tab day to day: what you see, what each setting does, and
what to check when something looks wrong.

Examples use 3D printers and print files.

## What you get

OctoPrint's Upload Manager is the file window you open from the Files panel. By default it pops up over
the page. With this plugin it lives in its own **Upload Manager** tab next to your other OctoPrint tabs.

Use it to:

- Look through a folder of old prints, such as `Benchies/`, without a pop-up covering the page.
- Load or print a `.gcode` file, or download a copy.
- Check when a file was uploaded or last printed.
- Move or remove an old test print.

Apart from its folder icon, the Files panel works as before. So does the copy dialog.

## Open the tab

1. Click the **Upload Manager** tab at the top of OctoPrint.
2. Or, from any other tab, click the folder icon in the Files panel. That icon switches to this tab. It does
   nothing while this tab is showing, and the **Files panel icon** setting decides whether it grays or hides.

Printing and file actions are OctoPrint's own. The plugin changes where the window is shown, and when the
progress box closes.

## Copy, move or delete several files

1. Select the files. Click the first one, then hold Shift and click the last one.
2. Click **Copy to...** or **Move to...**, pick the folder and click **Continue**. Or click **Remove...** and then
   **Proceed** in the **Are you sure?** box.
3. A progress box counts through the files.
4. When every file worked, the box closes by itself. With only a few small files it is gone in a blink.
5. If a file failed, the box stays open with a red bar and a line that names the file. Scroll the list if you do not see
   the line. Then click **Close**.

There is no setting for this. A single file works as it always did: OctoPrint 2.0 closes the box itself, and OctoPrint
1.11 shows none. After **Refresh thumbnails** on several files, which only OctoPrint 2.0 has, the box waits for
**Close**.
(proof: check 14 in `tests/uploadmanagertab-probe.py`)

## The eight settings

Find them under **Settings > Upload Manager Tab**. Defaults are the values the plugin ships with. A change shows
at once, with no reload or restart. **Save** keeps it, and **Close** without saving undoes it.
(proof: `get_settings_defaults` in `octoprint_uploadmanagertab/__init__.py`; labels from
`octoprint_uploadmanagertab/templates/uploadmanagertab_settings.jinja2`)

| Setting | Label in Settings | Default | What it does |
|---|---|---|---|
| `fill_horizontal` | Fill horizontal | on | Stretches the file list to the inner edges of the tab. |
| `fill_vertical` | Fill vertical | on | Fits the list to the window height and scrolls inside it. Off: the page scrolls instead. |
| `hide_pattern` | Hide by pattern | `@eaDir` | Hides names that match. Comma-separated; `*` matches any text. |
| `remember_view` | Remember view | on | Reopens the last folder and list style when you come back, plus the storage on OctoPrint 2.0. |
| `show_uploaded` | Show Uploaded column | on | Shows the date each file was uploaded. |
| `show_printed` | Show Last Printed column | on | Shows the date each file was last printed. |
| `show_size` | Show Size column | on | Shows the file size, or the total for a folder. |
| `files_icon` | Files panel icon | Disable while this tab is open | The folder icon in the Files panel. The other choice is **Hide**. |

### Examples with printers and files

- **Hide by pattern** `@eaDir`: the default. It hides any `@eaDir` entry in the list. Add more names with
  commas, for example `@eaDir, *.tmp`. A `*` matches any text, so `*.tmp` hides every name ending in `.tmp`.
- **Hide by pattern** applies to this tab only. A file you hide here still shows in the Files panel.
- **Show Last Printed column** on: useful when you keep many test prints and want the one you ran last week.
- **Show Size column** off: a shorter list if you only care about names.
- **Fill vertical** off: the whole OctoPrint page scrolls instead of only the list. Useful on a small
  screen beside the printer.
- **Remember view** on: if you last looked at `Benchies/`, the tab reopens there. The memory is stored in
  the browser you used, so a second computer starts fresh.

## Known limits

- Hide by pattern does not change the Files panel or the copy dialog.
- Remember view is per browser.
- OctoPrint 1.11 has no storage selector, so Remember view keeps only the folder and list style there.

## Check it works

1. Open the **Upload Manager** tab. The file list should load inside the tab, not in a pop-up.
2. Turn **Show Size column** off in Settings. The Size column disappears at once. Turn it back on.
3. Delete two test files at once. The progress box closes by itself when both are gone.
4. If a check fails, go to [troubleshooting.md](troubleshooting.md).
