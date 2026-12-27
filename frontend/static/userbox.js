// Account button at the bottom of the side menu: who is signed in, and Log out.
addEventListener('load', async () => {
  const nav = document.querySelector('#side');
  if (!nav) return;
  // Buttons are in the menu from the start; take away the ones this person may not use.
  const drop = name => nav.querySelector(`a[href="/${name}"]`)?.remove();
  fetch('/archive').then(x => { if (x.status === 403 || x.status === 404) drop('archive'); });
  const r = await fetch('/auth/me').catch(() => null);
  if (!r || !r.ok) return;
  const u = await r.json();
  if (u.role !== 'admin') drop('system');
  if (nav.querySelector('#me, #acct')) return;
  const me = document.createElement('button');
  me.id = 'acct'; me.type = 'button'; me.title = u.username;
  me.setAttribute('aria-label', 'Your account'); me.textContent = u.username.charAt(0).toUpperCase();
  me.style.cssText = 'margin-top:auto;flex:none;width:48px;height:48px;border:0;border-radius:50%;padding:0;font:600 19px system-ui;color:#fff;cursor:pointer;background:linear-gradient(135deg,#ff9a3d,#ff4d8d)';
  const box = document.createElement('div');
  box.hidden = true;
  box.style.cssText = 'position:absolute;left:92px;bottom:0;width:max-content;padding:16px;border-radius:16px;background:#101a44;color:#fff;border:1px solid rgba(110,150,255,.35);font:14px system-ui';
  const who = document.createElement('p');
  who.textContent = `${u.username} (${u.role})`;
  const out = document.createElement('button');
  out.type = 'button'; out.textContent = 'Log out';
  out.style.cssText = 'font:inherit;color:#fff;background:#18245a;border:1px solid rgba(120,160,255,.4);border-radius:10px;padding:6px 12px;cursor:pointer';
  out.onclick = async () => {
    await fetch('/auth/logout', { method: 'POST', headers: { 'x-clipstage-csrf': '1' } }).catch(() => {});
    location.href = '/';
  };
  box.append(who, out);
  me.onclick = e => { e.stopPropagation(); box.hidden = !box.hidden; };
  box.onclick = e => e.stopPropagation();
  addEventListener('click', () => { box.hidden = true; });
  nav.append(me, box);
});
