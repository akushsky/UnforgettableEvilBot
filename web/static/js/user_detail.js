let currentQRCode = null;
let qrCheckInterval = null;
let qrRefreshInterval = null;
let qrExpiryInterval = null;
let connectionMonitorInterval = null;
let progressMonitorInterval = null;
let qrShownAt = null;
const QR_TTL_SECONDS = 20;
// Server values rendered by the template into the
// <script type="application/json"> #page-data block.
const pageData = JSON.parse(document.getElementById('page-data').textContent);
const USER_ID = pageData.user_id;
const USERNAME = pageData.username;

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

function clearPairingTimers() {
    if (qrCheckInterval) { clearInterval(qrCheckInterval); qrCheckInterval = null; }
    if (qrRefreshInterval) { clearInterval(qrRefreshInterval); qrRefreshInterval = null; }
    if (qrExpiryInterval) { clearInterval(qrExpiryInterval); qrExpiryInterval = null; }
    if (connectionMonitorInterval) { clearInterval(connectionMonitorInterval); connectionMonitorInterval = null; }
    if (progressMonitorInterval) { clearInterval(progressMonitorInterval); progressMonitorInterval = null; }
}

async function generateQRCode() {
    clearPairingTimers();
    const button = document.getElementById('generate-qr-btn');
    const container = document.getElementById('qr-container');
    const progressBar = document.getElementById('qr-progress');

    if (button) {
        button.disabled = true;
        button.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Инициализация...';
    }

    // Показываем прогресс бар
    if (progressBar) {
        progressBar.style.display = 'block';
        animateProgressBar();
    }

    try {
        // Шаг 1: Инициализируем WhatsApp клиент
        const response = await fetch(`/admin/users/${USER_ID}/qr`);
        const result = await response.json();

        if (result.status === 'success' && result.qr_code) {
            // QR-код уже готов!
            displayQRCode(result.qr_code, result.timestamp);
            startLiveQRRefresh();
            startQRCodeMonitoring();
        } else if (result.pairing_blocked) {
            showError(result.pairing_block_reason || 'Привязка заблокирована WhatsApp. Попробуйте позже.', { pairingReset: true });
        } else if (result.status === 'pending' || result.status === 'success') {
            // Клиент инициализирован, ждем QR-код
            showWaitingForQR();
            startQRCodeCheck();
        } else {
            showError(result.message);
        }
    } catch (error) {
        showError('Ошибка подключения: ' + error.message);
    } finally {
        if (progressBar) {
            progressBar.style.display = 'none';
        }
        if (button) {
            button.disabled = false;
            button.innerHTML = '<i class="fas fa-qrcode"></i> Сгенерировать QR-код';
        }
    }
}

function displayQRCode(qrCodeDataUrl, timestamp) {
    const container = document.getElementById('qr-container');
    currentQRCode = qrCodeDataUrl;
    qrShownAt = Date.now();

    container.innerHTML = `
        <div class="qr-code-display">
            <div class="mb-3">
                <img id="qr-image" src="${escapeHtml(qrCodeDataUrl)}" alt="WhatsApp QR Code"
                     class="img-fluid border rounded shadow"
                     style="max-width: 256px; max-height: 256px;">
            </div>
            <h6 class="text-success">
                <i class="fas fa-qrcode"></i> QR-код готов к сканированию
            </h6>
            <p class="text-muted small mb-1">
                Создан: ${new Date(timestamp).toLocaleString('ru-RU')}
            </p>
            <p class="small" id="qr-ttl">Код обновляется автоматически (~${QR_TTL_SECONDS}с)</p>
            <div id="qr-stale-banner" class="alert alert-warning py-2 d-none">
                Код устарел — нажмите «Обновить» или дождитесь автообновления
            </div>
            <div class="d-flex gap-2 justify-content-center flex-wrap">
                <button class="btn btn-outline-success btn-sm" data-action="refreshQRCode" title="Обновить QR-код" aria-label="Обновить QR-код">
                    <i class="fas fa-sync"></i>
                </button>
                <button class="btn btn-outline-primary btn-sm" data-action="downloadQRCode" title="Скачать QR-код" aria-label="Скачать QR-код">
                    <i class="fas fa-download"></i>
                </button>
            </div>

            <div class="monitoring-progress"></div>

            <div class="mt-3">
                <div class="alert alert-warning">
                    <i class="fas fa-mobile-alt"></i> <strong>Инструкция:</strong>
                    <ol class="mb-0 mt-2">
                        <li>Откройте WhatsApp на телефоне</li>
                        <li>Меню → "Связанные устройства"</li>
                        <li>"Привязать устройство"</li>
                        <li>Отсканируйте этот QR-код</li>
                    </ol>
                </div>
            </div>
        </div>
    `;

    container.classList.add('has-qr');
    startQrExpiryTicker();
}

