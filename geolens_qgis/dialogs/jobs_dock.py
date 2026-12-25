"""GeoLens Jobs: this session's publishes and the server jobs they started."""

from __future__ import annotations

import html
import shutil
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable

from qgis.core import Qgis, QgsApplication, QgsMessageLog, QgsTask
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QObject, Qt, QTimer, pyqtSignal, pyqtSlot
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QDockWidget,
    QHBoxLayout,
    QHeaderView,
    QPlainTextEdit,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..client import GeoLensError
from ..i18n import tr
from ..publish import run as publish_run
from .result_card import Card, ResultCard

LOG_TAG = "GeoLens"
# How often jobs still running on the server are asked about once their
# publish has stopped following them.
POLL_MS = 5000

RUNNING = "running"
FINISHED = "finished"
FAILED = "failed"
CANCELLED = "cancelled"


@dataclass
class Run:
    """One publish in the Jobs dock."""

    title: str
    server: str
    client: Any
    task: Any = None
    server_url: str = ""
    # The publish's `Record`, which knows whether its project is still open.
    record: Any = None
    # The map id and the manifest keys the publish writes.
    keys: frozenset = frozenset()
    status: str = RUNNING
    progress: float = 0.0
    jobs: dict[str, publish_run.JobState] = field(default_factory=dict)
    outcome: Any = None
    card: Card | None = None
    messages: list = field(default_factory=list)
    # Consecutive failed status requests since its publish ended.
    poll_failures: int = 0


def status_text(status: str) -> str:
    return {
        RUNNING: tr("running"),
        FINISHED: tr("finished"),
        FAILED: tr("failed"),
        CANCELLED: tr("cancelled"),
        "pending": tr("queued"),
        "complete": tr("complete"),
        "fanned_out": tr("split into several datasets"),
        "not_found": tr("not found"),
        "held": tr("held for review"),
    }.get(status, status)


def _retention_note(job: publish_run.JobState) -> str:
    if not job.retention_paused:
        return ""
    return publish_run.retention_text(job.name, job.retention_paused)


class _Watcher(QObject):
    """Receives a run's job snapshots on the GUI thread."""

    def __init__(self, dock, run):
        super().__init__(dock)
        self._dock = dock
        self._run = run

    @pyqtSlot(object)
    def jobs(self, snapshot):
        self._dock._jobs_changed(self._run, snapshot)

    @pyqtSlot(float)
    def progress(self, value):
        self._run.progress = value
        self._dock._refresh()


