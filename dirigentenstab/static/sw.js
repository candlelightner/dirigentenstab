// Push notifications only: nothing is cached and no request is intercepted.
self.addEventListener('push', event => {
  const agent = event.data?.json().agent || 'An agent';
  event.waitUntil(self.registration.showNotification(agent + ' needs your decision',
    {tag: 'approval:' + agent, renotify: true, icon: '/icon.png', data: agent}));
});
self.addEventListener('notificationclick', event => {
  event.notification.close();
  event.waitUntil(self.clients.openWindow('/?approval=' + encodeURIComponent(event.notification.data)));
});
