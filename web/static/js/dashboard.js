function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, function (ch) {
        return {
            '&': '&amp;',
            '<': '&lt;',
            '>': '&gt;',
            '"': '&quot;',
            "'": '&#39;'
        }[ch];
    });
}

// Smart dashboard refresh - update only necessary data
function refreshDashboardData() {
    // Show loading indicator
    const refreshButton = document.querySelector('button[data-action="refreshDashboardData"]');
    if (refreshButton) {
        const originalContent = refreshButton.innerHTML;
        refreshButton.disabled = true;
        refreshButton.innerHTML = '<i class="fas fa-spinner fa-spin me-2"></i>Обновление...';

        // Re-enable button after all updates complete
        Promise.all([
            updateSystemHealth(),
            updateDashboardStats()
        ]).finally(() => {
            refreshButton.disabled = false;
            refreshButton.innerHTML = originalContent;
        });
    } else {
        // Fallback if button not found
        updateSystemHealth();
        updateDashboardStats();
    }
}

// Refresh dashboard data every 30 seconds instead of full page reload
setInterval(refreshDashboardData, 30000);

// Add some interactivity
document.addEventListener('DOMContentLoaded', function() {
    // Animate stat cards on scroll
    const observer = new IntersectionObserver((entries) => {
        entries.forEach(entry => {
            if (entry.isIntersecting) {
                entry.target.style.opacity = '1';
                entry.target.style.transform = 'translateY(0)';
            }
        });
    });

    document.querySelectorAll('.stat-card').forEach(card => {
        card.style.opacity = '0';
        card.style.transform = 'translateY(20px)';
        card.style.transition = 'all 0.6s ease';
        observer.observe(card);
    });

    // Load system status when modal opens
    const systemStatusModal = document.getElementById('systemStatusModal');
    systemStatusModal.addEventListener('show.bs.modal', function () {
        loadSystemStatus();
    });
});

// Function to load system status
function loadSystemStatus() {
    fetch('/health')
        .then(response => response.json())
        .then(data => {
            const content = document.getElementById('systemStatusContent');

            let html = `
                <div class="row">
                    <div class="col-12 mb-3">
                        <div class="alert alert-${data.status === 'healthy' ? 'success' : 'danger'}">
                            <i class="fas fa-${data.status === 'healthy' ? 'check-circle' : 'exclamation-triangle'} me-2"></i>
                            <strong>Статус системы:</strong> ${data.status === 'healthy' ? 'Работает' : 'Ошибка'}
                        </div>
                    </div>
                </div>

                <div class="row">
                    <div class="col-md-6">
                        <h6><i class="fas fa-database me-2"></i>База данных</h6>
                        <div class="mb-2">
                            <small class="text-muted">Статус:</small><br>
                            <span class="badge bg-${data.checks.database.status === 'healthy' ? 'success' : 'danger'}">
                                ${data.checks.database.status === 'healthy' ? 'Работает' : 'Ошибка'}
                            </span>
                        </div>
                        <div class="mb-2">
                            <small class="text-muted">Пул соединений:</small><br>
                            ${escapeHtml(data.checks.database.pool_info.checked_in)}/${escapeHtml(data.checks.database.pool_info.pool_size)}
                        </div>
                        <div class="mb-2">
                            <small class="text-muted">Активные соединения:</small><br>
                            ${escapeHtml(data.checks.database.pool_info.checked_out)}
                        </div>
                    </div>

                    <div class="col-md-6">
                        <h6><i class="fas fa-cogs me-2"></i>Компоненты</h6>
                        <div class="mb-2">
                            <small class="text-muted">Планировщик:</small><br>
                            <span class="badge bg-${data.checks.components.scheduler === 'healthy' ? 'success' : 'secondary'}">
                                ${data.checks.components.scheduler === 'healthy' ? 'Работает' : 'Отключен'}
                            </span>
                        </div>
                        <div class="mb-2">
                            <small class="text-muted">Метрики:</small><br>
                            <span class="badge bg-${data.checks.components.metrics === 'healthy' ? 'success' : 'secondary'}">
                                ${data.checks.components.metrics === 'healthy' ? 'Работает' : 'Отключен'}
                            </span>
                        </div>
                        <div class="mb-2">
                            <small class="text-muted">Трассировка:</small><br>
                            <span class="badge bg-${data.checks.components.tracing === 'healthy' ? 'success' : 'secondary'}">
                                ${data.checks.components.tracing === 'healthy' ? 'Работает' : 'Отключен'}
                            </span>
                        </div>
                    </div>
                </div>

                <div class="row mt-3">
                    <div class="col-12">
                        <hr>
                        <div class="text-muted">
                            <small>
                                <i class="fas fa-info-circle me-1"></i>
                                <strong>Сервис:</strong> ${escapeHtml(data.service)}<br>
                                <i class="fas fa-tag me-1"></i>
                                <strong>Версия:</strong> ${escapeHtml(data.version)}<br>
                                <i class="fas fa-clock me-1"></i>
                                <strong>Время:</strong> ${escapeHtml(data.timestamp)}
                            </small>
                        </div>
                    </div>
                </div>
            `;

            content.innerHTML = html;
        })
        .catch(error => {
            const content = document.getElementById('systemStatusContent');
            content.innerHTML = `
                <div class="alert alert-danger">
                    <i class="fas fa-exclamation-triangle me-2"></i>
                    Ошибка загрузки данных: ${escapeHtml(error.message)}
                </div>
            `;
        });
}