function startQrExpiryTicker() {
    if (qrExpiryInterval) clearInterval(qrExpiryInterval);
    qrExpiryInterval = setInterval(() => {
        const ttlEl = document.getElementById('qr-ttl');
        const banner = document.getElementById('qr-stale-banner');
        if (!ttlEl || !qrShownAt) return;
        const age = Math.floor((Date.now() - qrShownAt) / 1000);
        const left = Math.max(0, QR_TTL_SECONDS - age);
        if (left > 0) {
            ttlEl.textContent = `Обновится через ~${left}с`;
            ttlEl.className = 'small text-muted';
            if (banner) banner.classList.add('d-none');
        } else {
            ttlEl.textContent = 'Код мог устареть — обновляем…';
            ttlEl.className = 'small text-warning';
            if (banner) banner.classList.remove('d-none');
        }
    }, 1000);
}

function startLiveQRRefresh() {
    if (qrRefreshInterval) clearInterval(qrRefreshInterval);
    qrRefreshInterval = setInterval(async () => {
        try {
            const response = await fetch(`/admin/users/${USER_ID}/qr/check`);
            const result = await response.json();
            if (result.status === 'ready' && result.qr_code) {
                const img = document.getElementById('qr-image');
                if (img && result.qr_code !== currentQRCode) {
                    currentQRCode = result.qr_code;
                    img.src = result.qr_code;
                    qrShownAt = Date.now();
                    const banner = document.getElementById('qr-stale-banner');
                    if (banner) banner.classList.add('d-none');
                }
            } else if (result.status === 'not_ready') {
                const banner = document.getElementById('qr-stale-banner');
                if (banner) {
                    banner.classList.remove('d-none');
                    banner.innerHTML = 'Код устарел — <button class="btn btn-sm btn-warning" data-action="refreshQRCode">Обновить</button>';
                }
            }
        } catch (e) {
            console.error('QR refresh failed:', e);
        }
    }, 15000);
}

function showWaitingForQR() {
    const container = document.getElementById('qr-container');
    container.innerHTML = `
        <div class="py-4">
            <div class="mb-3">
                <div class="spinner-border text-primary" role="status">
                    <span class="visually-hidden">Загрузка...</span>
                </div>
            </div>
            <h6 class="text-primary">Генерация QR-кода...</h6>
            <p class="text-muted">Инициализация WhatsApp Web и создание QR-кода...</p>
            <div class="progress mt-3" style="height: 6px;">
                <div class="progress-bar progress-bar-striped progress-bar-animated"
                     role="progressbar" style="width: 100%"></div>
            </div>
        </div>
    `;
}

function startQRCodeCheck() {
    clearPairingTimers();

    let attempts = 0;
    const maxAttempts = 30; // Максимум 1 минута ожидания

    qrCheckInterval = setInterval(async () => {
        attempts++;
        try {
            const response = await fetch(`/admin/users/${USER_ID}/qr/check`);
            const result = await response.json();

            if (result.pairing_blocked) {
                clearInterval(qrCheckInterval);
                qrCheckInterval = null;
                showError(result.pairing_block_reason || 'Привязка заблокирована WhatsApp. Попробуйте позже.', { pairingReset: true });
            } else if (result.status === 'ready' && result.qr_code) {
                displayQRCode(result.qr_code, result.timestamp);
                clearInterval(qrCheckInterval);
                qrCheckInterval = null;
                startLiveQRRefresh();
                startQRCodeMonitoring();
            } else if (result.status === 'error') {
                clearInterval(qrCheckInterval);
                qrCheckInterval = null;
                showError(result.message || 'Ошибка получения QR-кода');
            } else if (attempts >= maxAttempts) {
                // Тайм-аут
                clearInterval(qrCheckInterval);
                showError('Время ожидания QR-кода истекло. Попробуйте еще раз.');
            } else {
                // Обновляем прогресс
                updateWaitingProgress(attempts, maxAttempts);
            }
        } catch (error) {
            console.error('QR check error:', error);
            if (attempts >= maxAttempts) {
                clearInterval(qrCheckInterval);
                showError('Ошибка получения QR-кода: ' + error.message);
            }
        }
    }, 2000); // Проверяем каждые 2 секунды
}

