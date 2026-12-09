"""Dialogo 'Preparar miniaturas desta pasta' — pre-aquecimento cancelavel do cache proprio."""

from __future__ import annotations

import os
from html import escape
from PyQt6.QtCore import QThread, QTimer
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from src.services.thumbnail_prewarm import (
    FolderLinkValidationWorker,
    FolderThumbnailPrewarmWorker,
)
from src.services.thumbnail_service import (
    THUMBNAIL_MODE_AUTO,
    THUMBNAIL_MODE_CLOUD_ONLY,
    THUMBNAIL_MODE_LOCAL_ONLY,
    THUMBNAIL_MODE_PREFER_CLOUD,
    normalize_thumbnail_mode,
)
from src.utils.config_manager import ConfigManager


class ThumbnailPrewarmDialog(QDialog):
    def __init__(
        self,
        folder_path: str,
        *,
        parent=None,
        db_name: str | None = None,
        thumbnail_service=None,
        drive_service=None,
    ):
        super().__init__(parent)
        self.folder_path = os.path.normpath(folder_path)
        self.db_name = db_name
        self.thumbnail_service = thumbnail_service
        self.drive_service = drive_service
        self.config_mgr = ConfigManager()

        self._thread: QThread | None = None
        self._worker: FolderThumbnailPrewarmWorker | FolderLinkValidationWorker | None = None
        self._running = False
        self._close_after_cancel = False
        self._maintenance_owner = None

        folder_name = os.path.basename(self.folder_path) or self.folder_path
        self.setWindowTitle(f'Preparar miniaturas — {folder_name}')
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        intro = QLabel(
            'Abastece apenas o <b>cache próprio do VoxImago</b> (independente do Windows). '
            'Miniaturas já salvas são preservadas e arquivos somente-online buscam a prévia '
            'pronta do Google Drive sem baixar os originais.'
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        self.path_label = QLabel(self.folder_path)
        self.path_label.setWordWrap(True)
        form.addRow('Pasta:', self.path_label)

        self.mode_combo = QComboBox()
        self.mode_combo.addItem(
            'Automático (local se residente confirmado · nuvem se somente-online)',
            THUMBNAIL_MODE_AUTO,
        )
        self.mode_combo.addItem(
            'Somente miniaturas da nuvem (nunca abre originais — ideal p/ Google Drive Desktop)',
            THUMBNAIL_MODE_CLOUD_ONLY,
        )
        self.mode_combo.addItem(
            'Preferir nuvem (recorre ao local apenas se residente confirmado)',
            THUMBNAIL_MODE_PREFER_CLOUD,
        )
        self.mode_combo.addItem(
            'Somente geração local (pular somente-online)',
            THUMBNAIL_MODE_LOCAL_ONLY,
        )
        current_mode = normalize_thumbnail_mode(self.config_mgr.get('thumbnail_mode', THUMBNAIL_MODE_AUTO))
        idx = self.mode_combo.findData(current_mode)
        if idx >= 0:
            self.mode_combo.setCurrentIndex(idx)
        form.addRow('Origem das miniaturas:', self.mode_combo)
        layout.addLayout(form)

        # Subpastas opcionais, DESMARCADAS inicialmente (conforme recomendacao da auditoria).
        self.subfolders_cb = QCheckBox('Incluir subpastas')
        self.subfolders_cb.setChecked(False)
        layout.addWidget(self.subfolders_cb)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        self.status_label = QLabel('Pronto para preparar as miniaturas ausentes desta pasta.')
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.counters_label = QLabel(self._format_counters({}))
        self.counters_label.setWordWrap(True)
        self.counters_label.setStyleSheet(
            'background-color: #252525; color: #EAEAEA; border: 1px solid #444; '
            'border-radius: 4px; padding: 8px;'
        )
        layout.addWidget(self.counters_label)

        buttons = QHBoxLayout()
        self.start_btn = QPushButton('⚡ Iniciar preparação')
        self.validate_btn = QPushButton('🔧 Reparar catálogo e vínculos')
        self.validate_btn.setToolTip(
            'Cria backup, inclui no catálogo os itens ausentes da pasta e valida vínculos '
            'por nome, tamanho e hierarquia no Drive. Não baixa originais, não muda a nuvem '
            'e mantém ambiguidades bloqueadas.'
        )
        self.validate_btn.setEnabled(bool(self.drive_service and self.db_name))
        self.cancel_btn = QPushButton('Cancelar')
        self.cancel_btn.setEnabled(False)
        self.close_btn = QPushButton('Fechar')

        self.start_btn.clicked.connect(self._start)
        self.validate_btn.clicked.connect(self._start_link_validation)
        self.cancel_btn.clicked.connect(self._cancel)
        self.close_btn.clicked.connect(self.accept)

        buttons.addWidget(self.start_btn)
        buttons.addWidget(self.validate_btn)
        buttons.addWidget(self.cancel_btn)
        buttons.addStretch()
        buttons.addWidget(self.close_btn)
        layout.addLayout(buttons)

    @staticmethod
    def _format_counters(stats: dict) -> str:
        total = int(stats.get('total', 0) or 0)
        done = int(stats.get('done', 0) or 0)
        cached = int(stats.get('cached', 0) or 0)
        local_gen = int(stats.get('generated_local', 0) or 0)
        cloud_dl = int(stats.get('downloaded_cloud', 0) or 0)
        unvalidated = int(stats.get('blocked_unvalidated_link', 0) or 0)
        missing_link = int(stats.get('blocked_missing_drive_link', 0) or 0)
        no_thumb = int(stats.get('blocked_no_cloud_thumbnail', 0) or 0)
        auth_net = int(stats.get('blocked_auth_or_network', 0) or 0)
        other_online = int(stats.get('blocked_other_online_only', 0) or 0)
        failed_other = int(stats.get('failed_other', stats.get('failed', 0)) or 0)
        lines = [
            f'<b>Progresso:</b> {done:,} / {total:,}',
            f'• Já existentes no cache: <b>{cached:,}</b>',
            f'• Geradas localmente: <b>{local_gen:,}</b>',
            f'• Baixadas da nuvem (Drive): <b>{cloud_dl:,}</b>',
            f'• Bloqueadas — vínculo ainda não validado: <b>{unvalidated:,}</b>',
            f'• Sem vínculo com o Drive: <b>{missing_link:,}</b>',
            f'• Drive sem miniatura disponível: <b>{no_thumb:,}</b>',
            f'• Falha de autenticação ou rede: <b>{auth_net:,}</b>',
        ]
        if other_online > 0:
            lines.append(f'• Puladas (somente online / modo local): <b>{other_online:,}</b>')
        lines.append(f'• Outras falhas: <b>{failed_other:,}</b>')
        return '<br>'.join(lines)

    def _set_running_ui(self, running: bool) -> None:
        self._running = running
        self.start_btn.setEnabled(not running)
        self.validate_btn.setEnabled((not running) and bool(self.drive_service and self.db_name))
        self.mode_combo.setEnabled(not running)
        self.subfolders_cb.setEnabled(not running)
        self.cancel_btn.setEnabled(running)
        self.close_btn.setEnabled(not running)

    def _start(self) -> None:
        if self._running:
            return
        self._close_after_cancel = False
        self._set_running_ui(True)
        self.progress_bar.setRange(0, 0)
        self.status_label.setText('Iniciando preparação...')
        self.counters_label.setText(self._format_counters({}))

        mode = self.mode_combo.currentData() or THUMBNAIL_MODE_AUTO
        drive_id = None
        try:
            drive_id = self.config_mgr.get_current_drive_id()
        except Exception:
            drive_id = None

        self._thread = QThread(self)
        self._worker = FolderThumbnailPrewarmWorker(
            self.folder_path,
            db_name=self.db_name,
            thumbnail_service=self.thumbnail_service,
            service=self.drive_service,
            drive_id=drive_id,
            mode=mode,
            include_subfolders=self.subfolders_cb.isChecked(),
        )
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(self._on_finished)
        self._worker.failed.connect(self._on_failed)
        self._thread.start()

    def _start_link_validation(self) -> None:
        if self._running or not self.drive_service or not self.db_name:
            return
        scan_roots = []
        try:
            scan_roots = list(self.config_mgr.get_resolved_scan_paths(persist=False) or [])
        except Exception:
            scan_roots = []
        if not scan_roots:
            QMessageBox.warning(
                self,
                'Pasta raiz não configurada',
                'Não foi possível identificar a pasta raiz local configurada para validar a hierarquia dos vínculos.',
            )
            return

        drive_id = None
        try:
            drive_id = self.config_mgr.get_current_drive_id()
        except Exception:
            drive_id = None

        answer = QMessageBox.question(
            self, 'Reparar catálogo desta pasta?',
            f'Pasta: {self.folder_path}\n'
            f'Incluir subpastas: {"Sim" if self.subfolders_cb.isChecked() else "Não"}\n\n'
            'Será criado um backup local do banco. O reparo inclui entradas ausentes e '
            'preenche apenas vínculos comprovados por metadados consultados ao vivo no Drive.\n'
            'Não exclui registros, não altera arquivos na nuvem e não baixa originais. '
            'Miniaturas e rotações existentes são preservadas.\n\n'
            'As etapas são separadas: se cancelar depois da indexação, as entradas já '
            'incluídas permanecem. A validação não confirmada é revertida. Continuar?',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        owner = self.parentWidget()
        if owner is not None and hasattr(owner, 'begin_maintenance_operation'):
            if not owner.begin_maintenance_operation():
                return
            self._maintenance_owner = owner

        try:
            self._launch_link_validation_worker(scan_roots, drive_id)
        except Exception as exc:
            self._on_failed(str(exc))

    def _launch_link_validation_worker(self, scan_roots, drive_id):
        self._close_after_cancel = False
        self._set_running_ui(True)
        self.progress_bar.setRange(0, 0)
        self.status_label.setText('Preparando backup e reparo desta pasta (sem baixar originais)...')

        api_lk = getattr(self.thumbnail_service, '_api_lock', None)
        self._thread = QThread(self)
        self._worker = FolderLinkValidationWorker(
            self.folder_path,
            db_name=self.db_name,
            service=self.drive_service,
            scan_roots=scan_roots,
            drive_id=drive_id,
            include_subfolders=self.subfolders_cb.isChecked(),
            api_lock=api_lk,
            repair_catalog=True,
        )
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_validation_progress)
        self._worker.finished.connect(self._on_validation_finished)
        self._worker.failed.connect(self._on_failed)
        self._thread.start()

    def _on_validation_progress(self, done: int, total: int, message: str) -> None:
        if total > 0:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(min(done, total))
        else:
            self.progress_bar.setRange(0, 0)
        self.status_label.setText(message)

    def _on_validation_finished(self, payload: dict) -> None:
        if not self._cleanup_thread():
            QTimer.singleShot(100, lambda: self._on_validation_finished(payload))
            return
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(1)
        if self.thumbnail_service is not None and hasattr(self.thumbnail_service, 'clear_negative_cache'):
            try:
                self.thumbnail_service.clear_negative_cache()
            except Exception:
                pass

        indexed = payload.get('index_summary') or {}
        inserted = int(indexed.get('inserted_files', 0)) + int(indexed.get('inserted_folders', 0))
        index_text = (
            f'• Entradas incluídas no catálogo: <b>{inserted:,}</b> '
            f'(arquivos: {int(indexed.get("inserted_files", 0)):,}; '
            f'pastas: {int(indexed.get("inserted_folders", 0)):,})<br>'
            f'• Erros de leitura da pasta: <b>{int(indexed.get("read_errors", 0)):,}</b><br>'
            f'• Backup local: {escape(str(payload.get("backup_path") or "não criado"))}<br>'
        ) if ('index_summary' in payload or payload.get('backup_path')) else ''
        for issue in indexed.get('read_error_details', ()):
            index_text += f'&nbsp;&nbsp;– {escape(str(issue.get("path", "")))}: {escape(str(issue.get("error", "")))}<br>'
        if payload.get('cancelled') or payload.get('error'):
            state = 'Reparo cancelado.' if payload.get('cancelled') else f'Reparo interrompido: {payload["error"]}'
            detail = (f' {inserted:,} entrada(s) já incluída(s) foram preservadas.' if inserted
                      else ' Nenhuma alteração do reparo foi aplicada ao catálogo.')
            self.status_label.setText(state + detail + ' Nenhuma nova validação foi confirmada.')
            self.counters_label.setText(index_text)
        else:
            summary = payload.get('summary') or {}
            applied_counts = payload.get('applied_counts') or {}
            validated = int(applied_counts.get('validated', 0) or 0)
            linked_new = int(payload.get('linked_count', 0) or 0)
            validated_existing = int(
                payload.get('validated_existing_count', max(0, validated - linked_new)) or 0
            )
            already = int(summary.get('already_validated', 0) or 0)
            blocked = int(summary.get('blocked', 0) or 0)
            reasons = summary.get('blocked_by_reason') or {}
            skipped_by_reason = payload.get('skipped_by_reason')
            if skipped_by_reason is None:
                skipped_by_reason = {
                    k: int(v) for k, v in applied_counts.items()
                    if k != 'validated' and int(v or 0) > 0
                }
            skipped_total = max(int(payload.get('skipped_total', 0) or 0),
                                sum(int(v or 0) for v in skipped_by_reason.values()))

            skipped_lines = ''.join(
                f'<br>&nbsp;&nbsp;– {k}: <b>{int(v):,}</b>'
                for k, v in sorted(skipped_by_reason.items())
                if int(v or 0) > 0
            )
            reason_lines = ''.join(
                f'<br>&nbsp;&nbsp;– {k}: <b>{int(v):,}</b>'
                for k, v in sorted(reasons.items())
                if int(v or 0) > 0
            )
            self.counters_label.setText(
                f'<b>Validação por metadados (sem leitura de originais):</b><br>'
                + index_text +
                f'• Novos vínculos descobertos e validados: <b>{linked_new:,}</b><br>'
                f'• Vínculos existentes validados: <b>{validated_existing:,}</b><br>'
                f'• Já validados anteriormente: <b>{already:,}</b><br>'
                f'• Pulados na revalidação antes de gravar: <b>{skipped_total:,}</b>{skipped_lines}<br>'
                f'• Mantidos bloqueados na análise: <b>{blocked:,}</b>{reason_lines}'
            )
            has_pending = (blocked > 0) or (skipped_total > 0) or bool(indexed.get('read_errors'))
            if validated > 0 and has_pending:
                self.status_label.setText(
                    f'Validação concluída com pendências: {validated:,} vínculo(s) validado(s), '
                    f'{skipped_total:,} pulado(s) antes de gravar e {blocked:,} bloqueado(s). '
                    'Clique em "Iniciar preparação" para baixar as miniaturas dos vínculos validados.'
                )
            elif validated > 0:
                self.status_label.setText(
                    f'Validação concluída ({validated:,} vínculo(s) validado(s)). '
                    'Clique em "Iniciar preparação" para baixar as miniaturas da nuvem.'
                )
            elif has_pending:
                self.status_label.setText(
                    f'Validação concluída com pendências: nenhum novo vínculo foi gravado '
                    f'({skipped_total:,} pulado(s) na revalidação, {blocked:,} bloqueado(s)).'
                )
            elif already > 0:
                self.status_label.setText('Todos os vínculos elegíveis desta pasta já estavam validados.')
            else:
                self.status_label.setText('Nenhum vínculo elegível encontrado nesta pasta.')

        if self._close_after_cancel:
            self._close_after_cancel = False
            super().done(QDialog.DialogCode.Rejected)

    def _cancel(self) -> None:
        if self._worker is not None:
            self.cancel_btn.setEnabled(False)
            self.status_label.setText('Cancelando... aguardando o fim seguro da etapa atual.')
            self._worker.cancel()

    def _cleanup_thread(self) -> bool:
        if self._thread is not None:
            self._thread.quit()
            if not self._thread.wait(1500):
                return False
            if self._worker is not None:
                self._worker.deleteLater()
            self._thread.deleteLater()
        self._thread = None
        self._worker = None
        self._set_running_ui(False)
        owner, self._maintenance_owner = self._maintenance_owner, None
        if owner is not None:
            try:
                if getattr(owner, 'search_engine', None) is not None:
                    owner.search_engine.clear_cache()
            finally:
                owner.end_maintenance_operation()
        return True

    def _on_progress(self, stats: dict, message: str) -> None:
        total = int(stats.get('total', 0) or 0)
        done = int(stats.get('done', 0) or 0)
        if total > 0:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(min(done, total))
        else:
            self.progress_bar.setRange(0, 0)
        self.status_label.setText(message)
        self.counters_label.setText(self._format_counters(stats))

    def _on_finished(self, stats: dict) -> None:
        if not self._cleanup_thread():
            QTimer.singleShot(100, lambda: self._on_finished(stats))
            return
        total = int(stats.get('total', 0) or 0)
        done = int(stats.get('done', 0) or 0)
        self.progress_bar.setRange(0, max(1, total))
        self.progress_bar.setValue(done if total > 0 else 1)
        self.counters_label.setText(self._format_counters(stats))
        if stats.get('cancelled'):
            self.status_label.setText(
                'Preparação cancelada. Todas as miniaturas concluídas permanecem salvas no cache do VoxImago.'
            )
        else:
            unvalidated = int(stats.get('blocked_unvalidated_link', 0) or 0)
            missing_link = int(stats.get('blocked_missing_drive_link', 0) or 0)
            has_pending = (
                int(stats.get('unavailable_online_only', 0) or 0) > 0
                or int(stats.get('failed', 0) or 0) > 0
            )
            if has_pending and (unvalidated + missing_link) > 0:
                self.status_label.setText(
                    f'Preparação concluída com pendências: {unvalidated + missing_link:,} item(ns) '
                    'sem vínculo com o Drive ou cujo vínculo ainda não foi validado. '
                    'Use "Reparar catálogo e vínculos" para liberar as prévias sem baixar originais.'
                )
            elif has_pending:
                self.status_label.setText(
                    'Preparação concluída com pendências. Confira acima o motivo exato dos itens não preparados.'
                )
            else:
                self.status_label.setText('Preparação concluída!')

        parent = self.parent()
        if parent is not None and hasattr(parent, 'file_list_view') and parent.file_list_view:
            try:
                parent.file_list_view.viewport().update()
            except Exception:
                pass

        if self._close_after_cancel:
            self._close_after_cancel = False
            super().done(QDialog.DialogCode.Rejected)

    def _on_failed(self, message: str) -> None:
        if not self._cleanup_thread():
            QTimer.singleShot(100, lambda: self._on_failed(message))
            return
        self.progress_bar.setRange(0, 100)
        self.status_label.setText(f'Interrompido com erro: {message}')
        if self._close_after_cancel:
            self._close_after_cancel = False
            super().done(QDialog.DialogCode.Rejected)
            return
        QMessageBox.warning(self, 'Erro ao preparar miniaturas', message)

    def reject(self):
        if self._running:
            self._close_after_cancel = True
            self._cancel()
            return
        super().reject()

    def done(self, result: int):
        if self._running:
            self._close_after_cancel = True
            self._cancel()
            return
        super().done(result)

    def closeEvent(self, event):
        if self._running:
            self._close_after_cancel = True
            self._cancel()
            event.ignore()
            return
        super().closeEvent(event)
