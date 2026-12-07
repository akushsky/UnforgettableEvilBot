let currentUserId = null;
let currentQRCode = null;
let qrCheckInterval = null;
let qrRefreshInterval = null;
let qrExpiryInterval = null;
let connectionMonitorInterval = null;
let qrShownAt = null;
const QR_TTL_SECONDS = 20;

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

// Делегированные обработчики: id и имя пользователя читаются из data-атрибутов,
// а не из inline-обработчиков с интерполяцией.
document.addEventListener('click', function (event) {
    const connectBtn = event.target.closest('.connect-whatsapp-btn');
    if (connectBtn) {
        connectWhatsApp(Number(connectBtn.dataset.userId), connectBtn);
        return;
    }
    const retryBtn = event.target.closest('.retry-connect-btn');
    if (retryBtn) {
        connectWhatsApp(currentUserId, retryBtn);
        return;
    }
    const suspendBtn = event.target.closest('.suspend-user-btn');
    if (suspendBtn) {
        suspendUser(Number(suspendBtn.dataset.userId), suspendBtn.dataset.username || '');
        return;
    }
    const resumeBtn = event.target.closest('.resume-user-btn');
    if (resumeBtn) {
        resumeUser(Number(resumeBtn.dataset.userId), resumeBtn.dataset.username || '');
        return;
    }
    const resetBtn = event.target.closest('.reset-pairing-btn');
    if (resetBtn) {
        resetPairingState();
    }
});

function clearPairingTimers() {
    if (qrCheckInterval) { clearInterval(qrCheckInterval); qrCheckInterval = null; }
    if (qrRefreshInterval) { clearInterval(qrRefreshInterval); qrRefreshInterval = null; }
    if (qrExpiryInterval) { clearInterval(qrExpiryInterval); qrExpiryInterval = null; }
    if (connectionMonitorInterval) { clearInterval(connectionMonitorInterval); connectionMonitorInterval = null; }
}

function togglePassword() {
    const passwordInput = document.getElementById('password');
    const passwordIcon = document.getElementById('passwordIcon');

    if (passwordInput.type === 'password') {
        passwordInput.type = 'text';
        passwordIcon.classList.remove('fa-eye');
        passwordIcon.classList.add('fa-eye-slash');
    } else {
        passwordInput.type = 'password';
        passwordIcon.classList.remove('fa-eye-slash');
        passwordIcon.classList.add('fa-eye');
    }
}