function updateWaitingProgress(attempts, maxAttempts) {
    const container = document.getElementById('qr-container');
    const progressPercent = (attempts / maxAttempts) * 100;

    container.innerHTML = `
        <div class="py-4">
            <div class="mb-3">
                <div class="spinner-border text-primary" role="status">
                    <span class="visually-hidden">Загрузка...</span>
                </div>
            </div>
            <h6 class="text-primary">Генерация QR-кода... (${attempts}/${maxAttempts})</h6>
            <p class="text-muted">Ожидание подключения к WhatsApp Web...</p>
            <div class="progress mt-3" style="height: 8px;">
                <div class="progress-bar progress-bar-striped progress-bar-animated bg-info"
                     role="progressbar" style="width: ${progressPercent}%"></div>
            </div>
            <small class="text-muted">Осталось попыток: ${maxAttempts - attempts}</small>
        </div>
    `;
}

function startQRCodeMonitoring() {
    let checkCount = 0;
    const maxChecks = 60;

    if (connectionMonitorInterval) clearInterval(connectionMonitorInterval);
    if (progressMonitorInterval) clearInterval(progressMonitorInterval);

    connectionMonitorInterval = setInterval(async () => {
        checkCount++;

        try {
            const response = await fetch(`/admin/users/${USER_ID}/whatsapp/status`);
            const result = await response.json();

            if (result.pairing_stopped) {
                clearPairingTimers();
                showError(result.pairing_stop_reason || 'Привязка остановлена. Начните заново.', { pairingReset: true });
                return;
            }

            if (result.pairing_blocked) {
                clearPairingTimers();
                showError(result.pairing_block_reason || 'Привязка заблокирована WhatsApp. Попробуйте позже.', { pairingReset: true });
                return;
            }

            if (result.whatsapp_connected === true || result.bridge_connected === true) {
                clearPairingTimers();
                showSuccessConnection();

                try {
                    await fetch(`/admin/users/${USER_ID}/whatsapp/update-status`, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ connected: true })
                    });
                } catch (updateError) {
                    console.warn('Failed to update status in database:', updateError);
                }

                setTimeout(() => location.reload(), 3000);
                return;
            }
        } catch (error) {
            console.error('Status check error:', error);
        }

        if (checkCount >= maxChecks) {
            clearPairingTimers();
            showTimeoutMessage();
        }

    }, 5000);

    updateMonitoringProgress(0, maxChecks);

    progressMonitorInterval = setInterval(() => {
        if (checkCount < maxChecks) {
            updateMonitoringProgress(checkCount, maxChecks);
        } else {
            clearInterval(progressMonitorInterval);
            progressMonitorInterval = null;
        }
    }, 5000);
}

function updateMonitoringProgress(current, total) {
    const container = document.getElementById('qr-container');
    const progressElement = container.querySelector('.monitoring-progress');

    if (progressElement) {
        const percentage = (current / total) * 100;
        const remainingTime = Math.ceil((total - current) * 5 / 60); // в минутах

        progressElement.innerHTML = `
            <div class="mt-3">
                <div class="progress" style="height: 6px;">
                    <div class="progress-bar bg-info" role="progressbar"
                         style="width: ${percentage}%"
                         aria-valuenow="${current}"
                         aria-valuemin="0"
                         aria-valuemax="${total}">
                    </div>
                </div>
                <small class="text-muted mt-2 d-block">
                    <i class="fas fa-clock"></i> Ожидание сканирования QR-кода...
                    Осталось ~${remainingTime} мин.
                </small>
            </div>
        `;
    }
}

function showTimeoutMessage() {
    const container = document.getElementById('qr-container');
    container.innerHTML = `
        <div class="py-4">
            <i class="fas fa-clock fa-4x text-warning mb-3"></i>
            <h6 class="text-warning">Время ожидания истекло</h6>
            <p class="text-muted">QR-код не был отсканирован в течение 5 минут.</p>
            <div class="d-flex gap-2 justify-content-center">
                <button class="btn btn-outline-primary" data-action="generateQRCode">
                    <i class="fas fa-refresh"></i> Начать заново
                </button>
                <button class="btn btn-outline-secondary" data-action="reloadPage">
                    <i class="fas fa-sync"></i> Обновить страницу
                </button>
            </div>
        </div>
    `;
}

function showSuccessConnection() {
    const container = document.getElementById('qr-container');
    container.innerHTML = `
        <div class="py-4 fade-in-up">
            <i class="fas fa-check-circle fa-4x text-success mb-3"></i>
            <h5 class="text-success">WhatsApp успешно подключен!</h5>
            <p class="text-muted">Страница будет обновлена автоматически...</p>
            <div class="spinner-border text-success" role="status">
                <span class="visually-hidden">Обновление...</span>
            </div>
        </div>
    `;
}