// Function to refresh system status
function refreshSystemStatus() {
    loadSystemStatus();
}

// Function to update pool connections on main page
function updatePoolConnections() {
    fetch('/health')
        .then(response => response.json())
        .then(data => {
            const poolElement = document.getElementById('poolConnections');
            if (poolElement && data.checks && data.checks.database && data.checks.database.pool_info) {
                const poolInfo = data.checks.database.pool_info;
                poolElement.textContent = `${poolInfo.checked_in}/${poolInfo.pool_size}`;
            }
        })
        .catch(error => {
            console.error('Error updating pool connections:', error);
        });
}

// Update pool connections every 10 seconds
setInterval(updatePoolConnections, 10000);

// Function to update system health data
function updateSystemHealth() {
    return fetch('/health')
        .then(response => response.json())
        .then(data => {
            // Update health indicators
            const healthIndicators = document.querySelectorAll('.health-indicator');
            healthIndicators.forEach(indicator => {
                indicator.classList.add('updating');
                indicator.className = `health-indicator health-${data.status === 'healthy' ? 'healthy' : 'error'}`;
                setTimeout(() => indicator.classList.remove('updating'), 600);
            });

            // Update pool connections (already handled by updatePoolConnections)
        })
        .catch(error => {
            console.error('Error updating system health:', error);
        });
}

// Function to update dashboard statistics
function updateDashboardStats() {
    return fetch('/metrics')
        .then(response => response.json())
        .then(data => {
            // Extract data from nested structure
            const metrics = data.metrics || {};
            const users = metrics.users || {};
            const chats = metrics.chats || {};
            const messages = metrics.messages || {};
            const digests = metrics.digests || {};

            // Update user count
            const userCountElement = document.querySelector('[data-stat="user-count"]');
            if (userCountElement) {
                userCountElement.classList.add('updating');
                userCountElement.textContent = users.total || 0;
                setTimeout(() => userCountElement.classList.remove('updating'), 600);
            }

            // Update active users count
            const activeUsersElement = document.querySelector('[data-stat="active-users"]');
            if (activeUsersElement) {
                activeUsersElement.classList.add('updating');
                activeUsersElement.textContent = users.active || 0;
                setTimeout(() => activeUsersElement.classList.remove('updating'), 600);
            }

            // Update monitored chats count
            const monitoredChatsElement = document.querySelector('[data-stat="monitored-chats"]');
            if (monitoredChatsElement) {
                monitoredChatsElement.classList.add('updating');
                monitoredChatsElement.textContent = chats.monitored || 0;
                setTimeout(() => monitoredChatsElement.classList.remove('updating'), 600);
            }

            // Update messages count
            const messagesElement = document.querySelector('[data-stat="messages-24h"]');
            if (messagesElement) {
                messagesElement.classList.add('updating');
                messagesElement.textContent = messages.last_24h || 0;
                setTimeout(() => messagesElement.classList.remove('updating'), 600);
            }

            // Update digests count
            const digestsElement = document.querySelector('[data-stat="digests-24h"]');
            if (digestsElement) {
                digestsElement.classList.add('updating');
                digestsElement.textContent = digests.last_24h || 0;
                setTimeout(() => digestsElement.classList.remove('updating'), 600);
            }
        })
        .catch(error => {
            console.error('Error updating dashboard stats:', error);
        });
}

