"""
Control panel: one tab per platform with its settings and action buttons, and a
log area for everything the actions report.

Settings edits apply immediately (also to a running action) and are written to
config.USER_SETTINGS_PATH with "Save settings", where the CLI picks them up too.
One action runs at a time, on a worker thread, in the automation browser: it
stays open afterwards, each platform in its own tab.
"""

import logging
import threading
from dataclasses import dataclass
from typing import Callable, List, Optional

from PyQt6 import sip
from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QStandardItem, QStandardItemModel
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QStyle,
    QStyleOptionComboBox,
    QStylePainter,
    QDoubleSpinBox,
    QGroupBox,
    QLabel,
    QListWidget,
    QLineEdit,
    QMainWindow,
    QInputDialog,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QWidget,
)

from qt_ui_kit import (
    HeaderLabel,
    LogView,
    LogViewHandler,
    ScrollableFrame,
    TextEditor,
    add_form_row,
    dim_label,
    form_layout,
    hbox,
    set_invalid,
    set_variant,
    vbox,
)
from qt_ui_kit.theme import SPACE_MD, SPACE_XS

from .. import accounts, config
from ..cancellation import (
    Cancelled,
    HoldTimeout,
    cancellable_sleep,
    count_task_holds,
    set_location_probe,
    hold_actions,
    is_held,
    release_actions,
    request_cancel,
    reset_cancel,
)
from ..engagement import (
    PLATFORMS,
    FollowedStore,
    auto_chat,
    auto_follow,
    BadCredentials,
    BotBlocked,
    auto_login,
    credentials,
    login_platforms,
    auto_like,
    auto_own_posts,
    auto_like_comments,
    comment_like_settings,
    auto_review_comments,
    review_comment_platforms,
    review_comment_settings,
    StopReview,
    auto_unfollow,
    chat_platforms,
    chat_settings,
    check_chat_settings,
    check_session,
    keep_list,
    like_settings,
    own_posts_settings,
    platform_settings,
    unfollow_settings,
)
from ..humanize import Humanized
from ..keep_awake import keep_awake
from ..user_settings import save_user_settings
from ..webpage_interactions.consent import start_consent_refuser
from ..webpage_interactions.human_check import (
    find_human_check,
    is_bot_block,
    present_human_check,
    try_solve_human_check,
)
from ..webpage_interactions.mutation_observer import start_dom_observer_thread
from ..webpage_interactions.pick_webdriver import (
    get_webdriver,
    open_profile_browser,
    release_webdriver,
    wait_profile_free,
)
from .qt_app import qt_app

__all__ = ["ControlPanel", "run_gui"]

logger = logging.getLogger(__name__)

_LOG_MAX_LINES = 5000


# ---------------------------
# Setting editors
# ---------------------------


class HumanizedEdit(QWidget):
    """avg / max / min spin boxes. Emits `changed` only with a valid Humanized."""

    changed = pyqtSignal(object)

    def __init__(self, value: Humanized, integer: bool):
        super().__init__()
        layout = hbox(parent=self)
        self._boxes = []
        for label, number in (("avg", value.mean), ("max", value.max), ("min", value.min)):
            box = QSpinBox() if integer else QDoubleSpinBox()
            box.setRange(0, 1_000_000)
            if not integer:
                box.setDecimals(2)
            box.setValue(number)
            box.valueChanged.connect(self._on_change)
            layout.addWidget(dim_label(label))
            layout.addWidget(box)
            layout.addSpacing(SPACE_MD)
            self._boxes.append(box)
        layout.addStretch()

    def _on_change(self) -> None:
        mean, maximum, minimum = (box.value() for box in self._boxes)
        valid = minimum <= mean <= maximum
        for box in self._boxes:
            set_invalid(box, not valid)
        if valid:
            self.changed.emit(Humanized(mean, maximum, minimum))


class LinesEdit(TextEditor):
    """One entry per line. Emits `changed` with the non-empty lines."""

    changed = pyqtSignal(object)

    def __init__(self, lines: List[str]):
        super().__init__("\n".join(lines))
        self.setFixedHeight(80)
        self.textChanged.connect(
            lambda: self.changed.emit([l.strip() for l in self.toPlainText().splitlines() if l.strip()])
        )