function showError(message, options) {
    const container = document.getElementById('qr-container');
    const resetButton = options && options.pairingReset ? `
                <button class="btn btn-warning reset-pairing-btn" type="button">
                    <i class="fas fa-broom"></i> Сбросить состояние привязки
                </button>` : '';
    container.innerHTML = `
        <div class="py-4">
            <i class="fas fa-exclamation-triangle fa-4x text-danger mb-3"></i>
            <h6 class="text-danger">Ошибка генерации QR-кода</h6>
            <p class="text-muted" id="qr-error-message"></p>
            <div class="d-flex gap-2 justify-content-center flex-wrap">
                <button class="btn btn-outline-primary" data-action="generateQRCode">
                    <i class="fas fa-retry"></i> Попробовать снова
                </button>
                ${resetButton}
            </div>
        </div>
    `;
    container.querySelector('#qr-error-message').textContent = message;
}

async function resetPairingState() {
    if (!confirm('Состояние привязки будет сброшено: папка сессии WhatsApp удаляется, потребуется новый QR-код. Продолжить?')) {
        return;
    }
    try {
        const response = await fetch(`/admin/users/${USER_ID}/whatsapp/cleanup`, {
            method: 'POST'
        });
        const result = await response.json();
        if (result.status === 'success') {
            generateQRCode();
        } else {
            showError(result.message || 'Не удалось сбросить состояние привязки.', { pairingReset: true });
        }
    } catch (error) {
        showError('Ошибка сброса состояния привязки: ' + error.message, { pairingReset: true });
    }
}

function animateProgressBar() {
    const progressBar = document.querySelector('#qr-progress .progress-bar');
    if (progressBar) {
        let progress = 0;
        const interval = setInterval(() => {
            progress += 10;
            progressBar.style.width = progress + '%';
            if (progress >= 100) {
                clearInterval(interval);
                progressBar.style.width = '100%';
                progressBar.textContent = 'Готово!';
            }
        }, 200);
    }
}

async function requestPairingCode() {
    const phoneInput = document.getElementById('pair-phone-input');
    const resultEl = document.getElementById('pair-code-result');
    if (!resultEl) return;
    const phone = (phoneInput && phoneInput.value || '').trim();
    if (!phone) {
        resultEl.innerHTML = '<div class="alert alert-warning">Укажите номер телефона (E.164, например 9725…)</div>';
        return;
    }
    resultEl.innerHTML = '<div class="text-muted"><i class="fas fa-spinner fa-spin"></i> Запрашиваем код…</div>';
    try {
        const response = await fetch(`/admin/users/${USER_ID}/pair-code`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ phone }),
        });
        const result = await response.json();
        if (result.status === 'success' && result.code) {
            const pretty = String(result.code).replace(/(.{4})/g, '$1 ').trim();
            resultEl.innerHTML = `
                <div class="alert alert-success">
                    <div class="display-6 fw-bold mb-2">${escapeHtml(pretty)}</div>
                    <p class="mb-0">В WhatsApp: Связанные устройства → Связать по номеру телефона → введите этот код</p>
                </div>
            `;
            startQRCodeMonitoring();
        } else {
            resultEl.innerHTML = `<div class="alert alert-danger">${escapeHtml(result.message || 'Не удалось получить код')}</div>`;
        }
    } catch (e) {
        resultEl.innerHTML = `<div class="alert alert-danger">${escapeHtml(e.message)}</div>`;
    }
}

async function refreshQRCode() {
    await generateQRCode();
}

function downloadQRCode() {
    if (currentQRCode) {
        const link = document.createElement('a');
        link.href = currentQRCode;
        link.download = `whatsapp_qr_code_user_${USER_ID}_${Date.now()}.png`;
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);

        // Показываем уведомление
        showToast('QR-код скачан успешно!', 'success');
    } else {
        showToast('Сначала сгенерируйте QR-код', 'warning');
    }
}

// Имена уже отслеживаемых чатов: chat_id -> отображаемое имя
const monitoredChatNames = pageData.monitored_chat_names || {};

// Содержимое дайджестов: digest id -> текст. Заполняется при рендере истории,
// чтобы текст никогда не попадал в HTML-атрибуты или inline-обработчики.
const digestContentById = new Map();

// Делегированные обработчики: данные читаются из data-атрибутов, а не из
// inline-обработчиков с интерполяцией.
document.addEventListener('click', function (event) {
    const editChatBtn = event.target.closest('.edit-chat-name-btn');
    if (editChatBtn) {
        editChatName(editChatBtn.dataset.chatId, editChatBtn.dataset.currentName || '');
        return;
    }
    const viewDigestBtn = event.target.closest('.view-digest-btn');
    if (viewDigestBtn) {
        viewDigestContent(viewDigestBtn.dataset.digestId);
        return;
    }
    const cleanupBtn = event.target.closest('.manual-cleanup-btn');
    if (cleanupBtn) {
        runManualCleanup(cleanupBtn);
        return;
    }
    const resetBtn = event.target.closest('.reset-pairing-btn');
    if (resetBtn) {
        resetPairingState();
    }
});

