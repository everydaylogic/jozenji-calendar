// 画面は保存分をすぐ出して裏で更新、データはネットを優先（つながらないときだけ前回の内容）
// 公開版（/jozenji-calendar/）と Claude版（/jozenji-display/）は同じ everydaylogic.github.io の上にあり、
// 保存場所（Cache Storage）を共有している。相手の保存分を消さないよう、名前に自分の場所を入れ、自分の古い分だけ消す。
const SCOPE = new URL(self.registration.scope).pathname;          // 例 '/jozenji-calendar/'
const PREFIX = 'jz:' + SCOPE;
const CACHE = PREFIX + 'v4';
const LEGACY = { '/jozenji-calendar/': ['jozenji-calendar-v3'], '/jozenji-display/': ['jozenji-display-v2'] }[SCOPE] || [];
const SHELL = ['./', 'index.html', 'calendar.html', 'manifest.webmanifest', 'icon-192.png'];

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});
self.addEventListener('activate', e => {
  e.waitUntil(caches.keys()
    .then(keys => Promise.all(keys.filter(k => k !== CACHE && (k.startsWith(PREFIX) || LEGACY.includes(k)))
      .map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
// 今日・月間の画面を裏で取り直して保存する。ブラウザ側の一時保存（GitHub は10分ほど持つ）を使わず、必ず確かめに行く。
// トップ（./）と index.html は同じものなので1回だけ取って両方に入れる。続けて行き来したときは1分に1回まで
let lastRefresh = 0;
const refreshPages = () => {
  if (Date.now() - lastRefresh < 60e3) return Promise.resolve();
  lastRefresh = Date.now();
  const at = u => new URL(u, self.registration.scope).href;
  return caches.open(CACHE).then(c => Promise.all([
    fetch(at('index.html'), { cache: 'no-cache' }).then(res => { if (res.ok) return Promise.all([c.put(at('index.html'), res.clone()), c.put(at('./'), res)]); }).catch(() => {}),
    fetch(at('calendar.html'), { cache: 'no-cache' }).then(res => { if (res.ok) return c.put(at('calendar.html'), res); }).catch(() => {}),
  ]));
};
self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET' || new URL(req.url).origin !== location.origin) return;
  // 予定などのデータ（.json）は画面側が自分で前回の分を覚えている。ここで古い保存分を「取れた」ことにして返すと、
  // 画面が圏外に気づけず「オフライン」と出せないので、手を出さない
  if (new URL(req.url).pathname.endsWith('.json')) return;
  const key = new URL(req.url); key.search = '';
  const fromNet = () => fetch(req).then(res => {
    if (res.ok) { const copy = res.clone(); caches.open(CACHE).then(c => c.put(key.href, copy)); }
    return res;
  });
  // 画面（今日・月間）は、保存してあるものをすぐ出し、裏で今日・月間の両方を取り直して保存し直す。
  // 今日⇔月間の行き来で通信を待たずに済む。ページを直したときは、1回開いたあと、次の切り替えから両方とも新しくなる
  if (req.mode === 'navigate') {
    e.respondWith(caches.open(CACHE).then(c => c.match(key.href).then(hit => {
      if (hit) { e.waitUntil(refreshPages()); return hit; }
      e.waitUntil(refreshPages());
      return fromNet().catch(() => c.match(new URL('index.html', self.registration.scope).href));
    })));
    return;
  }
  // 予定のデータなどは、ネットを優先し、つながらないときだけ前回の内容を使う
  e.respondWith(fromNet().catch(() => caches.open(CACHE).then(c => c.match(key.href).then(r => r || c.match(new URL('index.html', self.registration.scope).href)))));
});