class ChecksCombo(QComboBox):
    """
    Dropdown of checkable items (value, label). Emits `changed` with the checked
    values, in list order. Values not among the choices (set by hand in the
    settings file) are kept as extra checked items.
    """

    changed = pyqtSignal(object)

    def __init__(self, choices, checked: List[str]):
        super().__init__()
        checked = [c for c in checked or () if c]
        known = {value for value, _ in choices}
        model = QStandardItemModel(self)
        for value, label in list(choices) + [(c, c) for c in checked if c not in known]:
            item = QStandardItem(label)
            item.setData(value, Qt.ItemDataRole.UserRole)
            item.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            item.setCheckState(Qt.CheckState.Checked if value in checked else Qt.CheckState.Unchecked)
            model.appendRow(item)
        self.setModel(model)
        # Clicking an item toggles it and keeps the list open
        self.view().pressed.connect(self._toggle)
        self._keep_open = False
        self._summary = ""
        self._refresh_text()

    def _toggle(self, index) -> None:
        item = self.model().itemFromIndex(index)
        checked = item.checkState() == Qt.CheckState.Checked
        item.setCheckState(Qt.CheckState.Unchecked if checked else Qt.CheckState.Checked)
        self._keep_open = True
        self._refresh_text()
        self.changed.emit(self.checked_values())

    def hidePopup(self) -> None:
        if self._keep_open:
            self._keep_open = False
            return
        super().hidePopup()

    def checked_values(self) -> List[str]:
        model = self.model()
        return [
            model.item(row).data(Qt.ItemDataRole.UserRole)
            for row in range(model.rowCount())
            if model.item(row).checkState() == Qt.CheckState.Checked
        ]

    def _refresh_text(self) -> None:
        model = self.model()
        labels = [
            model.item(row).text()
            for row in range(model.rowCount())
            if model.item(row).checkState() == Qt.CheckState.Checked
        ]
        self._summary = ", ".join(labels) or "(none)"
        self.setToolTip(self._summary)
        self.update()

    def paintEvent(self, event) -> None:
        # The box shows the checked labels, not the current item
        painter = QStylePainter(self)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        option.currentText = self._summary
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, option)
        painter.drawControl(QStyle.ControlElement.CE_ComboBoxLabel, option)


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    kind: str  # "int" / "float" (Humanized), "lines", "text", "bool", "choices"
    applies: Callable = lambda spec: True
    # "choices": spec -> [(value, label), ...]
    choices: Optional[Callable] = None


_SEARCH = lambda spec: spec.search_url is not None  # noqa: E731
_SHORTS = lambda spec: bool(spec.like and spec.like.shorts_search_url)  # noqa: E731

FOLLOW_FIELDS = (
    Field("max_follows", "Follows per run", "int"),
    Field("max_follows_per_24h", "Follows per 24h", "int"),
    Field("max_followers", "Only accounts under (followers)", "int", _SEARCH),
    Field("search_terms", "Search requests", "lines", _SEARCH),
    Field(
        "categories", "Live categories", "choices",
        lambda s: s.category_url is not None, choices=lambda s: s.categories,
    ),
    Field("search_scrolls", "Result pages per search", "int", lambda s: s.search_url or s.name == "facebook"),
    Field("seed_accounts", "Follow followers of", "lines", lambda s: s.name == "instagram"),
)
UNFOLLOW_FIELDS = (
    Field("keep", "Never unfollow", "lines"),
    Field("bot_followed_only", "Only accounts the bot followed", "bool"),
    Field("max_unfollows", "Unfollows per run", "int"),
    Field("max_unfollows_per_24h", "Unfollows per 24h", "int"),
)
LIKE_FIELDS = (
    Field("max_likes", "Likes per run", "int"),
    Field("max_likes_per_24h", "Likes per 24h", "int"),
    Field("search_terms", "Search requests", "lines"),
    Field("search_scrolls", "Result pages per search", "int"),
    Field("shorts", "Shorts only", "bool", _SHORTS),
)
CHAT_FIELDS = (
    Field("chat_url", "Chat URL (overrides account)", "text"),
    Field("messages", "Messages", "lines"),
    Field("interval", "Seconds between messages", "float"),
    Field("max_messages", "Messages per run", "int"),
)
REVIEW_COMMENT_FIELDS = (
    Field("messages", "Draft comments", "lines"),
    Field("shorts", "Shorts only", "bool", _SHORTS),
    Field("replies", "Reply to a comment of each post", "bool", lambda s: s.comment_reply is not None),
    Field("max_comments", "Comments per run", "int"),
    Field("max_comments_per_24h", "Comments per 24h", "int"),
    Field("search_terms", "Search requests", "lines"),
)
COMMENT_LIKE_FIELDS = (
    Field("max_likes", "Comment likes per run", "int"),
    Field("max_likes_per_24h", "Comment likes per 24h", "int"),
    Field("comments_per_post", "Comments liked per video", "int"),
    Field("shorts", "Under Shorts only", "bool", _SHORTS),
    Field("search_terms", "Search requests", "lines"),
)
OWN_POSTS_FIELDS = (
    Field("like", "Like my posts", "bool"),
    Field("comment", "Comment my posts", "bool"),
    Field("messages", "Comments", "lines"),
    Field("max_posts", "Posts per run", "int"),
    Field("scrolls", "Post list pages", "int"),
)


# ---------------------------
# Worker: one action, in the automation browser
# ---------------------------


_SESSION_STATES = {
    True: "logged in, session kept in the profile",
    False: "NOT logged in (the login didn't go through, or the window closed too early)",
    None: "couldn't tell whether the login worked (page blocked or slow)",
}


def _report_session(platform: str) -> str:
    """After a login by hand: checks in the automated browser whether the session is there."""
    if not wait_profile_free():
        return "the browser window is still shutting down, couldn't check the session"
    driver = get_webdriver()
    try:
        state = check_session(driver, platform)
    finally:
        release_webdriver(driver)
    (logger.info if state else logger.warning)("[%s] %s", platform, _SESSION_STATES[state])
    return _SESSION_STATES[state]


def _browser_alive(driver) -> bool:
    if driver is None:
        return False
    try:
        driver.current_window_handle
        return True
    except Exception:
        return False