// data-action="reloadPage" resolves on window; location.reload itself is not a
// top-level function name.
function reloadPage() {
    window.location.reload();
}

// Подтверждение перед отправкой формы: текст берётся из data-confirm самой
// формы (раньше это был inline-обработчик confirm() на кнопке).
document.addEventListener('submit', function (event) {
    const form = event.target.closest('form[data-confirm]');
    if (form && !confirm(form.dataset.confirm)) {
        event.preventDefault();
    }
});

// Остальные функции...
async function loadAvailableChats() {
    const container = document.getElementById('available-chats-container');
    container.innerHTML = '<div class="text-center py-3"><i class="fas fa-spinner fa-spin"></i> Загрузка чатов...</div>';

    try {
        const response = await fetch(`/admin/users/${USER_ID}/chats`);
        const result = await response.json();

        if (result.status === 'success' && result.chats.length > 0) {
            let html = '<div class="mb-3"><h6>Доступные чаты:</h6></div>';

            result.chats.forEach(chat => {
                // Fix: Convert isGroup boolean to type string
                const chatType = chat.isGroup ? 'group' : 'private';
                const icon = chatType === 'group' ? 'fa-users' : 'fa-user';
                const badgeClass = chatType === 'group' ? 'bg-primary' : 'bg-success';
                const badgeText = chatType === 'group' ? 'Группа' : 'Личный';
                const monitoredName = monitoredChatNames[chat.id];
                const isMonitored = monitoredName !== undefined;

                html += `
                    <div class="d-flex justify-content-between align-items-center border rounded p-2 mb-2">
                        <div class="d-flex align-items-center">
                            <i class="fas ${icon} me-2"></i>
                            <div>
                                <strong>${escapeHtml(chat.name)}</strong>
                                ${isMonitored && monitoredName !== chat.name ? `<br><small class="text-muted">отслеживается как «${escapeHtml(monitoredName)}»</small>` : ''}
                                <br><small class="text-muted">${escapeHtml(chat.id)}</small>
                            </div>
                        </div>
                        <div class="d-flex align-items-center">
                            <span class="badge ${badgeClass} me-2">${badgeText}</span>
                            ${isMonitored ? `
                            <button class="btn btn-sm btn-outline-secondary" disabled>
                                ✓ Добавлен
                            </button>` : `
                            <button class="btn btn-sm btn-outline-success add-chat-btn"
                                    data-chat-id="${encodeURIComponent(chat.id)}"
                                    data-chat-name="${encodeURIComponent(chat.name)}"
                                    data-chat-type="${chatType}">
                                <i class="fas fa-plus"></i> Добавить
                            </button>`}
                        </div>
                    </div>
                `;
            });

            container.innerHTML = html;
            // Attach click handlers safely after rendering
            const buttons = container.querySelectorAll('.add-chat-btn');
            buttons.forEach(btn => {
                btn.addEventListener('click', () => {
                    const chatId = decodeURIComponent(btn.getAttribute('data-chat-id'));
                    const chatName = decodeURIComponent(btn.getAttribute('data-chat-name'));
                    const chatTypeVal = btn.getAttribute('data-chat-type');
                    addChatToMonitoring(chatId, chatName, chatTypeVal);
                });
            });
        } else if (result.status === 'success' && result.chats.length === 0) {
            container.innerHTML = '<div class="text-center py-3"><i class="fas fa-info-circle text-muted"></i><p class="text-muted">Чатов не найдено</p></div>';
        } else {
            container.innerHTML = `<div class="alert alert-danger"><i class="fas fa-exclamation-circle"></i> ${escapeHtml(result.message)}</div>`;
        }
    } catch (error) {
        container.innerHTML = `<div class="alert alert-danger"><i class="fas fa-exclamation-circle"></i> Ошибка загрузки: ${escapeHtml(error.message)}</div>`;
    }
}

