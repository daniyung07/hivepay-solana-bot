/* Solabort Service Worker - True Background Chrome Web Push */

self.addEventListener('install', (event) => {
    self.skipWaiting();
});

self.addEventListener('activate', (event) => {
    event.waitUntil(self.clients.claim());
});

self.addEventListener('push', (event) => {
    let payload = {};
    if (event.data) {
        try {
            payload = event.data.json() || {};
        } catch (err) {
            payload = { body: event.data.text() || '' };
        }
    }

    const title = String(payload.title || 'Solabort Alert');
    const body = String(payload.body || 'Tap to view activity or approve transaction.');
    const targetUrl = String(payload.url || '/dashboard/transfers');
    const kind = String(payload.kind || 'alert');
    const txId = String(payload.tx_id || '');
    const tag = String(payload.tag || (txId ? `solabort-sign-${txId}` : 'solabort-alert'));
    const requireInteraction = payload.requireInteraction !== undefined
        ? Boolean(payload.requireInteraction)
        : kind === 'pending_signature';

    const options = {
        body,
        icon: '/favicon.ico',
        badge: '/favicon.ico',
        tag,
        renotify: true,
        requireInteraction,
        data: {
            url: targetUrl,
            tx_id: txId,
            kind,
        },
    };

    event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', (event) => {
    event.notification.close();
    const data = (event.notification && event.notification.data) || {};
    const rawUrl = String(data.url || '/dashboard/transfers');
    const targetUrl = new URL(rawUrl, self.location.origin).href;

    event.waitUntil((async () => {
        const allClients = await self.clients.matchAll({
            type: 'window',
            includeUncontrolled: true,
        });
        for (const client of allClients) {
            if (!client.url || !client.url.startsWith(self.location.origin)) {
                continue;
            }
            if (typeof client.navigate === 'function' && client.url !== targetUrl) {
                try {
                    await client.navigate(targetUrl);
                } catch (e) {}
            }
            if (typeof client.focus === 'function') {
                return client.focus();
            }
        }
        if (self.clients.openWindow) {
            return self.clients.openWindow(targetUrl);
        }
        return null;
    })());
});