class ActionWorker(QThread):
    captcha = pyqtSignal(str)  # a check the automatic attempt couldn't clear: needs the operator
    captcha_cleared = pyqtSignal()
    blocked = pyqtSignal(str, str)  # (title, description): the site refuses the browser, nothing to solve
    review = pyqtSignal(object)  # a ReviewItem: the operator decides what (if anything) is posted

    def __init__(self, title: str, action: Callable, automated: bool = True, count_checks: bool = True):
        """
        `action(driver)`; with `automated=False`, `action(None)`: it opens its own
        window. With `count_checks`, the action is abandoned at its
        config.HUMAN_CHECK_MAX_PER_TASK-th CAPTCHA (not for logins, which meet several).
        """
        super().__init__()
        self.title = title
        self._action = action
        self._automated = automated
        self._count_checks = count_checks
        self._review_answer: Optional[str] = None
        self._review_done = threading.Event()
        self._browser_closed = threading.Event()
        self._driver = None  # for the observer callbacks

    def _tab(self) -> Optional[str]:
        try:
            return self._driver.current_window_handle if self._driver is not None else None
        except Exception:
            return None

    def approve(self, item) -> Optional[str]:
        """
        Approver of review_comments, on the worker thread: asks the window and waits
        for the operator's answer. "" skips the post; the Stop button ends the review.
        """
        self._review_answer = None
        self._review_done.clear()
        self.review.emit(item)
        while not self._review_done.wait(0.5):
            cancellable_sleep(0, held=False)  # raises Cancelled once Stop was pressed
        if self._review_answer is None:
            raise StopReview()
        return self._review_answer

    def answer_review(self, text: Optional[str]) -> None:
        """From the window: the text to post, "" to skip, None to stop."""
        self._review_answer = text
        self._review_done.set()

    def _on_human_check(self, description: str) -> None:
        where = self._tab()  # only the action working in this tab waits for it
        if is_bot_block(description):
            hold_actions(description, unsolvable=True, where=where)  # the action ends at its next step
            self.blocked.emit(self.title, description)
            return
        hold_actions(description, where=where)
        if self._driver is not None:
            if try_solve_human_check(self._driver, description):
                release_actions()
                return
            present_human_check(self._driver)
        self.captcha.emit(f"{self.title}: {description}")

    def _on_human_check_cleared(self) -> None:
        release_actions()
        self.captcha_cleared.emit()

    def _on_browser_gone(self) -> None:
        """The user closed the browser window: end the action at once, cleanly."""
        self._browser_closed.set()
        request_cancel()

    def run(self) -> None:
        with keep_awake():  # a sleep would end the driver session mid-action
            self._run()

    def _run(self) -> None:
        reset_cancel()
        driver = None
        stop_observer = threading.Event()
        logger.info("▶ %s", self.title)
        try:
            if not self._automated:
                logger.info("■ %s finished: %s", self.title, self._action(None))
                return
            driver = self._driver = get_webdriver()
            start_consent_refuser(driver, stop_observer)
            # Any CAPTCHA / verification holds the action at its next step until solved
            start_dom_observer_thread(
                driver,
                stop_event=stop_observer,
                detector=find_human_check,
                on_detected=self._on_human_check,
                on_cleared=self._on_human_check_cleared,
                on_browser_gone=self._on_browser_gone,
                still_active=is_held,
            )
            count_task_holds(self._count_checks)
            set_location_probe(self._tab)
            result = self._action(driver)
            logger.info("■ %s finished: %s", self.title, result)
        except Cancelled:
            if self._browser_closed.is_set():
                logger.info("■ %s ended: browser window closed", self.title)
            else:
                logger.warning("■ %s stopped", self.title)
        except (ValueError, HoldTimeout) as e:  # configuration problems, unsolved check
            logger.error("■ %s: %s", self.title, e)
        except Exception as e:
            if driver is None and self._automated:  # the browser didn't start (profile already open...)
                logger.error("■ %s: %s", self.title, str(e).splitlines()[0])
            # A WebDriver call may fail before the observer notices the closed window
            elif self._browser_closed.is_set() or not _browser_alive(driver):
                logger.info("■ %s ended: browser window closed", self.title)
            else:
                logger.exception("■ %s failed", self.title)
        finally:
            set_location_probe(None)
            count_task_holds(False)
            stop_observer.set()
            release_actions()
            if driver is not None:
                release_webdriver(driver)


# ---------------------------
# Main window
# ---------------------------