function addChatToMonitoring(chatId, chatName, chatType) {
    const form = document.createElement('form');
    form.method = 'POST';
    form.action = `/admin/users/${USER_ID}/chats/add`;

    const chatIdInput = document.createElement('input');
    chatIdInput.type = 'hidden';
    chatIdInput.name = 'chat_id';
    chatIdInput.value = chatId;

    const chatNameInput = document.createElement('input');
    chatNameInput.type = 'hidden';
    chatNameInput.name = 'chat_name';
    chatNameInput.value = chatName;

    const chatTypeInput = document.createElement('input');
    chatTypeInput.type = 'hidden';
    chatTypeInput.name = 'chat_type';
    chatTypeInput.value = chatType;

    form.appendChild(chatIdInput);
    form.appendChild(chatNameInput);
    form.appendChild(chatTypeInput);

    document.body.appendChild(form);
    form.submit();
}

async function checkWhatsAppStatus() {
    try {
        const response = await fetch(`/admin/system/status`);
        const result = await response.json();

        if (result.bridge.status === 'ok') {
            alert(`Статус системы: Онлайн\nАктивных клиентов: ${result.bridge.clients}`);
        } else {
            alert('Система офлайн или есть проблемы с подключением');
        }
    } catch (error) {
        alert('Ошибка проверки статуса: ' + error.message);
    }
}

// Функция для немедленной генерации дайджеста
async function generateImmediateDigest(userId) {
    const button = document.getElementById('generate-digest-btn');

    // Блокируем кнопку и показываем процесс
    button.disabled = true;
    button.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Генерация дайджеста...';

    try {
        const response = await fetch(`/admin/users/${userId}/digest/generate`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            }
        });

        const result = await response.json();

        if (result.status === 'success' && result.outcome === 'sent') {
            showToast(result.message, 'success');
            button.innerHTML = '<i class="fas fa-check"></i> Дайджест отправлен!';

            // Возвращаем кнопку в исходное состояние через 3 секунды
            setTimeout(() => {
                button.disabled = false;
                button.innerHTML = '<i class="fas fa-bolt"></i> Сформировать дайджест';
            }, 3000);
        } else if (result.status === 'skipped' || result.outcome === 'skipped') {
            showToast(result.message, 'warning');
            button.disabled = false;
            button.innerHTML = '<i class="fas fa-bolt"></i> Сформировать дайджест';
        } else {
            showToast('Ошибка: ' + result.message, 'danger');
            button.disabled = false;
            button.innerHTML = '<i class="fas fa-bolt"></i> Сформировать дайджест';
        }
    } catch (error) {
        showToast('Ошибка генерации дайджеста: ' + error.message, 'danger');
        button.disabled = false;
        button.innerHTML = '<i class="fas fa-bolt"></i> Сформировать дайджест';
    }
}

// Функции для работы с системными настройками
async function loadCleanupSettings() {
    try {
        const response = await fetch(`/admin/users/${USER_ID}/cleanup-settings`);
        const result = await response.json();

        if (result.status === 'success') {
            const settings = result.settings;

            // Заполняем форму текущими настройками
            document.getElementById('max_message_age_hours').value = settings.max_message_age_hours;
            document.getElementById('min_importance_level').value = settings.min_importance_level;
            document.getElementById('urgent_notifications').checked = settings.urgent_notifications;
        }
    } catch (error) {
        console.error('Error loading cleanup settings:', error);
        showToast('Ошибка загрузки системных настроек', 'danger');
    }
}

async function saveCleanupSettings(event) {
    event.preventDefault();

    const form = event.target;
    const formData = new FormData(form);
    const submitBtn = form.querySelector('button[type="submit"]');

    submitBtn.disabled = true;
    submitBtn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Сохранение...';

    try {
        const response = await fetch(`/admin/users/${USER_ID}/cleanup-settings`, {
            method: 'POST',
            body: formData
        });

        const result = await response.json();

        if (result.status === 'success') {
            showToast('Системные настройки сохранены успешно', 'success');
            const modal = bootstrap.Modal.getInstance(document.getElementById('cleanupSettingsModal'));
            modal.hide();
        } else {
            showToast('Ошибка сохранения системных настроек: ' + result.message, 'danger');
        }
    } catch (error) {
        showToast('Ошибка сохранения системных настроек: ' + error.message, 'danger');
    } finally {
        submitBtn.disabled = false;
        submitBtn.innerHTML = '<i class="fas fa-save"></i> Сохранить системные настройки';
    }
}

async function runManualCleanup(button) {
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

            showToast(
                `Очистка завершена! Удалено: ${messages_deleted} сообщений, ${digests_deleted} дайджестов, ${logs_deleted} логов`,
                'success'
            );
        } else {
            showToast('Ошибка очистки: ' + result.message, 'danger');
        }
    } catch (error) {
        showToast('Ошибка выполнения очистки: ' + error.message, 'danger');
    } finally {
        button.disabled = false;
        button.innerHTML = originalText;
    }
}