class JobsDock(QDockWidget):
    """Lists publishes with their jobs: Cancel, Retry, View messages, View result.

    `run_finished` carries the `Run` once its publish task has ended and its
    keys are written.
    """

    run_finished = pyqtSignal(object)

    def __init__(self, iface, parent=None):
        super().__init__(tr("GeoLens Jobs"), parent or iface.mainWindow())
        self.setObjectName("GeoLensJobsDock")
        self.iface = iface
        self.runs: list[Run] = []
        self._watchers: dict[int, _Watcher] = {}
        # Tasks the dock started, kept alive until they end.
        self._keep: dict[int, QgsTask] = {}
        # The clients, by id, with a status request in flight.
        self._polling: set[int] = set()
        # Jobs with a Cancel or Retry request in flight.
        self._sending: set[str] = set()
        widget = QWidget()
        layout = QVBoxLayout(widget)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels([tr("Item"), tr("Status"), tr("Progress")])
        self.tree.setAccessibleName(tr("GeoLens jobs"))
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = self.tree.header()
        # Item and Status share the width, so a long status can't push the
        # dataset's name out of a narrow dock.
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.tree, 1)
        buttons = QHBoxLayout()
        self.cancel_button = QPushButton(tr("&Cancel"))
        self.retry_button = QPushButton(tr("&Retry"))
        self.messages_button = QPushButton(tr("View &messages"))
        self.result_button = QPushButton(tr("View r&esult"))
        for button, handler in (
            (self.cancel_button, self.cancel_selected),
            (self.retry_button, self.retry_selected),
            (self.messages_button, self.show_messages),
            (self.result_button, self.show_result),
        ):
            button.setAccessibleName(button.text().replace("&", ""))
            button.clicked.connect(lambda *_, h=handler: h())
            buttons.addWidget(button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        self.setWidget(widget)
        self.tree.itemSelectionChanged.connect(self._update_buttons)
        self.timer = QTimer(self)
        self.timer.setInterval(POLL_MS)
        self.timer.timeout.connect(self.poll)
        self._update_buttons()

    # Runs

    def add_run(
        self,
        run: Run,
        task: publish_run.PublishTask,
        on_finished: Callable[[Run], None],
    ) -> None:
        """Follow `task`; `on_finished(run)` writes its keys once it ends."""
        run.task = task
        self.runs.insert(0, run)
        watcher = _Watcher(self, run)
        self._watchers[id(run)] = watcher
        task.jobs_changed.connect(watcher.jobs)
        task.progressChanged.connect(watcher.progress)

        def ended(*_):
            self._watchers.pop(id(run), None)
            run.task = None
            outcome = task.outcome
            run.outcome = outcome
            if task.isCanceled() and outcome.error is None:
                outcome.cancelled = True
            if task.folder is not None:
                # A task cancelled before it ran never removed its export.
                shutil.rmtree(task.folder, ignore_errors=True)
            if outcome.cancelled:
                run.status = CANCELLED
            elif outcome.error is not None:
                run.status = FAILED
            else:
                run.status = FINISHED
            run.progress = 100.0
            for job in task.publish.snapshot():
                run.jobs[job.job_id] = job
            try:
                on_finished(run)
            except Exception as error:  # broad: a slot must not raise into Qt
                QgsMessageLog.logMessage(
                    "".join(traceback.format_exception(error)),
                    LOG_TAG,
                    Qgis.MessageLevel.Critical,
                )
            if sip.isdeleted(self):
                # The plugin unloaded while the publish ran; its keys are written.
                return
            self._refresh()
            self._start_polling()
            self.run_finished.emit(run)

        task.taskCompleted.connect(ended)
        task.taskTerminated.connect(ended)
        self._refresh()

    def _jobs_changed(self, run, snapshot):
        for job in snapshot:
            run.jobs[job.job_id] = job
        self._refresh()

    # Tree

    def _refresh(self):
        selected = self._selection()
        self.tree.clear()
        for run in self.runs:
            top = QTreeWidgetItem(
                [
                    tr("{title} ({server})").format(title=run.title, server=run.server),
                    status_text(run.status),
                    f"{int(run.progress)} %" if run.status == RUNNING else "",
                ]
            )
            top.setData(0, Qt.ItemDataRole.UserRole, (id(run), ""))
            self.tree.addTopLevelItem(top)
            for job in run.jobs.values():
                status = "held" if job.held else job.status
                progress = (
                    f"{int(job.progress * 100)} %"
                    if isinstance(job.progress, (int, float)) and not job.ended
                    else ""
                )
                text = status_text(status)
                if job.retention_paused:
                    text = tr("{status}, row retention paused").format(status=text)
                child = QTreeWidgetItem([job.name, text, progress])
                child.setToolTip(0, job.job_id)
                # A narrow dock cuts the status off, and a layer name is never markup.
                child.setToolTip(
                    1,
                    "".join(
                        f"<p>{html.escape(line)}</p>"
                        for line in (text, _retention_note(job))
                        if line
                    ),
                )
                child.setData(0, Qt.ItemDataRole.UserRole, (id(run), job.job_id))
                top.addChild(child)
                if selected == (id(run), job.job_id):
                    self.tree.setCurrentItem(child)
            top.setExpanded(True)
            if selected == (id(run), ""):
                self.tree.setCurrentItem(top)
        self._update_buttons()

    def _selection(self):
        item = self.tree.currentItem()
        return item.data(0, Qt.ItemDataRole.UserRole) if item is not None else None

    def selected(self) -> tuple[Run | None, publish_run.JobState | None]:
        found = self._selection()
        if not found:
            return None, None
        run_id, job_id = found
        run = next((r for r in self.runs if id(r) == run_id), None)
        if run is None:
            return None, None
        return run, run.jobs.get(job_id) if job_id else None

    def select(self, run: Run, job_id: str = "") -> None:
        for row in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(row)
            if top.data(0, Qt.ItemDataRole.UserRole) != (id(run), ""):
                continue
            if not job_id:
                self.tree.setCurrentItem(top)
            for index in range(top.childCount()):
                child = top.child(index)
                if child.data(0, Qt.ItemDataRole.UserRole) == (id(run), job_id):
                    self.tree.setCurrentItem(child)

    def _update_buttons(self):
        run, job = self.selected()
        if job is not None:
            idle = job.job_id not in self._sending
            self.cancel_button.setEnabled(idle and not job.ended)
            self.retry_button.setEnabled(
                idle and job.status == "failed" and job.can_retry
            )
        else:
            self.cancel_button.setEnabled(run is not None and run.task is not None)
            self.retry_button.setEnabled(False)
        self.messages_button.setEnabled(run is not None)
        self.result_button.setEnabled(run is not None and run.card is not None)

    # Actions

    def cancel_selected(self):
        run, job = self.selected()
        if run is None:
            return
        if job is None:
            if run.task is not None:
                run.task.cancel()
            return
        self._send(run, job, "cancel")

    def retry_selected(self):
        run, job = self.selected()
        if run is not None and job is not None:
            self._send(run, job, "retry")

    def _send(self, run, job, action):
        client = run.client
        job_id = job.job_id
        if job_id in self._sending:
            return
        self._sending.add(job_id)
        self._update_buttons()

        def work():
            if action == "cancel":
                client.cancel_job(job_id)
                return job_id
            return client.retry_job(job_id)

        def finished(exception, value=None):
            if sip.isdeleted(self):
                return
            self._sending.discard(job_id)
            if exception is not None:
                text = str(exception) if isinstance(exception, GeoLensError) else ""
                template = (
                    tr("Couldn't cancel the job for {job}: {error}")
                    if action == "cancel"
                    else tr("Couldn't retry the job for {job}: {error}")
                )
                run.messages.append(
                    template.format(job=job.name, error=text or repr(exception))
                )
                self._refresh()
                return
            if action == "cancel":
                job.status = "cancelled"
            else:
                followed = value[0]
                if followed != job_id:
                    run.jobs.pop(job_id, None)
                    job.job_id = followed
                    run.jobs[followed] = job
                job.status = "pending"
                job.error = ""
                job.can_retry = False
                run.messages.append(
                    tr(
                        "{job} is queued again. Publish again once it finishes "
                        "to update the map."
                    ).format(job=job.name)
                )
            self._refresh()
            self._start_polling()

        task = QgsTask.fromFunction(
            tr("Update a GeoLens job"),
            lambda _task: (work(),),
            on_finished=finished,
            flags=QgsTask.Flag.Silent,
        )
        # Kept until it ends, or the task manager's only reference is lost.
        self._keep[id(task)] = task
        task.taskCompleted.connect(lambda: self._keep.pop(id(task), None))
        task.taskTerminated.connect(lambda: self._keep.pop(id(task), None))
        QgsApplication.taskManager().addTask(task)

    def _start_polling(self):
        for run in self.runs:
            run.poll_failures = 0
        if self._unwatched_open_jobs() and not self.timer.isActive():
            self.timer.start()

    def _unwatched_open_jobs(self):
        return [
            (run, job)
            for run in self.runs
            if run.task is None and run.poll_failures < publish_run.MAX_POLL_FAILURES
            for job in run.jobs.values()
            if not job.ended
        ]

    def poll(self):
        """Ask the servers about jobs no running publish follows."""
        open_jobs = self._unwatched_open_jobs()
        if not open_jobs:
            self.timer.stop()
            return
        by_client: dict[int, list] = {}
        for run, job in open_jobs:
            by_client.setdefault(id(run.client), []).append((run, job))
        for key, jobs in by_client.items():
            if key not in self._polling:
                self._poll_client(key, jobs)

    def _poll_client(self, key, open_jobs):
        """Ask one connection about its jobs, so its failure or a slow answer
        holds up no other connection."""
        client = open_jobs[0][0].client
        job_ids = [job.job_id for _run, job in open_jobs]

        def work():
            return {str(e.get("id")): e for e in client.job_statuses(job_ids)}

        def finished(exception, value=None):
            if sip.isdeleted(self):
                return
            self._polling.discard(key)
            runs = {id(run): run for run, _job in open_jobs}.values()
            if exception is not None:
                for run in runs:
                    run.poll_failures += 1
                    if run.poll_failures == publish_run.MAX_POLL_FAILURES:
                        run.messages.append(
                            tr(
                                "GeoLens didn't answer, so the Jobs panel stopped "
                                "checking these jobs. See them in GeoLens."
                            )
                        )
            else:
                for run in runs:
                    run.poll_failures = 0
                entries = value[0]
                for _run, job in open_jobs:
                    entry = entries.get(job.job_id)
                    if entry:
                        job.status = str(entry.get("status") or job.status)
                        job.progress = entry.get("progress")
                        job.error = str(entry.get("error_code") or "")
                        job.can_retry = entry.get("can_retry") is True
                        job.retention_paused = publish_run.paused_column(entry)
                self._refresh()
            if not self._unwatched_open_jobs():
                self.timer.stop()

        self._polling.add(key)
        task = QgsTask.fromFunction(
            tr("Check GeoLens jobs"),
            lambda _task: (work(),),
            on_finished=finished,
            flags=QgsTask.Flag.Silent,
        )
        self._keep[id(task)] = task
        task.taskCompleted.connect(lambda: self._keep.pop(id(task), None))
        task.taskTerminated.connect(lambda: self._keep.pop(id(task), None))
        QgsApplication.taskManager().addTask(task)

    def messages_text(self, run: Run, job=None) -> str:
        if job is not None:
            lines = [f"{job.name}: {status_text('held' if job.held else job.status)}"]
            if job.error:
                lines.append(job.error)
            lines += job.review_reasons
            lines.append(_retention_note(job))
            return "\n".join(line for line in lines if line)
        lines = []
        for message in run.messages:
            lines.append(message if isinstance(message, str) else "")
        outcome = run.outcome
        if outcome is not None:
            for message in outcome.messages:
                where = f" [{message.layer}]" if message.layer else ""
                lines.append(f"{message.code}{where}: {message.message}")
            for dataset in outcome.datasets:
                if dataset.reason:
                    lines.append(f"{dataset.name}: {dataset.reason}")
        lines += [_retention_note(job) for job in run.jobs.values()]
        if outcome is not None:
            if outcome.map_waiting:
                lines.append(outcome.map_waiting)
            if outcome.error is not None:
                lines.append(str(outcome.error))
        return "\n".join(line for line in lines if line) or tr("No messages.")

    def show_messages(self):
        run, job = self.selected()
        if run is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("GeoLens job messages"))
        layout = QVBoxLayout(dialog)
        text = QPlainTextEdit(self.messages_text(run, job))
        text.setReadOnly(True)
        text.setAccessibleName(tr("Messages"))
        layout.addWidget(text)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        box.rejected.connect(dialog.reject)
        layout.addWidget(box)
        dialog.resize(520, 320)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.show()
        return dialog

    def show_result(self):
        run, _job = self.selected()
        if run is None or run.card is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("Shared to GeoLens"))
        layout = QVBoxLayout(dialog)
        layout.addWidget(ResultCard(run.card))
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        box.rejected.connect(dialog.reject)
        layout.addWidget(box)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.show()
        return dialog

    def cleanup(self):
        self.timer.stop()
        for run in self.runs:
            if run.task is not None:
                run.task.cancel()