class ControlPanel(QMainWindow):
    # [(platform, message shown by the platform)], emitted from the worker thread
    credentials_refused = pyqtSignal(list)
    # [(platform, block message)]: bot protection refused the automated browser
    bot_blocked = pyqtSignal(list)

    def __init__(self):
        super().__init__()
        self.credentials_refused.connect(self._on_credentials_refused)
        self.bot_blocked.connect(self._on_bot_blocked)
        self.setWindowTitle("Social Media Clicker")
        self.resize(1000, 850)
        self._worker: Optional[ActionWorker] = None
        self._captcha_box: Optional[QMessageBox] = None
        self._action_buttons: List[QPushButton] = []
        self._dirty = False

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self._build_top())
        splitter.addWidget(self._build_log_area())
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        self.setCentralWidget(splitter)
        self._set_running(False)

    # ----- layout -----

    def _build_top(self) -> QWidget:
        top = QWidget()
        layout = vbox(margins=SPACE_MD, parent=top)

        toolbar = hbox()
        save = QPushButton("Save settings")
        set_variant(save, "accent")
        save.clicked.connect(self._save)
        stats = QPushButton("Show stats")
        stats.clicked.connect(self._show_stats)
        setup = QPushButton("Check setup")
        setup.setToolTip("What each action still needs, per platform (settings only, no browser)")
        setup.clicked.connect(self._show_setup)
        login_all = QPushButton("Log in to all configured")
        login_all.clicked.connect(self._login_all)
        chat_all = QPushButton("Chat on all configured")
        chat_all.clicked.connect(self._chat_all)
        self._action_buttons += [login_all, chat_all]
        self._stop = QPushButton("Stop")
        set_variant(self._stop, "danger")
        self._stop.clicked.connect(self._request_stop)
        # One switch for every action: safe by default
        self._dry_run = QCheckBox("Dry run (no clicks)")
        self._dry_run.setChecked(True)
        self._dry_run.setToolTip(
            "Actions go through the pages and find the buttons, but click, type and record nothing"
        )
        # Testing real actions: a cap for this session only (config.ACTION_LIMIT, not saved)
        limit = QSpinBox()
        limit.setRange(0, 99)
        limit.setSpecialValueText("as configured")
        limit.setPrefix("max ")
        limit.setValue(config.ACTION_LIMIT or 0)
        limit.setToolTip("Actions per platform and run, for testing. 0: the quotas set in each tab")
        limit.valueChanged.connect(lambda value: setattr(config, "ACTION_LIMIT", value or None))
        self._status = dim_label("")
        for widget in (save, stats, setup, login_all, chat_all, self._dry_run, limit, self._stop):
            toolbar.addWidget(widget)
        toolbar.addStretch()
        toolbar.addWidget(self._status)
        layout.addLayout(toolbar)

        tabs = QTabWidget()
        tabs.addTab(self._build_routines_tab(), "Routines")
        for name, spec in PLATFORMS.items():
            tabs.addTab(self._build_platform_tab(spec), name.capitalize())
        layout.addWidget(tabs)
        return top

    def _build_routines_tab(self) -> QWidget:
        """Routines: named lists of actions, edited here and run with one click."""
        from ..engagement.routines import ACTIONS, action_platforms, describe_step, run_routine, validate_routine

        page = QWidget()
        layout = vbox(margins=SPACE_MD, parent=page)

        picker = QComboBox()
        picker.addItems(list(config.ROUTINES))
        new_button, delete_button = QPushButton("New"), QPushButton("Delete")
        run_button = QPushButton("Run routine")
        set_variant(run_button, "accent")
        run_button.setToolTip("Runs every step in order (Dry run / max / Stop in the toolbar apply)")
        self._action_buttons.append(run_button)
        top = hbox(QLabel("Routine"), picker, new_button, delete_button, None, run_button)
        layout.addLayout(top)

        steps_list = QListWidget()
        layout.addWidget(steps_list)
        problems = dim_label("")
        problems.setWordWrap(True)
        layout.addWidget(problems)

        # New step: action, its platforms, optional login
        action_box = QComboBox()
        action_box.addItems(list(ACTIONS))
        login_edit = QLineEdit()
        login_edit.setPlaceholderText("login (optional)")
        login_edit.setToolTip("A login name (Account dropdown of the platforms) used for this step only")
        add_step = QPushButton("Add step")
        step_row = hbox(QLabel("Step"), action_box)
        platforms_holder = {"box": ChecksCombo(tuple((p, p) for p in action_platforms(ACTIONS[0])), [])}
        step_row.addWidget(platforms_holder["box"])
        step_row.addWidget(login_edit)
        step_row.addWidget(add_step)
        layout.addLayout(step_row)

        remove_step, up, down = QPushButton("Remove step"), QPushButton("Up"), QPushButton("Down")
        layout.addLayout(hbox(remove_step, up, down, None))

        def steps() -> list:
            return config.ROUTINES.setdefault(picker.currentText(), []) if picker.currentText() else []

        def refresh(select_row: int = -1) -> None:
            steps_list.clear()
            current = steps()
            steps_list.addItems([f"{n}. {describe_step(s)}" for n, s in enumerate(current, 1)])
            if 0 <= select_row < steps_list.count():
                steps_list.setCurrentRow(select_row)
            issues = validate_routine(current) if picker.currentText() else []
            problems.setText("\n".join(issues) if issues else ("Ready" if current else "No step yet"))
            has_routine = bool(picker.currentText())
            for widget in (delete_button, run_button, add_step, remove_step, up, down):
                widget.setEnabled(has_routine)

        def on_action(action: str) -> None:
            new_box = ChecksCombo(tuple((p, p) for p in action_platforms(action)), [])
            step_row.replaceWidget(platforms_holder["box"], new_box)
            platforms_holder["box"].deleteLater()
            platforms_holder["box"] = new_box

        def on_new() -> None:
            name, ok = QInputDialog.getText(self, "New routine", "Routine name (e.g. Daily, After a live):")
            name = name.strip()
            if not ok or not name:
                return
            if name in config.ROUTINES:
                QMessageBox.warning(self, "Routine not created", f"A routine named {name!r} already exists")
                return
            config.ROUTINES[name] = []
            picker.addItem(name)
            picker.setCurrentText(name)
            self._dirty = True

        def on_delete() -> None:
            name = picker.currentText()
            if QMessageBox.question(self, "Delete routine", f"Delete the routine {name!r}?") != QMessageBox.StandardButton.Yes:
                return
            config.ROUTINES.pop(name, None)
            picker.removeItem(picker.currentIndex())
            self._dirty = True
            refresh()

        def on_add_step() -> None:
            platforms = platforms_holder["box"].checked_values()
            if not platforms:
                QMessageBox.information(self, "Step not added", "Tick at least one platform in the dropdown")
                return
            step = {"action": action_box.currentText(), "platforms": platforms}
            if login_edit.text().strip():
                step["login"] = login_edit.text().strip()
            steps().append(step)
            self._dirty = True
            refresh(len(steps()) - 1)

        def on_remove_step() -> None:
            row = steps_list.currentRow()
            if 0 <= row < len(steps()):
                del steps()[row]
                self._dirty = True
                refresh(min(row, len(steps()) - 1))

        def move(offset: int) -> None:
            row, current = steps_list.currentRow(), steps()
            target = row + offset
            if 0 <= row < len(current) and 0 <= target < len(current):
                current[row], current[target] = current[target], current[row]
                self._dirty = True
                refresh(target)

        def on_run() -> None:
            name = picker.currentText()
            current = [dict(step) for step in steps()]
            issues = validate_routine(current)
            if not current or issues:
                QMessageBox.warning(self, "Routine not run", "\n".join(issues) or "The routine has no step")
                return
            self._start_action(
                f"Routine {name}",
                lambda d, dry: run_routine(current, d, dry, approve=self._worker.approve),
            )

        picker.currentTextChanged.connect(lambda _name: refresh())
        action_box.currentTextChanged.connect(on_action)
        new_button.clicked.connect(on_new)
        delete_button.clicked.connect(on_delete)
        add_step.clicked.connect(on_add_step)
        remove_step.clicked.connect(on_remove_step)
        up.clicked.connect(lambda: move(-1))
        down.clicked.connect(lambda: move(1))
        run_button.clicked.connect(on_run)
        refresh()
        return page

    def _build_log_area(self) -> QWidget:
        area = QWidget()
        level = QComboBox()
        level.addItems(["DEBUG", "INFO", "WARNING", "ERROR"])
        level.setCurrentText("INFO")
        clear = QPushButton("Clear")
        header = hbox(HeaderLabel("Logs"), None, QLabel("Level"), level, clear)

        # Thread-safe: records from the worker threads are queued to the GUI thread
        self._log = LogView(max_lines=_LOG_MAX_LINES)
        vbox(header, self._log, margins=SPACE_MD, parent=area)
        clear.clicked.connect(self._log.clear)

        self._log_handler = LogViewHandler(self._log, level=logging.INFO)
        level.currentTextChanged.connect(lambda name: self._log_handler.setLevel(name))
        logging.getLogger().addHandler(self._log_handler)
        return area

    def _build_platform_tab(self, spec) -> QWidget:
        name = spec.name
        scroll = ScrollableFrame(padding=SPACE_MD)
        layout = scroll.get_layout()

        account = QGroupBox("Account")
        form = form_layout(parent=account)

        # Several logins per platform: the dropdown picks the one the actions use
        picker_row = QWidget()
        picker_layout = hbox(parent=picker_row)
        picker = QComboBox()
        picker.addItems(accounts.labels(name))
        picker.setCurrentText(accounts.active(name) or "")
        picker.setToolTip("The login the actions use on this platform. Its browser session is swapped in at the next run.")
        add_button = QPushButton("Add")
        add_button.setToolTip("A new login for this platform")
        remove_button = QPushButton("Remove")
        remove_button.setToolTip("Remove the selected login (not the last one)")
        for widget in (picker, add_button, remove_button):
            picker_layout.addWidget(widget)
        picker_layout.addStretch()
        add_form_row(form, "Login set", picker_row)

        account_edit = QLineEdit(config.OWN_ACCOUNTS.get(name, ""))
        account_edit.setPlaceholderText("@name, name or profile URL")
        account_edit.textChanged.connect(lambda text: self._set_own_account(name, text))
        add_form_row(form, "My account", account_edit)
        creds = credentials(name)
        login_edit = QLineEdit(creds["login"])
        login_edit.setPlaceholderText("email, phone or username used to log in")
        login_edit.textChanged.connect(lambda text: self._set_credential(name, "login", text.strip()))
        add_form_row(form, "Login", login_edit)
        password_edit = QLineEdit(creds["password"])
        password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        password_edit.setPlaceholderText("saved in plain text in the settings file")
        password_edit.textChanged.connect(lambda text: self._set_credential(name, "password", text))
        add_form_row(form, "Password", password_edit)

        def show_selected() -> None:
            """The selected login's fields, without counting it as an edit."""
            current = accounts.entry(name)
            for edit, field in ((account_edit, "own_account"), (login_edit, "login"), (password_edit, "password")):
                edit.blockSignals(True)
                edit.setText(current.get(field, ""))
                edit.blockSignals(False)

        def on_pick(label: str) -> None:
            if label and label != accounts.active(name):
                accounts.select(name, label)
                show_selected()
                self._dirty = True
                logger.info("[%s] Login %r selected: its session goes in at the next action", name, label)

        def on_add() -> None:
            label, ok = QInputDialog.getText(self, f"New {name} login", "Name of this login (e.g. artist, personal):")
            if not ok or not label.strip():
                return
            try:
                accounts.add(name, label)
            except ValueError as e:
                QMessageBox.warning(self, "Login not added", str(e))
                return
            picker.blockSignals(True)
            picker.addItem(label.strip())
            picker.setCurrentText(label.strip())
            picker.blockSignals(False)
            show_selected()
            self._dirty = True

        def on_remove() -> None:
            label = accounts.active(name)
            answer = QMessageBox.question(
                self, f"Remove {name} login", f"Remove the login {label!r} (its login / password / account)?"
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            try:
                accounts.remove(name, label)
            except ValueError as e:
                QMessageBox.warning(self, "Login not removed", str(e))
                return
            picker.blockSignals(True)
            picker.clear()
            picker.addItems(accounts.labels(name))
            picker.setCurrentText(accounts.active(name) or "")
            picker.blockSignals(False)
            show_selected()
            self._dirty = True

        picker.currentTextChanged.connect(on_pick)
        add_button.clicked.connect(on_add)
        remove_button.clicked.connect(on_remove)

        form.addRow(self._buttons(
            ("Log in", lambda: self._login(spec)),
            ("Log in by hand", lambda: self._login_by_hand(spec)),
        ))
        layout.addWidget(account)

        layout.addWidget(self._section(
            "Follow", "AUTO_FOLLOW", name, platform_settings(name),
            [f for f in FOLLOW_FIELDS if f.applies(spec)],
            ("Follow", lambda: self._start_action(f"Follow on {name}", lambda d, dry: auto_follow(d, name, dry))),
        ))
        if spec.unfollow:
            layout.addWidget(self._section(
                "Unfollow", "AUTO_UNFOLLOW", name, unfollow_settings(name), UNFOLLOW_FIELDS,
                ("Unfollow", lambda: self._unfollow(name, self._dry_run.isChecked())),
            ))
        if spec.like:
            layout.addWidget(self._section(
                "Like posts", "AUTO_LIKE", name, like_settings(name), [f for f in LIKE_FIELDS if f.applies(spec)],
                ("Like", lambda: self._start_action(f"Like on {name}", lambda d, dry: auto_like(d, name, dry))),
            ))
        if spec.chat:
            layout.addWidget(self._section(
                "My live chat", "AUTO_CHAT", name, chat_settings(name), CHAT_FIELDS,
                ("Start chat", lambda: self._chat([name])),
            ))
        if spec.comment_like:
            layout.addWidget(self._section(
                "Like comments", "AUTO_COMMENT_LIKE", name, comment_like_settings(name), [f for f in COMMENT_LIKE_FIELDS if f.applies(spec)],
                ("Like comments", lambda: self._start_action(
                    f"Like comments on {name}", lambda d, dry: auto_like_comments(d, name, dry))),
            ))
        if name in review_comment_platforms():
            layout.addWidget(self._section(
                "Comment posts (each one reviewed)", "AUTO_REVIEW_COMMENT", name,
                review_comment_settings(name), [f for f in REVIEW_COMMENT_FIELDS if f.applies(spec)],
                ("Review comments", lambda: self._start_action(
                    f"Review comments on {name}",
                    lambda d, dry: auto_review_comments(d, name, self._worker.approve, dry))),
            ))
        if spec.own_posts:
            layout.addWidget(self._section(
                "My posts", "AUTO_OWN_POSTS", name, own_posts_settings(name), OWN_POSTS_FIELDS,
                ("Like / comment my posts", lambda: self._start_action(
                    f"My posts on {name}", lambda d, dry: auto_own_posts(d, name, dry))),
            ))
        layout.addStretch()
        return scroll

    def _section(
        self, title, config_name, platform, current, fields, *buttons, extra: Optional[QWidget] = None
    ) -> QGroupBox:
        group = QGroupBox(title)
        form = form_layout(parent=group)
        for field in fields:
            editor = self._editor(config_name, platform, field, current.get(field.key))
            if isinstance(editor, LinesEdit):  # multi-line box: label on its first line
                label = QLabel(field.label)
                label.setContentsMargins(0, SPACE_XS, 0, 0)
                form.addRow(label, editor)
            else:
                add_form_row(form, field.label, editor)
        if extra is not None:
            form.addRow(extra)
        form.addRow(self._buttons(*buttons))
        return group

    def _editor(self, config_name: str, platform: str, field: Field, value) -> QWidget:
        def store(new_value):
            getattr(config, config_name).setdefault(platform, {})[field.key] = new_value
            self._dirty = True

        if field.kind in ("int", "float"):
            if not isinstance(value, Humanized):
                value = Humanized(value, value, 0)
            editor = HumanizedEdit(value, integer=field.kind == "int")
            editor.changed.connect(store)
        elif field.kind == "lines":
            editor = LinesEdit(list(value or ()))
            editor.changed.connect(store)
        elif field.kind == "choices":
            editor = ChecksCombo(field.choices(PLATFORMS[platform]), list(value or ()))
            editor.changed.connect(store)
        elif field.kind == "bool":
            editor = QCheckBox()
            editor.setChecked(bool(value))
            editor.toggled.connect(store)
        else:
            editor = QLineEdit(value or "")
            editor.textChanged.connect(lambda text: store(text.strip()))
        return editor

    def _buttons(self, *buttons) -> QWidget:
        row = QWidget()
        layout = hbox(parent=row)
        for label, callback in buttons:
            button = QPushButton(label)
            button.clicked.connect(callback)
            layout.addWidget(button)
            self._action_buttons.append(button)
        layout.addStretch()
        return row

    # ----- settings -----

    def _set_own_account(self, platform: str, text: str) -> None:
        accounts.update(platform, "own_account", text.strip())  # the selected login's
        self._dirty = True

    def _set_credential(self, platform: str, key: str, value: str) -> None:
        accounts.update(platform, key, value)  # the selected login's
        self._dirty = True

    def _save(self) -> bool:
        try:
            save_user_settings(config.USER_SETTINGS_PATH, vars(config))
        except OSError as e:
            QMessageBox.critical(self, "Save failed", str(e))
            return False
        self._dirty = False
        logger.info("Settings saved to %s", config.USER_SETTINGS_PATH)
        return True

    def _show_setup(self) -> None:
        """Settings as edited now (saved or not): what each action still needs."""
        from ..engagement.setup_check import check_setup, format_setup

        box = QMessageBox(self)
        box.setWindowTitle("Setup")
        box.setText("ok: ready   !: to check   --: missing")
        box.setDetailedText(format_setup(check_setup()))
        box.setInformativeText(format_setup(check_setup()).splitlines()[-1])
        box.exec()

    def _show_stats(self) -> None:
        with FollowedStore(config.AUTO_FOLLOW_DB_PATH) as store:
            stats = store.stats()
        if not stats:
            logger.info("Stats: nothing handled yet")
        for key, counts in sorted(stats.items()):
            logger.info("Stats %-22s %s", key, ", ".join(f"{s}: {n}" for s, n in sorted(counts.items())))

    # ----- actions -----

    def _start(self, title: str, action: Callable, automated: bool = True, count_checks: bool = True) -> None:
        """Runs `action(driver)` in the automation browser (left open afterwards); closing its window ends it."""
        if self._worker is not None:
            return
        self._worker = ActionWorker(title, action, automated, count_checks)
        self._worker.captcha.connect(self._on_captcha)
        self._worker.captcha_cleared.connect(self._close_captcha_box)
        self._worker.blocked.connect(lambda title, what: self._on_bot_blocked([(title, what)]))
        self._worker.review.connect(self._on_review)
        self._worker.finished.connect(self._on_finished)
        self._set_running(True, title)
        self._worker.start()

    def _start_action(self, title: str, action: Callable) -> None:
        """`action(driver, dry_run)`, with the toolbar's "Dry run" switch read now."""
        dry_run = self._dry_run.isChecked()
        self._start(title + (" (dry run)" if dry_run else ""), lambda driver: action(driver, dry_run))

    def _login(self, spec) -> None:
        """Automatic login when credentials are set; otherwise, or if blocked, by hand."""

        def action(driver):
            if not all(credentials(spec.name).values()):
                spec.open_tab(driver)
                driver.get(spec.login_url)
            else:
                try:
                    if auto_login(driver, spec.name):
                        return "logged in"
                except BadCredentials as e:
                    logger.error("%s", e)
                    self.credentials_refused.emit([(e.platform, e.message)])
                except BotBlocked as e:
                    # The automated window stays blocked: nothing to finish in it
                    logger.error("%s", e)
                    self.bot_blocked.emit([(e.platform, e.message)])
                    return "blocked by bot protection, use \"Log in by hand\""
            # Blocked or refused automatic login: the page is left as is, to be finished by hand
            logger.info("Log in to %s in the browser, then press Stop (the browser stays open)", spec.name)
            cancellable_sleep(24 * 3600)

        self._start(f"Log in to {spec.name}", action, count_checks=False)

    def _login_by_hand(self, spec) -> None:
        """A plain browser window (not automated) on the login page, for sites refusing automation."""

        def action(_driver):
            window = open_profile_browser(spec.login_url)
            logger.info("Log in to %s in the browser window, then close it (the session is kept)", spec.name)
            try:
                while window.poll() is None:
                    cancellable_sleep(1)
            except Cancelled:
                try:
                    window.terminate()
                except OSError:  # confined snap process
                    logger.warning("Couldn't close the %s window: close it yourself", spec.name)
                raise
            return _report_session(spec.name)

        self._start(f"Log in by hand to {spec.name}", action, automated=False)

    def _login_all(self) -> None:
        platforms = login_platforms(configured_only=True)
        if not platforms:
            QMessageBox.information(self, "Log in", "Set a login and a password on a platform first.")
            return

        def action(driver):
            failed, refused, bot_blocked = [], [], []
            for platform in platforms:
                try:
                    if not auto_login(driver, platform):
                        failed.append(platform)
                except BadCredentials as e:
                    logger.error("%s", e)
                    refused.append((e.platform, e.message))
                except BotBlocked as e:
                    logger.error("%s", e)
                    bot_blocked.append((e.platform, e.message))
                except HoldTimeout as e:
                    logger.error("[%s] %s", platform, e)
                    failed.append(platform)
            if refused:
                self.credentials_refused.emit(refused)
            if bot_blocked:
                self.bot_blocked.emit(bot_blocked)
            problems = [f"blocked: {', '.join(failed)}"] if failed else []
            problems += [f"wrong credentials: {', '.join(p for p, _ in refused)}"] if refused else []
            problems += [f"bot protection: {', '.join(p for p, _ in bot_blocked)}"] if bot_blocked else []
            return "; ".join(problems) or f"logged in to {len(platforms)} platform(s)"

        self._start("Log in to all configured", action, count_checks=False)

    def _unfollow(self, platform: str, dry_run: bool) -> None:
        try:
            keep = keep_list(platform)
        except ValueError as e:
            QMessageBox.critical(self, "Invalid keep list", str(e))
            return
        if not dry_run:
            text = f"Unfollow every account on {platform} except {len(keep)} kept account(s)?"
            if not keep:
                text += "\n\nThe keep list is EMPTY: every account will be unfollowed."
            if platform == "facebook":
                text += "\n\nOn Facebook this REMOVES FRIENDS."
            answer = QMessageBox.warning(
                self, "Confirm unfollow", text,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        title = f"Unfollow on {platform}" + (" (dry run)" if dry_run else "")
        self._start(title, lambda d: auto_unfollow(d, platform, dry_run))

    def _chat(self, platforms: List[str]) -> None:
        try:
            check_chat_settings(platforms)
        except ValueError as e:
            QMessageBox.critical(self, "Chat not configured", str(e))
            return
        self._start_action(f"Chat on {', '.join(platforms)}", lambda d, dry: auto_chat(d, platforms, dry))

    def _chat_all(self) -> None:
        platforms = chat_platforms(configured_only=True)
        if not platforms:
            QMessageBox.information(self, "Chat", "Set your account (or a chat URL) on a chat platform first.")
            return
        self._chat(platforms)

    def _request_stop(self) -> None:
        if self._worker is not None:
            logger.info("Stopping… (at the next pause)")
            request_cancel()

    def _on_finished(self) -> None:
        self._worker = None
        self._set_running(False)
        self._close_captcha_box()

    def _on_credentials_refused(self, refused: list) -> None:
        lines = "\n\n".join(f"{platform.capitalize()}: \"{message}\"" for platform, message in refused)
        box = QMessageBox(
            QMessageBox.Icon.Warning,
            "Login refused",
            f"These platforms refused the login or the password:\n\n{lines}\n\n"
            "Fix them in the platform tab (Login / Password) and log in again.",
            parent=self,
        )
        box.setModal(False)
        box.show()

    def _on_bot_blocked(self, blocked: list) -> None:
        lines = "\n\n".join(f"{platform.capitalize()}: \"{message}\"" for platform, message in blocked)
        box = QMessageBox(
            QMessageBox.Icon.Warning,
            "Blocked by bot protection",
            f"These sites refused the automated browser:\n\n{lines}\n\n"
            "Retrying only makes the block last longer. Use \"Log in by hand\" in the platform tab: "
            "it opens a normal browser window on the same profile; log in, close it, and the "
            "session is kept for the automated actions.",
            parent=self,
        )
        box.setModal(False)
        box.show()

    def _on_review(self, item) -> None:
        """A comment to approve: post it as is, edit it, or skip (Cancel / empty)."""
        text, ok = QInputDialog.getMultiLineText(
            self,
            f"Comment on {item.platform}?",
            f"{item.title or item.post_id}\n{item.url}\n\n"
            "OK posts this text (edit it first if you like). Empty or Cancel: skip this post.\n"
            "Stop (toolbar) ends the review.",
            item.draft,
        )
        if self._worker is not None:
            self._worker.answer_review(text.strip() if ok else "")

    def _on_captcha(self, what: str) -> None:
        """Only reached once the automatic attempt (click on "I'm not a robot") couldn't clear it."""
        self._close_captcha_box()
        QApplication.alert(self)  # flashes the taskbar entry
        box = QMessageBox(
            QMessageBox.Icon.Warning,
            "Action needed in the browser",
            f"{what}.\n\nIt couldn't be solved automatically. The action is paused: solve it in the "
            "browser window, it goes on by itself afterwards (and this message closes).",
            parent=self,
        )
        box.setModal(False)
        box.show()
        self._captcha_box = box

    def _close_captcha_box(self) -> None:
        """Solved (or the action ended): the request for help is no longer true."""
        if self._captcha_box is not None:
            self._captcha_box.close()
            self._captcha_box = None

    def _set_running(self, running: bool, title: str = "") -> None:
        for button in self._action_buttons:
            button.setEnabled(not running)
        self._stop.setEnabled(running)
        self._status.setText(f"Running: {title}" if running else "Idle")

    # ----- closing -----

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._dirty:
            answer = QMessageBox.question(
                self, "Unsaved settings", "Save the settings before quitting?",
                QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            )
            if answer == QMessageBox.StandardButton.Cancel or (
                answer == QMessageBox.StandardButton.Save and not self._save()
            ):
                event.ignore()
                return
        if self._worker is not None:
            request_cancel()
            self._worker.wait(30_000)
        logging.getLogger().removeHandler(self._log_handler)
        event.accept()


def run_gui() -> int:
    app = qt_app()  # themed by qt_ui_kit
    window = ControlPanel()
    window.show()
    code = app.exec()
    # Destroy the window before the interpreter exits: with qt_ui_kit's app-wide event
    # filter, PyQt keeps stale wrappers of Qt-internal objects of the combo boxes in the
    # scrolling tabs, and its exit cleanup would then crash (segfault) on them
    sip.delete(window)
    return code