async function loadDigestsHistory() {
    const contentDiv = document.getElementById('digestsHistoryContent');

    try {
        const response = await fetch(`/admin/users/${USER_ID}/digests`);

        if (!response.ok) {
            throw new Error(`HTTP ${response.status}: ${response.statusText}`);
        }

        const result = await response.json();

        if (result.status === 'success') {
            const digests = result.digests;

            if (digests.length === 0) {
                contentDiv.innerHTML = `
                    <div class="text-center py-4">
                        <i class="fas fa-info-circle fa-3x text-muted mb-3"></i>
                        <h6 class="text-muted">Дайджесты еще не создавались</h6>
                        <p class="text-muted">Первый дайджест появится после обработки важных сообщений</p>
                    </div>
                `;
            } else {
                let html = `
                    <div class="mb-3">
                        <div class="alert alert-info">
                            <i class="fas fa-info-circle"></i>
                            <strong>История дайджестов пользователя ${escapeHtml(USERNAME)}</strong><br>
                            Всего дайджестов: <strong>${result.total}</strong>
                        </div>
                    </div>
                    <div class="row">
                `;

                digestContentById.clear();
                digests.forEach((digest, index) => {
                    const date = new Date(digest.created_at).toLocaleString('ru-RU');
                    const sent = digest.telegram_sent || digest.whatsapp_sent;
                    const status = sent ? 'success' : 'danger';
                    const statusIcon = sent ? 'check-circle' : 'times-circle';
                    const statusText = sent ? 'Отправлен' : 'Не отправлен';

                    digestContentById.set(String(digest.id), digest.digest_content || '');
                    html += `
                        <div class="col-md-6 mb-3">
                            <div class="card border-${status}">
                                <div class="card-header bg-${status} text-white">
                                    <div class="d-flex justify-content-between align-items-center">
                                        <h6 class="mb-0">Дайджест #${digest.id}</h6>
                                        <i class="fas fa-${statusIcon}"></i>
                                    </div>
                                </div>
                                <div class="card-body">
                                    <div class="mb-2">
                                        <strong>Дата:</strong> ${date}
                                    </div>
                                    <div class="mb-2">
                                        <strong>Сообщений:</strong> ${digest.message_count}
                                    </div>
                                    <div class="mb-2">
                                        <strong>Статус:</strong>
                                        <span class="badge bg-${status}">${statusText}</span>
                                    </div>
                                    <div class="mt-3">
                                        <button class="btn btn-sm btn-outline-primary view-digest-btn" data-digest-id="${digest.id}">
                                            <i class="fas fa-eye"></i> Просмотреть содержимое
                                        </button>
                                    </div>
                                </div>
                            </div>
                        </div>
                    `;
                });

                html += '</div>';
                contentDiv.innerHTML = html;
            }
        } else {
            const errorMessage = result.message || 'Неизвестная ошибка';
            contentDiv.innerHTML = `
                <div class="alert alert-danger">
                    <i class="fas fa-exclamation-triangle"></i>
                    <strong>Ошибка загрузки дайджестов:</strong> ${escapeHtml(errorMessage)}
                </div>
            `;
        }
    } catch (error) {
        console.error('Error loading digests:', error);
        contentDiv.innerHTML = `
            <div class="alert alert-danger">
                <i class="fas fa-exclamation-triangle"></i>
                <strong>Ошибка загрузки дайджестов:</strong> ${escapeHtml(error.message)}
            </div>
        `;
    }
}

function viewDigestContent(digestId) {
    const modal = new bootstrap.Modal(document.getElementById('digestContentModal'));
    document.getElementById('digestContentTitle').textContent = `Содержимое дайджеста #${digestId}`;
    document.getElementById('digestContentBody').textContent =
        digestContentById.get(String(digestId)) || '';
    modal.show();
}

// Функции для управления настройками каналов
function toggleChannelSettings() {
    const preferenceSelect = document.getElementById('digest_preference_id');
    const selectedOption = preferenceSelect.options[preferenceSelect.selectedIndex];
    const preferenceName = selectedOption.text.toLowerCase();

    const telegramSettings = document.getElementById('telegram-settings');
    const whatsappSettings = document.getElementById('whatsapp-settings');

    // Скрываем все настройки
    telegramSettings.style.display = 'none';
    whatsappSettings.style.display = 'none';

    // Показываем нужные настройки
    if (preferenceName.includes('telegram')) {
        telegramSettings.style.display = 'block';
    } else if (preferenceName.includes('whatsapp')) {
        whatsappSettings.style.display = 'block';
    }
}