// Function to update current time
function updateCurrentTime() {
    const timeElement = document.getElementById('currentTime');
    if (timeElement) {
        const now = new Date();
        const timeString = now.toLocaleString('ru-RU', {
            year: 'numeric',
            month: '2-digit',
            day: '2-digit',
            hour: '2-digit',
            minute: '2-digit',
            second: '2-digit',
            timeZoneName: 'short'
        });
        timeElement.textContent = timeString;
    }
}

// Update time immediately and then every second
updateCurrentTime();
setInterval(updateCurrentTime, 1000);

// Load cleanup data when modal opens
const cleanupModal = document.getElementById('cleanupModal');
cleanupModal.addEventListener('show.bs.modal', function () {
    loadCleanupStats();
});

// Function to load cleanup statistics
function loadCleanupStats() {
    fetch('/admin/storage/stats')
        .then(response => response.json())
        .then(data => {
            const content = document.getElementById('cleanupContent');

            if (data.status === 'success') {
                const stats = data.storage_stats;
                const preview = data.preview || (stats && stats.preview) || null;
                const messagesPreview = preview
                    ? `К удалению: ${escapeHtml(preview.messages_to_delete || 0)} (старше ${escapeHtml(preview.retention_hours || 0)} ч)`
                    : `Старых (>7д): ${escapeHtml(stats.old_messages_7_days || 0)}`;
                const digestsPreview = preview
                    ? `К удалению: ${escapeHtml(preview.digests_to_delete || 0)}`
                    : `Старых (>30д): ${escapeHtml(stats.old_digests_30_days || 0)}`;
                const logsPreview = preview
                    ? `К удалению: ${escapeHtml(preview.system_logs_to_delete || 0)}`
                    : 'Всего системных логов';
                let html = `
                    <div class="row">
                        <div class="col-12 mb-3">
                            <div class="alert alert-info">
                                <i class="fas fa-info-circle me-2"></i>
                                <strong>Статистика хранения данных</strong>
                            </div>
                        </div>
                    </div>

                    <div class="row">
                        <div class="col-md-4">
                            <div class="card border-primary">
                                <div class="card-body text-center">
                                    <h5 class="card-title text-primary">
                                        <i class="fas fa-comments me-2"></i>Сообщения
                                    </h5>
                                    <h3 class="text-primary">${escapeHtml(stats.total_messages || 0)}</h3>
                                    <p class="text-muted">Всего сообщений</p>
                                    <small class="text-muted">
                                        ${messagesPreview}
                                    </small>
                                </div>
                            </div>
                        </div>

                        <div class="col-md-4">
                            <div class="card border-success">
                                <div class="card-body text-center">
                                    <h5 class="card-title text-success">
                                        <i class="fas fa-file-alt me-2"></i>Дайджесты
                                    </h5>
                                    <h3 class="text-success">${escapeHtml(stats.total_digests || 0)}</h3>
                                    <p class="text-muted">Всего дайджестов</p>
                                    <small class="text-muted">
                                        ${digestsPreview}
                                    </small>
                                </div>
                            </div>
                        </div>

                        <div class="col-md-4">
                            <div class="card border-warning">
                                <div class="card-body text-center">
                                    <h5 class="card-title text-warning">
                                        <i class="fas fa-list-alt me-2"></i>Логи
                                    </h5>
                                    <h3 class="text-warning">${escapeHtml(stats.total_system_logs || 0)}</h3>
                                    <p class="text-muted">Всего логов</p>
                                    <small class="text-muted">
                                        ${logsPreview}
                                    </small>
                                </div>
                            </div>
                        </div>
                    </div>

                    <div class="row mt-3">
                        <div class="col-12">
                            <div class="alert alert-warning">
                                <i class="fas fa-exclamation-triangle me-2"></i>
                                <strong>Внимание!</strong> Очистка удалит старые данные согласно настройкам хранения.
                                Это действие нельзя отменить.
                            </div>
                        </div>
                    </div>
                `;

                content.innerHTML = html;
            } else {
                content.innerHTML = `
                    <div class="alert alert-danger">
                        <i class="fas fa-exclamation-triangle me-2"></i>
                        Ошибка загрузки статистики: ${escapeHtml(data.message)}
                    </div>
                `;
            }
        })
        .catch(error => {
            const content = document.getElementById('cleanupContent');
            content.innerHTML = `
                <div class="alert alert-danger">
                    <i class="fas fa-exclamation-triangle me-2"></i>
                    Ошибка загрузки данных: ${escapeHtml(error.message)}
                </div>
            `;
        });
}

