// لا يوجد أي تخزين مؤقت: كل الصفحات والبيانات من السيرفر مباشرة
self.addEventListener('install', () => self.skipWaiting());

self.addEventListener('activate', event => {
  event.waitUntil(caches.keys()
    .then(keys => Promise.all(keys.map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener('fetch', event => {
  if (event.request.mode !== 'navigate' || event.request.method !== 'GET') return;
  event.respondWith(fetch(event.request).catch(() => new Response(
    '<!doctype html><html lang="ar" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><body style="background:#080C13;color:#fff;font-family:sans-serif;text-align:center;padding:40px"><h2>لا يوجد اتصال بالإنترنت</h2><a href="/" style="color:#238BFA">إعادة المحاولة</a></body></html>',
    { headers: { 'Content-Type': 'text/html; charset=utf-8' } })));
});

self.addEventListener('push', event => {
  let data = {};
  try { data = event.data.json(); }
  catch (e) { data = { body: event.data ? event.data.text() : 'لديك إشعار جديد' }; }
  event.waitUntil(self.registration.showNotification(data.title || 'YNOVA STORE', {
    body: data.body || '', icon: '/icon-512.png', data: { url: data.url || '/notifications' }
  }));
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  const url = (event.notification.data && event.notification.data.url) || '/notifications';
  event.waitUntil(clients.matchAll({ type: 'window', includeUncontrolled: true }).then(list => {
    for (const client of list) {
      if ('focus' in client) { client.navigate(url); return client.focus(); }
    }
    return clients.openWindow(url);
  }));
});