function addPhone() {
    const phonesList = document.getElementById('whatsapp-phones-list');
    const phoneItem = document.createElement('div');
    phoneItem.className = 'd-flex align-items-center mb-2 phone-item';
    phoneItem.innerHTML = `
        <input type="text" class="form-control me-2" name="phone_numbers"
               placeholder="+1234567890" aria-label="Номер телефона">
        <input type="text" class="form-control me-2" name="phone_display_names"
               placeholder="Отображаемое имя" aria-label="Отображаемое имя">
        <button type="button" class="btn btn-outline-danger btn-sm" data-action="removePhone" title="Удалить номер" aria-label="Удалить номер">
            <i class="fas fa-trash"></i>
        </button>
    `;
    phonesList.appendChild(phoneItem);
}

function removePhone(button) {
    const phoneItem = button.closest('.phone-item');
    phoneItem.remove();
}

// Инициализация при загрузке страницы
document.addEventListener('DOMContentLoaded', function() {
    // Загружаем системные настройки при открытии модального окна
    document.getElementById('cleanupSettingsModal').addEventListener('show.bs.modal', loadCleanupSettings);

    // Обработчик отправки формы системных настроек
    document.getElementById('cleanupSettingsForm').addEventListener('submit', saveCleanupSettings);

    // Инициализируем настройки каналов при загрузке
    toggleChannelSettings();

    // Показываем результат добавления чата из query-параметра
    const msgParam = new URLSearchParams(window.location.search).get('msg');
    if (msgParam) {
        const msgToasts = {
            'added': ['Чат добавлен', 'success'],
            'reactivated': ['Чат снова активен', 'success'],
            'exists': ['Этот чат уже отслеживается', 'info']
        };
        const toastData = msgToasts[msgParam];
        if (toastData) {
            showToast(toastData[0], toastData[1]);
        }
        // Убираем msg из URL, чтобы F5 не повторял уведомление
        history.replaceState({}, '', window.location.pathname);
    }
});

// Cleanup intervals при уходе со страницы
window.addEventListener('beforeunload', () => {
    clearPairingTimers();
});

// Функция для редактирования названия чата
function editChatName(chatId, currentName) {
    const modal = new bootstrap.Modal(document.getElementById('editChatNameModal'));
    const form = document.getElementById('editChatNameForm');
    const input = document.getElementById('custom_chat_name');

    // Устанавливаем текущее значение
    input.value = currentName;

    // Обновляем action формы
    form.action = `/admin/users/${USER_ID}/chats/${chatId}/rename`;

    // Показываем модальное окно
    modal.show();
}

const SETTINGS_ERROR_MESSAGES = {
    invalid_interval: 'Недопустимый интервал дайджеста.',
    invalid_phone: 'Некорректный номер телефона — используйте международный формат, например +9725XXXXXXXX.',
    invalid_preference: 'Недопустимый способ доставки дайджестов.'
};

function showDismissibleAlert(type, message) {
    const alertEl = document.createElement('div');
    alertEl.className = `alert alert-${type} alert-dismissible fade show`;
    alertEl.setAttribute('role', 'alert');
    const text = document.createElement('span');
    text.textContent = message;
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'btn-close';
    closeBtn.setAttribute('data-bs-dismiss', 'alert');
    alertEl.appendChild(text);
    alertEl.appendChild(closeBtn);
    const container = document.querySelector('.container-fluid');
    (container || document.body).prepend(alertEl);
}

function handleSettingsErrorParam() {
    const code = new URLSearchParams(window.location.search).get('error');
    if (!code) return;
    showDismissibleAlert('danger', SETTINGS_ERROR_MESSAGES[code] || 'Не удалось сохранить настройки. Проверьте данные и попробуйте ещё раз.');
    const modalEl = document.getElementById('settingsModal');
    if (modalEl && window.bootstrap) {
        new bootstrap.Modal(modalEl).show();
    }
    history.replaceState({}, '', window.location.pathname);
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', handleSettingsErrorParam);
} else {
    handleSettingsErrorParam();
}

// Обработчик отправки формы редактирования названия чата
document.addEventListener('DOMContentLoaded', function() {
    document.getElementById('editChatNameForm').addEventListener('submit', function(e) {
        e.preventDefault();

        const formData = new FormData(this);
        const chatId = this.action.split('/').pop();

        fetch(this.action, {
            method: 'POST',
            body: formData
        }).then(response => {
            if (response.ok) {
                // Закрываем модальное окно
                bootstrap.Modal.getInstance(document.getElementById('editChatNameModal')).hide();
                // Перезагружаем страницу для отображения изменений
                window.location.reload();
            } else {
                alert('Ошибка при сохранении названия чата');
            }
        }).catch(error => {
            console.error('Error:', error);
            alert('Ошибка при сохранении названия чата');
        });
    });
});
