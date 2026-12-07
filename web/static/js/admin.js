// data-action dispatcher: elements declare data-action="functionName" and may
// carry data-args='[1, "x"]' — a JSON array of static literal arguments. A
// data-action element without data-args is passed itself as the only argument.
// This replaces inline on* handlers so a strict script-src CSP can hold.
function dispatchDataAction(event) {
    const el =
        event.target && event.target.closest
            ? event.target.closest('[data-action]')
            : null;
    if (!el) {
        return;
    }
    const fn = window[el.dataset.action];
    if (typeof fn !== 'function') {
        return;
    }
    let args = [el];
    if (el.dataset.args !== undefined) {
        try {
            args = JSON.parse(el.dataset.args);
        } catch (error) {
            console.error('data-action: invalid data-args JSON', error);
            return;
        }
        if (!Array.isArray(args)) {
            args = [el];
        }
    }
    fn.apply(null, args);
}

document.addEventListener('click', dispatchDataAction);
document.addEventListener('change', dispatchDataAction);

// Shared toast notifications: text only — the message is always assigned via
// textContent, never through innerHTML.
function showToast(message, type = 'info') {
    const toastElement = document.createElement('div');
    toastElement.className = `toast align-items-center text-white bg-${type}`;
    toastElement.setAttribute('role', 'alert');

    const flex = document.createElement('div');
    flex.className = 'd-flex';

    const body = document.createElement('div');
    body.className = 'toast-body';
    body.textContent = message;

    const closeButton = document.createElement('button');
    closeButton.type = 'button';
    closeButton.className = 'btn-close btn-close-white me-2 m-auto';
    closeButton.setAttribute('data-bs-dismiss', 'toast');
    closeButton.setAttribute('aria-label', 'Закрыть');

    flex.appendChild(body);
    flex.appendChild(closeButton);
    toastElement.appendChild(flex);

    let container = document.getElementById('toast-container');
    if (!container) {
        container = document.createElement('div');
        container.id = 'toast-container';
        container.className = 'toast-container position-fixed top-0 end-0 p-3';
        container.style.zIndex = '1060';
        document.body.appendChild(container);
    }
    container.appendChild(toastElement);

    const toast = new bootstrap.Toast(toastElement, { delay: 5000 });
    toast.show();

    toastElement.addEventListener('hidden.bs.toast', () => {
        toastElement.remove();
    });
}

// Admin panel JavaScript functionality
class AdminPanel {
    constructor() {
        this.init();
    }

    init() {
        this.setupEventListeners();
        this.startStatusUpdates();
    }

    setupEventListeners() {
        document.addEventListener('DOMContentLoaded', () => {
            this.updateSystemStatus();
        });

        this.setupFormValidations();
        this.setupToastNotifications();
    }

    async updateSystemStatus() {
        try {
            const response = await fetch('/admin/system/status');
            const status = await response.json();

            const statusElement = document.getElementById('system-status');
            if (!statusElement) {
                return;
            }

            if (status.bridge.status === 'ok') {
                statusElement.innerHTML =
                    '<i class="fas fa-circle text-success"></i> Система онлайн';
            } else if (status.bridge.status === 'offline') {
                statusElement.innerHTML =
                    '<i class="fas fa-circle text-warning"></i> Bridge офлайн';
            } else {
                statusElement.innerHTML =
                    '<i class="fas fa-circle text-danger"></i> Ошибка системы';
            }
        } catch (error) {
            const statusElement = document.getElementById('system-status');
            if (statusElement) {
                statusElement.innerHTML =
                    '<i class="fas fa-circle text-danger"></i> Нет связи';
            }
            console.error('Status update error:', error);
        }
    }

    startStatusUpdates() {
        setInterval(() => {
            this.updateSystemStatus();
        }, 30000);
    }

    setupFormValidations() {
        const forms = document.querySelectorAll('form[data-validate]');
        forms.forEach((form) => {
            form.addEventListener('submit', (e) => {
                if (!this.validateForm(form)) {
                    e.preventDefault();
                }
            });
        });
    }

    validateForm(form) {
        let isValid = true;
        const inputs = form.querySelectorAll('input[required], select[required]');

        inputs.forEach((input) => {
            if (!input.value.trim()) {
                this.showFieldError(input, 'Это поле обязательно для заполнения');
                isValid = false;
            } else {
                this.clearFieldError(input);
            }
        });

        const emailInputs = form.querySelectorAll('input[type="email"]');
        emailInputs.forEach((input) => {
            if (input.value && !this.isValidEmail(input.value)) {
                this.showFieldError(input, 'Введите корректный email адрес');
                isValid = false;
            }
        });

        return isValid;
    }

    isValidEmail(email) {
        const emailRegex = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
        return emailRegex.test(email);
    }

    showFieldError(input, message) {
        input.classList.add('is-invalid');

        let errorElement = input.parentNode.querySelector('.invalid-feedback');
        if (!errorElement) {
            errorElement = document.createElement('div');
            errorElement.className = 'invalid-feedback';
            input.parentNode.appendChild(errorElement);
        }

        errorElement.textContent = message;
    }

    clearFieldError(input) {
        input.classList.remove('is-invalid');
        const errorElement = input.parentNode.querySelector('.invalid-feedback');
        if (errorElement) {
            errorElement.remove();
        }
    }

    setupToastNotifications() {
        if (!document.getElementById('toast-container')) {
            const container = document.createElement('div');
            container.id = 'toast-container';
            container.className = 'toast-container position-fixed top-0 end-0 p-3';
            container.style.zIndex = '1060';
            document.body.appendChild(container);
        }
    }
}

const adminPanel = new AdminPanel();
