# Social Media Clicker (python-web-typer)

Selenium automation for social media accounts (log in, follow, unfollow, like,
live chat, own posts), driven from the command line or from a PyQt6 control panel.
Usage of every command: `python main.py --help` (also at the top of `main.py`).

## Setup

```bash
git submodule update --init                 # python_task_queue_scheduler + the UI kit
pip install -e .                            # app dependencies (selenium, PyQt6, ...)
pip install -e "libs/tkinter-ui-kit[qt]"    # shared UI kit, for the GUI (Python >= 3.10)
```

## GUI and UI kit

`python main.py gui` opens the control panel. The GUI (control panel and the
CAPTCHA popup) uses PyQt6 and the shared UI kit `qt_ui_kit` (dark theme, fonts,
widgets), from the `libs/tkinter-ui-kit` git submodule
(https://github.com/CyrilGendarme/tk-ui-kit-popuri). `main.py` adds that folder to
`sys.path` when the kit is not pip-installed, so after `git submodule update --init`
the GUI also runs without the `pip install -e` line above. The kit is not listed in
`pyproject.toml` (a local path dependency would break installs).