// Delegated click handler: event.target may be the <i> inside the
// button, so always resolve the real button via closest().
document.addEventListener('click', function (event) {
    const cleanupBtn = event.target.closest('.run-cleanup-btn');
    if (cleanupBtn) {
        runCleanup(cleanupBtn);
    }
});

// Function to run cleanup
async function runCleanup(button) {
    if (!button) return;
    const originalText = button.innerHTML;

    button.disabled = true;
    button.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Очистка...';

    try {
        let confirmText = 'Будут удалены устаревшие данные (сообщения, дайджесты, системные логи) согласно настройкам хранения. Отменить нельзя.';
        try {
            const statsResponse = await fetch('/admin/storage/stats');
            const statsResult = await statsResponse.json();
            const preview = statsResult.preview || (statsResult.storage_stats && statsResult.storage_stats.preview);
            if (preview) {
                confirmText = `Будет удалено: ${preview.messages_to_delete || 0} сообщений старше ${preview.retention_hours || 0} ч, ${preview.digests_to_delete || 0} дайджестов, ${preview.system_logs_to_delete || 0} записей логов. Отменить нельзя.`;
            }
        } catch (statsError) {
            console.error('Failed to load cleanup preview:', statsError);
        }

        if (!confirm(confirmText)) {
            return;
        }

        const response = await fetch('/admin/storage/cleanup', {
            method: 'POST'
        });

        const result = await response.json();

        if (result.status === 'success') {
            const cleanup_results = result.cleanup_results;
            const messages_deleted = cleanup_results.messages.messages_deleted || 0;
            const digests_deleted = cleanup_results.digests.digests_deleted || 0;
            const logs_deleted = cleanup_results.system_logs.logs_deleted || 0;

            // Show success message
            const content = document.getElementById('cleanupContent');
            content.innerHTML = `
                <div class="alert alert-success">
                    <i class="fas fa-check-circle me-2"></i>
                    <strong>Очистка завершена успешно!</strong>
                </div>
                <div class="row">
                    <div class="col-md-4">
                        <div class="card border-success">
                            <div class="card-body text-center">
                                <h5 class="text-success">${escapeHtml(messages_deleted)}</h5>
                                <p class="text-muted">Сообщений удалено</p>
                            </div>
                        </div>
                    </div>
                    <div class="col-md-4">
                        <div class="card border-success">
                            <div class="card-body text-center">
                                <h5 class="text-success">${escapeHtml(digests_deleted)}</h5>
                                <p class="text-muted">Дайджестов удалено</p>
                            </div>
                        </div>
                    </div>
                    <div class="col-md-4">
                        <div class="card border-success">
                            <div class="card-body text-center">
                                <h5 class="text-success">${escapeHtml(logs_deleted)}</h5>
                                <p class="text-muted">Логов удалено</p>
                            </div>
                        </div>
                    </div>
                </div>
            `;

            // Disable the cleanup button after successful cleanup
            button.style.display = 'none';
        } else {
            const content = document.getElementById('cleanupContent');
            content.innerHTML = `
                <div class="alert alert-danger">
                    <i class="fas fa-exclamation-triangle me-2"></i>
                    Ошибка очистки: ${escapeHtml(result.message)}
                </div>
            `;
        }
    } catch (error) {
        const content = document.getElementById('cleanupContent');
        content.innerHTML = `
            <div class="alert alert-danger">
                <i class="fas fa-exclamation-triangle me-2"></i>
                Ошибка выполнения очистки: ${escapeHtml(error.message)}
            </div>
        `;
    } finally {
        button.disabled = false;
        button.innerHTML = originalText;
    }
}
