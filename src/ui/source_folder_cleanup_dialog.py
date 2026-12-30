"""Diálogo separado para revisar e enviar à Lixeira pastas de origem que só contêm atalhos."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PyQt6.QtCore import Qt, QThread, QTimer
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QTableWidgetItem,
    QVBoxLayout,
)

from src.services.shortcut_migration import MigrationJournal
from src.services.source_folder_cleanup import (
    SourceFolderCleanup,
    SourceFolderCleanupWorker,
)
from src.ui.review_table import ReviewTable
from src.utils.config_manager import ConfigManager


class SourceFolderCleanupDialog(QDialog):
    """Revisão somente leitura e limpeza item a item (via Lixeira) de pastas só com atalhos."""

    def __init__(
        self,
        parent=None,
        indexer=None,
        drive_service=None,
        *,
        initial_source: str = '',
        initial_migration_job: str = '',
    ):
        super().__init__(parent)
        self.db_name = indexer.db_name if indexer else 'data/file_index.db'
        self.service = drive_service
        self.plan = None
        self.selected: set[str] = set()
        self.worker = self.thread = None
        self.busy = self.maintenance = False
        self._syncing_inputs = False

        self.setWindowTitle('Revisar e limpar pastas de origem — somente atalhos (Lixeira)')
        self.resize(1120, 740)

        layout = QVBoxLayout(self)

        warning = QLabel(
            '<b>Atenção:</b> esta etapa é separada da incorporação e <b>abandona deliberadamente a organização '
            'antiga na origem (Meu Drive ou outro Drive compartilhado, exceto Banco de Imagens e _TestesBanco)</b> '
            'que os atalhos estavam preservando. A raiz do Drive inteiro nunca é aceita nem removida. '
            'Os arquivos reais no Banco de Imagens '
            '<b>não</b> são modificados nem excluídos (excluir um atalho não exclui o destino). '
            'A análise percorre todas as subpastas sem seguir atalhos; pastas com qualquer arquivo real, '
            'atalho com descrição/tags próprias, erro de leitura, falta de permissão (canTrash) ou incorporação incerta ficam bloqueadas. '
            'Na execução, primeiro os atalhos verificados e depois as pastas vazias (de baixo para cima) '
            'são enviados à <b>Lixeira do Drive</b>, conferindo ao vivo se cada pasta ficou vazia e sem alterações concorrentes.'
        )
        warning.setWordWrap(True)
        layout.addWidget(warning)

        form = QFormLayout()
        self.migration_combo = QComboBox()
        self.source = QLineEdit()
        self.source.setPlaceholderText('Link ou ID da pasta no Meu Drive ou em outro Drive compartilhado')
        form.addRow('Incorporação vinculada (recomendado):', self.migration_combo)
        form.addRow('Pasta de origem (Meu Drive ou outro Drive comp.):', self.source)
        layout.addLayout(form)

        self.include_external = QCheckBox(
            'Incluir também atalhos preexistentes (não criados pela incorporação), '
            'desde que o destino seja arquivo ativo confirmado no Banco de Imagens.'
        )
        self.include_external.setChecked(False)
        self.include_external.setToolTip(
            'Desmarcado por padrão: aceita somente atalhos criados pela incorporação do VoxImago.'
        )
        layout.addWidget(self.include_external)

        controls = QHBoxLayout()
        self.analyze = QPushButton('Analisar pastas (somente leitura)')
        self.cancel = QPushButton('Cancelar operação')
        self.cancel.setEnabled(False)
        self.history = QComboBox()
        self.resume = QPushButton('Abrir / retomar limpeza')
        for widget in (self.analyze, self.cancel, self.history, self.resume):
            controls.addWidget(widget)
        layout.addLayout(controls)

        self.progress = QProgressBar()
        layout.addWidget(self.progress)

        self.status = QLabel('Pronto para analisar. A análise não altera pastas nem atalhos.')
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        self.table = ReviewTable(0, 6)
        self.table.verticalHeader().setDefaultSectionSize(44)
        self.table.setHorizontalHeaderLabels([
            'Limpar',
            'Pasta na origem (árvore)',
            'Atalhos',
            'Arquivos reais',
            'Situação',
            'Detalhes / motivo do bloqueio',
        ])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 60)
        self.table.setColumnWidth(1, 340)
        self.table.setColumnWidth(2, 130)
        self.table.setColumnWidth(3, 110)
        self.table.setColumnWidth(4, 155)
        layout.addWidget(self.table, 1)

        selection_row = QHBoxLayout()
        self.select_all = QPushButton('Marcar todas elegíveis')
        self.select_none = QPushButton('Desmarcar todas')
        selection_row.addWidget(self.select_all)
        selection_row.addWidget(self.select_none)
        selection_row.addStretch()
        self.selection_summary = QLabel('Nenhuma pasta selecionada.')
        selection_row.addWidget(self.selection_summary)
        layout.addLayout(selection_row)

        self.confirm_abandon = QCheckBox(
            'Confirmo que desejo abandonar a organização antiga destas pastas de origem e '
            'enviar somente os atalhos verificados e as pastas esvaziadas para a Lixeira do Google Drive.'
        )
        layout.addWidget(self.confirm_abandon)

        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setMaximumHeight(90)
        layout.addWidget(self.details)

        footer = QHBoxLayout()
        self.execute = QPushButton('Enviar selecionadas à Lixeira / retomar')
        self.close_button = QPushButton('Fechar')
        footer.addWidget(self.execute)
        footer.addStretch()
        footer.addWidget(self.close_button)
        layout.addLayout(footer)

        self.migration_combo.currentIndexChanged.connect(self._on_migration_selected)
        self.source.textChanged.connect(self._buttons)
        self.include_external.toggled.connect(self._buttons)
        self.confirm_abandon.toggled.connect(self._buttons)
        self.analyze.clicked.connect(self._analyze)
        self.cancel.clicked.connect(lambda: self.worker.cancel() if self.worker else None)
        self.resume.clicked.connect(self._resume)
        self.select_all.clicked.connect(lambda: self._select_all(True))
        self.select_none.clicked.connect(lambda: self._select_all(False))
        self.table.itemChanged.connect(self._checked)
        self.execute.clicked.connect(self._execute)
        self.close_button.clicked.connect(self.accept)

        self._load_migration_jobs(select_job=initial_migration_job)
        if initial_source and not self.source.text().strip():
            self.source.setText(initial_source)
        self._histories()
        self._buttons()

    def _journal_exists(self) -> bool:
        return (Path(self.db_name).resolve().parent / 'shortcut_migration' / 'journal.db').exists()

    def _load_migration_jobs(self, select_job: str = ''):
        self._syncing_inputs = True
        try:
            self.migration_combo.clear()
            self.migration_combo.addItem('(Sem vínculo específico — verificar apenas a pasta informada)', ('', ''))
            if self._journal_exists():
                journal = MigrationJournal(self.db_name)
                try:
                    for item in journal.jobs_detailed():
                        label = f"{datetime.fromtimestamp(item['created']):%d/%m %H:%M} — {item['source_name']}"
                        self.migration_combo.addItem(label, (item['id'], item['source_id']))
                finally:
                    journal.close()
            if select_job:
                for idx in range(self.migration_combo.count()):
                    data = self.migration_combo.itemData(idx)
                    if data and data[0] == select_job:
                        self.migration_combo.setCurrentIndex(idx)
                        if data[1]:
                            self.source.setText(data[1])
                        break
        finally:
            self._syncing_inputs = False

    def _on_migration_selected(self):
        if self._syncing_inputs:
            return
        data = self.migration_combo.currentData()
        if data and data[1]:
            self.source.setText(data[1])
        self._buttons()

    def _current_migration_job_id(self) -> str:
        data = self.migration_combo.currentData()
        return data[0] if data else ''

    def _histories(self, select_job=None):
        current = select_job if select_job is not None else self.history.currentData()
        self.history.clear()
        if not self._journal_exists():
            return
        journal = MigrationJournal(self.db_name)
        try:
            for job, name, created in journal.cleanup_jobs():
                self.history.addItem(f'{datetime.fromtimestamp(created):%d/%m %H:%M} — {name}', job)
        finally:
            journal.close()
        if current:
            idx = self.history.findData(current)
            if idx >= 0:
                self.history.setCurrentIndex(idx)

    def _resume(self):
        job = self.history.currentData()
        if not job or self.busy:
            return
        journal = MigrationJournal(self.db_name)
        try:
            self._set_plan(journal.load_cleanup(job))
        except Exception as exc:
            QMessageBox.warning(self, 'Revisão não carregada', str(exc))
        finally:
            journal.close()

    def _set_plan(self, plan: dict):
        self.plan = plan
        self._syncing_inputs = True
        try:
            self.source.setText(plan['source']['id'])
            self.include_external.setChecked(bool(plan.get('include_external_shortcuts')))
            linked = plan.get('migration_job_id') or ''
            idx_found = 0
            for idx in range(self.migration_combo.count()):
                data = self.migration_combo.itemData(idx)
                if data and data[0] == linked:
                    idx_found = idx
                    break
            self.migration_combo.setCurrentIndex(idx_found)
        finally:
            self._syncing_inputs = False

        # Por padrão marca somente pastas elegíveis ainda não concluídas e sem erro/incerteza
        self.selected = {
            f['id']
            for f in plan['folders']
            if f.get('eligible') and f.get('state') == 'pending'
        }
        self._enforce_selection_closure()
        self._render()

        s = plan.get('summary') or {}
        errors = sum(f.get('state') in ('error', 'uncertain') for f in plan['folders'])
        extra = (
            f' | {errors:,} pasta(s) com falha/incerteza (desmarcadas — revise ou marque para retomar).'
            if errors else ' Prévia salva no diário local.'
        )
        self.status.setText(
            f'{s.get("total_folders", len(plan["folders"])):,} pasta(s); '
            f'{s.get("eligible_folders", 0):,} elegível(is); '
            f'{s.get("blocked_folders", 0):,} bloqueada(s); '
            f'{s.get("total_shortcuts", len(plan["shortcuts"])):,} atalho(s); '
            f'{s.get("real_files", 0):,} arquivo(s) real(is).' + extra
        )

    def _folders_by_id(self) -> dict[str, dict]:
        return {f['id']: f for f in self.plan['folders']} if self.plan else {}

    def _enforce_selection_closure(self):
        """Se uma subpasta não estiver selecionada (nem concluída), desmarca seus ancestrais."""
        if not self.plan:
            return
        by_id = self._folders_by_id()
        changed = True
        while changed:
            changed = False
            for fid in list(self.selected):
                descendants = SourceFolderCleanup.descendant_folder_ids(by_id, fid)
                if any(
                    cid not in self.selected and by_id[cid].get('state') != 'completed'
                    for cid in descendants
                ):
                    self.selected.discard(fid)
                    changed = True

    def _render(self):
        folders = self.plan['folders'] if self.plan else []
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        state_labels = {
            'pending': 'Elegível',
            'blocked': 'Bloqueada',
            'completed': 'Concluída (na Lixeira)',
            'trashing': 'Enviando à Lixeira',
            'uncertain': 'Incerta — retomar',
            'error': 'Erro — revisar/retomar',
        }
        for row_idx, folder in enumerate(folders):
            self.table.insertRow(row_idx)
            check_item = QTableWidgetItem()
            check_item.setData(Qt.ItemDataRole.UserRole, folder['id'])
            check_item.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
            checkable = bool(folder.get('eligible')) and folder.get('state') not in ('completed', 'blocked')
            if checkable:
                check_item.setFlags(check_item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            check_item.setCheckState(
                Qt.CheckState.Checked if folder['id'] in self.selected else Qt.CheckState.Unchecked
            )
            self.table.setItem(row_idx, 0, check_item)

            indent = '    ' * int(folder.get('depth', 0))
            tree_label = f'{indent}{folder["path_str"]}'
            direct_sc = int(folder.get('direct_shortcut_count', 0))
            sub_sc = int(folder.get('subtree_shortcut_count', 0))
            if sub_sc == 0:
                sc_label = '0 (vazia)'
            elif sub_sc == direct_sc:
                sc_label = f'{direct_sc:,}'
            else:
                sc_label = f'{direct_sc:,} (total: {sub_sc:,})'

            direct_rf = int(folder.get('direct_real_file_count', 0))
            sub_rf = int(folder.get('subtree_real_file_count', 0))
            rf_label = f'{direct_rf:,}' if sub_rf == direct_rf else f'{direct_rf:,} (total: {sub_rf:,})'

            status_text = state_labels.get(folder.get('state', 'blocked'), folder.get('state', ''))
            if folder.get('state') == 'pending' and sub_sc == 0:
                status_text = 'Elegível (vazia)'

            detail_text = folder.get('error') or (
                'Todos os atalhos e subpastas confirmados no Banco.'
                if folder.get('eligible') else ''
            )

            for col_idx, val in enumerate((tree_label, sc_label, rf_label, status_text, detail_text), 1):
                cell = QTableWidgetItem(val)
                cell.setToolTip(val)
                self.table.setItem(row_idx, col_idx, cell)

        self.table.blockSignals(False)
        self._update_selection_summary()
        self._buttons()

    def _checked(self, item: QTableWidgetItem):
        if item.column() != 0 or not (item.flags() & Qt.ItemFlag.ItemIsUserCheckable) or not self.plan:
            return
        fid = item.data(Qt.ItemDataRole.UserRole)
        by_id = self._folders_by_id()
        if item.checkState() == Qt.CheckState.Checked:
            self.selected.add(fid)
            for cid in SourceFolderCleanup.descendant_folder_ids(by_id, fid):
                child = by_id.get(cid)
                if child and child.get('eligible') and child.get('state') not in ('completed', 'blocked'):
                    self.selected.add(cid)
        else:
            self.selected.discard(fid)
            cur = by_id.get(fid, {}).get('tree_parent_id')
            while cur:
                self.selected.discard(cur)
                cur = by_id.get(cur, {}).get('tree_parent_id')
        self._enforce_selection_closure()
        self._render()

    def _select_all(self, enabled: bool):
        if not self.plan or not enabled:
            self.selected = set()
        else:
            self.selected = {
                f['id']
                for f in self.plan['folders']
                if f.get('eligible') and f.get('state') not in ('completed', 'blocked')
            }
            self._enforce_selection_closure()
        self._render()

    def _selected_pending_shortcut_count(self) -> int:
        if not self.plan:
            return 0
        return sum(
            1
            for sc in self.plan['shortcuts']
            if sc['folder_id'] in self.selected and sc.get('state') != 'completed'
        )

    def _update_selection_summary(self):
        if not self.selected:
            self.selection_summary.setText('Nenhuma pasta selecionada.')
            return
        sc_count = self._selected_pending_shortcut_count()
        self.selection_summary.setText(
            f'Selecionadas: {len(self.selected):,} pasta(s) e {sc_count:,} atalho(s) para enviar à Lixeira.'
        )

    def _buttons(self):
        for widget in (
            self.migration_combo,
            self.source,
            self.include_external,
            self.analyze,
            self.history,
            self.resume,
            self.table,
            self.select_all,
            self.select_none,
            self.confirm_abandon,
            self.close_button,
        ):
            widget.setEnabled(not self.busy)
        self.cancel.setEnabled(self.busy)

        scope_matches = bool(
            self.plan
            and self.source.text().strip() == self.plan['source']['id']
            and bool(self.include_external.isChecked()) == bool(self.plan.get('include_external_shortcuts'))
            and self._current_migration_job_id() == (self.plan.get('migration_job_id') or '')
        )
        cfg = ConfigManager()
        self.execute.setEnabled(
            not self.busy
            and scope_matches
            and bool(self.selected)
            and self.confirm_abandon.isChecked()
            and not cfg.is_read_only()
            and not cfg.is_sandbox()
        )

    def _analyze(self):
        if not self.source.text().strip():
            QMessageBox.warning(self, 'Pasta necessária', 'Informe o link ou ID da pasta de origem.')
            return
        self._start(
            source=self.source.text().strip(),
            migration_job_id=self._current_migration_job_id() or None,
            include_external_shortcuts=self.include_external.isChecked(),
        )

    def _execute(self):
        if not self.execute.isEnabled() or not self.plan:
            return
        sc_count = self._selected_pending_shortcut_count()
        answer = QMessageBox.question(
            self,
            'Confirmar envio à Lixeira',
            f'Enviar {sc_count:,} atalho(s) verificado(s) e {len(self.selected):,} pasta(s) '
            'esvaziada(s) para a Lixeira do Google Drive?\n\n'
            '• Os arquivos reais no Banco de Imagens permanecem intactos.\n'
            '• A limpeza será feita item a item, de baixo para cima, conferindo ao vivo se cada pasta '
            'ficou vazia antes de removê-la.\n'
            '• Nenhum item será excluído definitivamente (tudo vai para a Lixeira).\n'
            '• Evite alterar estas pastas em outros computadores durante a execução.',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._start(job=self.plan['id'], selected_folders=list(self.selected))

    def _start(self, **args):
        if self.busy:
            return
        if not self.service:
            QMessageBox.warning(
                self,
                'Login necessário',
                'Conecte o aplicativo ao Google Drive antes de analisar ou limpar pastas.',
            )
            return
        parent = self.parent()
        if parent and hasattr(parent, 'begin_maintenance_operation'):
            if not parent.begin_maintenance_operation():
                return
            self.maintenance = True
        self.busy = True
        self._buttons()
        self.progress.setRange(0, 0)
        self.thread = QThread(self)
        self.worker = SourceFolderCleanupWorker(self.service, self.db_name, **args)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        self.thread.finished.connect(self.worker.deleteLater)
        self.worker.progress.connect(self._progress)
        self.worker.finished.connect(self._finished)
        self.worker.failed.connect(self._failed)
        self.thread.start()

    def _progress(self, percent: int, text: str):
        self.progress.setRange(0, 0 if percent < 0 else 100)
        if percent >= 0:
            self.progress.setValue(percent)
        self.status.setText(text)

    def _cleanup_thread(self) -> bool:
        if self.thread:
            self.thread.quit()
            if not self.thread.wait(1500):
                return False
            self.thread.deleteLater()
        self.thread = self.worker = None
        self.busy = False
        if self.maintenance:
            self.parent().end_maintenance_operation()
            self.maintenance = False
        self.progress.setRange(0, 100)
        self._buttons()
        return True

    def _finished(self, result: dict):
        if not self._cleanup_thread():
            QTimer.singleShot(100, lambda: self._finished(result))
            return
        if 'folders' in result:
            self._set_plan(result)
            self._histories(select_job=result['id'])
            self.details.setPlainText(
                'Prévia salva. Revise cuidadosamente as pastas elegíveis e bloqueadas antes de confirmar o envio à Lixeira.'
            )
        elif result.get('cancelled') and 'folders_trashed' not in result:
            self._histories()
            self.status.setText('Análise cancelada.')
            self.details.setPlainText('Análise cancelada pelo usuário. Nenhuma pasta ou atalho foi alterado.')
        else:
            job = self.plan['id']
            self._histories(select_job=job)
            journal = MigrationJournal(self.db_name)
            try:
                self._set_plan(journal.load_cleanup(job))
            finally:
                journal.close()
            lines = [
                f'Atalhos enviados à Lixeira: {result.get("shortcuts_trashed", 0):,}; '
                f'pastas enviadas à Lixeira: {result.get("folders_trashed", 0):,}; '
                f'itens reconciliados: {result.get("reconciled", 0):,}.',
                f'Diário: {result.get("journal", "")}',
            ]
            if result.get('errors'):
                lines.extend(result['errors'])
            if result.get('cancelled'):
                lines.append('Operação cancelada. Use "Abrir / retomar limpeza" para continuar.')
                self.status.setText('Limpeza cancelada. Etapas concluídas preservadas no diário.')
            if any(f.get('state') in ('error', 'uncertain') for f in self.plan['folders']):
                lines.append(
                    'Pastas interrompidas ficaram desmarcadas para conferência; '
                    'resolva a causa ou marque-as novamente para retomar.'
                )
            message = '\n'.join(lines)
            self.details.setPlainText(message)
            if result.get('errors'):
                QMessageBox.warning(self, 'Limpeza interrompida — confira o diário', message)
        self.progress.setValue(100)

    def _failed(self, message: str):
        if not self._cleanup_thread():
            QTimer.singleShot(100, lambda: self._failed(message))
            return
        self.details.setPlainText(
            message + '\nEtapas já confirmadas permanecem no diário local. Use "Abrir / retomar limpeza".'
        )
        self.status.setText('Operação interrompida.')
        QMessageBox.warning(self, 'Operação interrompida', message)

    def done(self, result):
        if not self.busy:
            super().done(result)

    def closeEvent(self, event):
        if self.busy:
            event.ignore()
        else:
            super().closeEvent(event)