async function connectWhatsApp(userId, button) {
    currentUserId = userId;
    const originalContent = button ? button.innerHTML : null;

    if (button) {
        button.disabled = true;
        button.innerHTML = '<i class="fas fa-spinner fa-spin"></i>';
    }

    clearPairingTimers();

    const qrModal = new bootstrap.Modal(document.getElementById('qrModal'));
    qrModal.show();

    const container = document.getElementById('qr-container');
    container.innerHTML = `
        <div class="py-4" id="qr-placeholder">
            <i class="fas fa-spinner fa-spin fa-3x text-primary mb-3"></i>
            <h5>Инициализация WhatsApp клиента...</h5>
            <p class="text-muted">Подождите, генерируем QR-код</p>
        </div>
    `;
    const pairResult = document.getElementById('pair-code-result');
    if (pairResult) pairResult.innerHTML = '';

    const progressBar = document.getElementById('qr-progress');
    progressBar.style.display = 'block';
    animateProgressBar();

    try {
        const response = await fetch(`/admin/users/${userId}/qr`);
        const result = await response.json();

        if (result.status === 'success' && result.qr_code) {
            displayQRCode(result.qr_code, result.timestamp);
            startLiveQRRefresh();
            startQRCodeMonitoring();
        } else if (result.pairing_blocked) {
            showError(result.pairing_block_reason || 'Привязка заблокирована WhatsApp. Попробуйте позже.', { pairingReset: true });
        } else if (result.status === 'pending' || result.status === 'success') {
            showWaitingForQR();
            startQRCodeCheck();
        } else {
            showError(result.message);
        }
    } catch (error) {
        showError('Ошибка подключения: ' + error.message);
    } finally {
        progressBar.style.display = 'none';
        if (button) {
            button.disabled = false;
            button.innerHTML = originalContent;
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
            <div class="d-flex gap-2 justify-content-center flex-wrap mb-3">
                <button class="btn btn-outline-success btn-sm" data-action="refreshQRCode" title="Обновить QR-код">
                    <i class="fas fa-sync"></i> Обновить
                </button>
                <button class="btn btn-outline-primary btn-sm" data-action="downloadQRCode" title="Скачать QR-код">
                    <i class="fas fa-download"></i> Скачать
                </button>
            </div>

            <div class="alert alert-info">
                <i class="fas fa-mobile-alt"></i> <strong>Инструкция:</strong>
                <ol class="mb-0 mt-2">
                    <li>Откройте WhatsApp на телефоне</li>
                    <li>Меню → "Связанные устройства"</li>
                    <li>"Привязать устройство"</li>
                    <li>Отсканируйте этот QR-код</li>
                </ol>
            </div>
        </div>
    `;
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
        if (!currentUserId) return;
        try {
            const response = await fetch(`/admin/users/${currentUserId}/qr/check`);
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
            <i class="fas fa-hourglass-half fa-3x text-warning mb-3"></i>
            <h5>Ожидание QR-кода...</h5>
            <p class="text-muted">QR-код генерируется, подождите несколько секунд</p>
        </div>
    `;
}

function showError(message, options) {
    clearPairingTimers();
    const container = document.getElementById('qr-container');
    const resetButton = options && options.pairingReset ? `
                <button class="btn btn-warning reset-pairing-btn" type="button">
                    <i class="fas fa-broom"></i> Сбросить состояние привязки
                </button>` : '';
    container.innerHTML = `
        <div class="py-4">
            <i class="fas fa-exclamation-triangle fa-3x text-danger mb-3"></i>
            <h5>Ошибка</h5>
            <p class="text-danger" id="qr-error-message"></p>
            <div class="d-flex gap-2 justify-content-center flex-wrap">
                <button class="btn btn-primary retry-connect-btn" type="button">
                    <i class="fas fa-redo"></i> Начать заново
                </button>
                ${resetButton}
            </div>
        </div>
    `;
    container.querySelector('#qr-error-message').textContent = message;
}

async function resetPairingState() {
    if (!currentUserId) return;
    if (!confirm('Состояние привязки будет сброшено: папка сессии WhatsApp удаляется, потребуется новый QR-код. Продолжить?')) {
        return;
    }
    try {
        const response = await fetch(`/admin/users/${currentUserId}/whatsapp/cleanup`, {
            method: 'POST'
        });
        const result = await response.json();
        if (result.status === 'success') {
            connectWhatsApp(currentUserId);
        } else {
            showError(result.message || 'Не удалось сбросить состояние привязки.', { pairingReset: true });
        }
    } catch (error) {
        showError('Ошибка сброса состояния привязки: ' + error.message, { pairingReset: true });
    }
}

function startQRCodeCheck() {
    if (qrCheckInterval) clearInterval(qrCheckInterval);

    let attempts = 0;
    const maxAttempts = 30;

    qrCheckInterval = setInterval(async () => {
        attempts++;
        try {
            const response = await fetch(`/admin/users/${currentUserId}/qr/check`);
            const result = await response.json();

            if (result.pairing_blocked) {
                clearInterval(qrCheckInterval);
                qrCheckInterval = null;
                showError(result.pairing_block_reason || 'Привязка заблокирована WhatsApp. Попробуйте позже.', { pairingReset: true });
            } else if (result.status === 'ready' && result.qr_code) {
                clearInterval(qrCheckInterval);
                qrCheckInterval = null;
                displayQRCode(result.qr_code, result.timestamp);
                startLiveQRRefresh();
                startQRCodeMonitoring();
            } else if (result.status === 'error') {
                clearInterval(qrCheckInterval);
                qrCheckInterval = null;
                showError(result.message || 'Ошибка получения QR-кода');
            } else if (attempts >= maxAttempts) {
                clearInterval(qrCheckInterval);
                qrCheckInterval = null;
                showError('Время ожидания QR-кода истекло. Попробуйте еще раз.');
            }
        } catch (error) {
            console.error('Error checking QR code:', error);
            if (attempts >= maxAttempts) {
                clearInterval(qrCheckInterval);
                qrCheckInterval = null;
                showError('Ошибка получения QR-кода: ' + error.message);
            }
        }
    }, 2000);
}

function startQRCodeMonitoring() {
    if (connectionMonitorInterval) clearInterval(connectionMonitorInterval);
    let attempts = 0;
    const maxAttempts = 36;

    connectionMonitorInterval = setInterval(async () => {
        attempts++;
        try {
            const response = await fetch(`/admin/users/${currentUserId}/whatsapp/status`);
            if (!response.ok) {
                clearPairingTimers();
                showError('Ошибка проверки статуса WhatsApp (HTTP ' + response.status + ')');
                return;
            }
            const userData = await response.json();

            if (userData.pairing_stopped) {
                clearPairingTimers();
                showError(userData.pairing_stop_reason || 'Привязка остановлена. Начните заново.', { pairingReset: true });
                return;
            }

            if (userData.pairing_blocked) {
                clearPairingTimers();
                showError(userData.pairing_block_reason || 'Привязка заблокирована WhatsApp. Попробуйте позже.', { pairingReset: true });
                return;
            }

            if (userData.whatsapp_connected === true || userData.bridge_connected === true) {
                clearPairingTimers();
                showConnectionSuccess();
                setTimeout(() => location.reload(), 3000);
            } else if (attempts >= maxAttempts) {
                clearPairingTimers();
                showError('Время ожидания подключения WhatsApp истекло. Начните заново.');
            }
        } catch (error) {
            console.error('Error monitoring connection:', error);
            if (attempts >= maxAttempts) {
                clearPairingTimers();
                showError('Ошибка проверки статуса: ' + error.message);
            }
        }
    }, 5000);
}

function showConnectionSuccess() {
    const container = document.getElementById('qr-container');
    container.innerHTML = `
        <div class="py-4">
            <i class="fas fa-check-circle fa-4x text-success mb-3"></i>
            <h5 class="text-success">WhatsApp подключен успешно!</h5>
            <p class="text-muted">Страница перезагрузится через несколько секунд</p>
        </div>
    `;
    const pairResult = document.getElementById('pair-code-result');
    if (pairResult) {
        pairResult.innerHTML = '<div class="alert alert-success">WhatsApp подключен успешно!</div>';
    }
}

function refreshQRCode() {
    connectWhatsApp(currentUserId);
}

async function requestPairingCode() {
    if (!currentUserId) {
        alert('Сначала откройте подключение для пользователя');
        return;
    }
    const phoneInput = document.getElementById('pair-phone-input');
    const resultEl = document.getElementById('pair-code-result');
    const phone = (phoneInput && phoneInput.value || '').trim();
    if (!phone) {
        resultEl.innerHTML = '<div class="alert alert-warning">Укажите номер телефона (E.164, например 9725…)</div>';
        return;
    }
    resultEl.innerHTML = '<div class="text-muted"><i class="fas fa-spinner fa-spin"></i> Запрашиваем код…</div>';
    try {
        const response = await fetch(`/admin/users/${currentUserId}/pair-code`, {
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

function downloadQRCode() {
    if (currentQRCode) {
        const link = document.createElement('a');
        link.download = `whatsapp-qr-user-${currentUserId}.png`;
        link.href = currentQRCode;
        link.click();
    }
}

function animateProgressBar() {
    const progressBar = document.querySelector('#qr-progress .progress-bar');
    if (!progressBar) return;

    let progress = 0;
    const interval = setInterval(() => {
        progress += Math.random() * 15;
        if (progress >= 90) {
            clearInterval(interval);
            progress = 90;
        }
        progressBar.style.width = progress + '%';
    }, 200);
}

document.getElementById('qrModal').addEventListener('hidden.bs.modal', function () {
    clearPairingTimers();
});

async function suspendUser(userId, username) {
    if (!confirm(`Вы уверены, что хотите приостановить пользователя "${username}"?\n\nПриостановленный пользователь не сможет получать дайджесты.`)) {
        return;
    }

    try {
        const response = await fetch(`/admin/users/${userId}/suspend`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
            }
        });

        if (response.ok) {
            showToast(`Пользователь "${username}" успешно приостановлен`, 'success');
            setTimeout(() => location.reload(), 1500);
        } else {
            const error = await response.json();
            showToast(`Ошибка при приостановке пользователя: ${error.detail}`, 'danger');
        }
    } catch (error) {
        console.error('Error suspending user:', error);
        showToast('Ошибка при приостановке пользователя', 'danger');
    }
}

async function resumeUser(userId, username) {
    if (!confirm(`Вы уверены, что хотите возобновить пользователя "${username}"?\n\nПользователь снова сможет получать дайджесты.`)) {
        return;
    }

    try {
        const response = await fetch(`/admin/users/${userId}/resume`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
            }
        });

        if (response.ok) {
            showToast(`Пользователь "${username}" успешно возобновлен`, 'success');
            setTimeout(() => location.reload(), 1500);
        } else {
            const error = await response.json();
            showToast(`Ошибка при возобновлении пользователя: ${error.detail}`, 'danger');
        }
    } catch (error) {
        console.error('Error resuming user:', error);
        showToast('Ошибка при возобновлении пользователя', 'danger');
    }
}

const CREATE_ERROR_MESSAGES = {
    invalid_username: 'Недопустимое имя пользователя — проверьте длину и допустимые символы.',
    invalid_email: 'Некорректный email адрес.',
    weak_password: 'Слишком слабый пароль — придумайте более сложный (минимум 8 символов).',
    exists: 'Пользователь с таким именем или email уже существует.'
};

function handleCreateErrorParam() {
    const code = new URLSearchParams(window.location.search).get('error');
    if (!code) return;
    showToast(CREATE_ERROR_MESSAGES[code] || 'Не удалось создать пользователя. Проверьте данные и попробуйте ещё раз.', 'danger');
    const modalEl = document.getElementById('createUserModal');
    if (modalEl && window.bootstrap) {
        new bootstrap.Modal(modalEl).show();
    }
    history.replaceState({}, '', window.location.pathname);
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', handleCreateErrorParam);
} else {
    handleCreateErrorParam();
}
