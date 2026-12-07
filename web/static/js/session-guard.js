// Session guard: when the admin session expires, the backend answers 401 for
// fetch() calls (browser navigations get a 303 to /admin/login, which fetch()
// reports as a redirected response). Redirect the page to the login form in
// both cases; every other response passes through untouched.
(function () {
    'use strict';

    var LOGIN_URL = '/admin/login';
    var originalFetch = window.fetch;
    if (typeof originalFetch !== 'function') {
        return;
    }

    function isLoginRedirect(response) {
        if (!response || !response.redirected || !response.url) {
            return false;
        }
        try {
            return new URL(response.url, window.location.href).pathname === LOGIN_URL;
        } catch (e) {
            return response.url.indexOf(LOGIN_URL) !== -1;
        }
    }

    window.fetch = function () {
        return originalFetch.apply(this, arguments).then(function (response) {
            if (response && (response.status === 401 || isLoginRedirect(response))) {
                window.location.href = LOGIN_URL;
            }
            return response;
        });
    };
})();
