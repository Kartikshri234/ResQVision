/* Common screens: splash, onboarding, login, forgot password, OTP, profile, settings, notifications. */
(function () {
  const { esc, icon } = SC;
  const logo = (cls) => `<div class="logo ${cls || ''}">${icon('resq')}</div>`;
  const authWrap = (inner) => `<div class="auth-wrap"><div class="authpage">${inner}</div></div>`;

  /* 1. Splash */
  SC.route('/', {
    public: true, chrome: false,
    render: async () => `<div class="splash">${logo()}<h1>ResQVision</h1><p style="color:#CBD5E1">AI road accident detection &amp; emergency response</p><div class="spinner" style="border-color:rgba(255,255,255,.25);border-top-color:#fff;margin-top:24px"></div></div>`,
    mount: () => {
      const desktop = window.innerWidth >= 900;
      setTimeout(() => {
        if ((location.hash || '#/') !== '#/' && location.hash !== '') return;
        if (SC.state.user) SC.go(SC.homeFor());
        else SC.go(SC.store.get('onboarded') || desktop ? '/login' : '/onboarding');
      }, desktop ? 0 : 1100);
    },
  });

  /* 2. Onboarding */
  const SLIDES = [
    ['camera', 'Detect accidents automatically', 'AI watches CCTV and video feeds, spots collisions in seconds and keeps the evidence.'],
    ['bell', 'Alert the right responders', 'Nearby police stations and hospitals are notified at once with location, severity and photos.'],
    ['activity', 'Coordinate every response', 'Accept, dispatch teams and ambulances, and track each incident until it is resolved.'],
  ];
  SC.state.onb = 0;
  SC.route('/onboarding', {
    public: true, chrome: false,
    render: async () => {
      const i = SC.state.onb; const s = SLIDES[i];
      return `<div class="onb"><div class="row between"><span class="muted bold">ResQVision</span><a data-act="onb-skip" class="bold">Skip</a></div>
        <div class="art"><div>${icon(s[0])}</div></div>
        <h1 class="center">${esc(s[1])}</h1><p class="muted center mt12">${esc(s[2])}</p>
        <div class="dots">${SLIDES.map((_, k) => `<i class="${k === i ? 'on' : ''}"></i>`).join('')}</div>
        <button class="btn" data-act="onb-next">${i === SLIDES.length - 1 ? 'Get started' : 'Next'}</button></div>`;
    },
  });
  SC.actions['onb-next'] = () => { if (SC.state.onb >= SLIDES.length - 1) { SC.state.onb = 0; SC.store.set('onboarded', true); SC.go('/login'); } else { SC.state.onb++; SC.render(); } };
  SC.actions['onb-skip'] = () => { SC.state.onb = 0; SC.store.set('onboarded', true); SC.go('/login'); };

  /* 3. Login (username or e-mail) */
  SC.route('/login', {
    public: true, chrome: false,
    render: async () => authWrap(`<div class="auth-head">${logo('sm')}<div><h1>ResQVision</h1><p class="muted small">Accident detection &amp; dispatch</p></div></div>
      <h2 class="mt24">Sign in</h2><p class="muted small mt8">Enter your credentials to access your dashboard.</p>
      <form data-form="login" class="mt16">
        ${SC.ui.field({ label: 'Username or email', name: 'username', required: true, autocomplete: 'username', placeholder: 'e.g. police_cp' })}
        ${SC.ui.field({ label: 'Password', name: 'password', type: 'password', required: true, autocomplete: 'current-password', placeholder: 'Your password' })}
        <div class="row between mb8"><a data-go="/forgot" class="small bold">Forgot password?</a></div>
        <button class="btn mt8" type="submit">Sign in</button></form>
      <div class="mt16" style="padding-top:14px;border-top:1px solid var(--line)">
        <a class="btn light" data-go="/report">${icon('alert', 'sm')} Report a road accident (SOS)</a>
      </div>
      <p class="center tiny muted mt16">Accounts are issued by your system administrator.</p>`),
  });
  SC.forms.login = (form) => SC.run(form.querySelector('button[type=submit]'), async () => {
    const d = SC.formData(form);
    const user = await SC.api('/auth/login/', { method: 'POST', body: { username: d.username, password: d.password }, auth: false });
    SC.setSession(user);
    SC.afterLogin();
    SC.go(SC.homeFor());
  });

  /* 3a. Public SOS accident report */
  SC.route('/report', {
    public: true, chrome: false,
    render: async () => authWrap(`<a data-go="/login" class="row small bold">${icon('back', 'sm')} Back to sign in</a>
      <h2 class="mt16">Report a Road Accident</h2>
      <p class="muted small mt8">Reports go directly to the administrator verification queue before emergency dispatch.</p>
      <form data-form="sos-report" class="mt16">
        ${SC.ui.field({ label: 'Location / Landmark', name: 'location', required: true, placeholder: 'e.g. Ring Road near AIIMS flyover' })}
        <div class="btnrow mb8"><button type="button" class="btn sm light" data-act="sos-gps">${icon('pin', 'sm')} Use my GPS location</button></div>
        <div class="grid2">
          ${SC.ui.field({ label: 'Latitude', name: 'latitude', type: 'number', step: 'any', required: true, placeholder: '28.6139' })}
          ${SC.ui.field({ label: 'Longitude', name: 'longitude', type: 'number', step: 'any', required: true, placeholder: '77.2090' })}
        </div>
        <div class="grid2">
          ${SC.ui.field({ label: 'Severity', name: 'severity', type: 'select', value: 'high', options: [['high', 'High'], ['medium', 'Medium'], ['low', 'Low']] })}
          ${SC.ui.field({ label: 'People involved', name: 'people_count', type: 'number', min: 0, value: 1 })}
        </div>
        ${SC.ui.field({ label: 'Accident type', name: 'accident_type', placeholder: 'e.g. Car collision' })}
        ${SC.ui.field({ label: 'Vehicles', name: 'vehicles', placeholder: 'e.g. Car, Motorcycle' })}
        <div class="grid2">
          ${SC.ui.field({ label: 'Your name (optional)', name: 'reporter_name', placeholder: 'Citizen' })}
          ${SC.ui.field({ label: 'Phone (optional)', name: 'reporter_phone', type: 'tel' })}
        </div>
        ${SC.ui.field({ label: 'Details (optional)', name: 'description', type: 'textarea', placeholder: 'What happened?' })}
        <label class="fld">Photo evidence (optional)<input type="file" name="snapshot" accept="image/jpeg,image/png,image/webp"></label>
        <button class="btn red mt8" type="submit">${icon('alert', 'sm')} Submit SOS report</button>
      </form>`),
  });
  SC.actions['sos-gps'] = (el) => {
    if (!navigator.geolocation) { SC.toast('Geolocation is not supported in this browser.', 'error'); return; }
    el.disabled = true;
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        const f = document.querySelector('form[data-form="sos-report"]');
        if (f) {
          f.latitude.value = pos.coords.latitude.toFixed(6);
          f.longitude.value = pos.coords.longitude.toFixed(6);
        }
        SC.toast('Location captured', 'success');
        el.disabled = false;
      },
      () => { SC.toast('Could not get GPS location. Enter coordinates manually.', 'error'); el.disabled = false; },
      { enableHighAccuracy: true, timeout: 8000 }
    );
  };
  SC.forms['sos-report'] = (form) => SC.run(form.querySelector('button[type=submit]'), async () => {
    const fd = new FormData(form);
    const res = await SC.api('/report/', { method: 'POST', form: fd, auth: false });
    SC.toast(`Report ${res.accident_id} submitted for verification`, 'success', 7000);
    SC.go('/login');
  });

  /* 5. Forgot password -> 6. OTP -> reset */
  SC.route('/forgot', {
    public: true, chrome: false,
    render: async () => authWrap(`<a data-go="/login" class="row small bold">${icon('back', 'sm')} Back to sign in</a><h2 class="mt16">Forgot password?</h2>
      <p class="muted small mt8">Enter your username, email or phone and we will issue a 6-digit verification code.</p>
      <form data-form="forgot" class="mt24">${SC.ui.field({ label: 'Username, email or phone', name: 'identifier', required: true })}<button class="btn" type="submit">Send code</button></form>`),
  });
  SC.forms.forgot = (form) => SC.run(form.querySelector('button[type=submit]'), async () => {
    const d = SC.formData(form);
    const res = await SC.api('/auth/forgot-password/', { method: 'POST', body: { identifier: d.identifier }, auth: false });
    SC.state.resetId = d.identifier;
    try { sessionStorage.setItem('rv_resetId', d.identifier); } catch (e) {}
    SC.toast(res.dev_otp ? `Development mode - your code is ${res.dev_otp}` : res.detail, 'success', 9000);
    SC.go('/otp');
  });
  SC.route('/otp', {
    public: true, chrome: false,
    render: async () => {
      const id = SC.state.resetId || (() => { try { return sessionStorage.getItem('rv_resetId'); } catch (e) { return ''; } })();
      if (!id) { setTimeout(() => SC.go('/forgot'), 0); return ''; }
      SC.state.resetId = id;
      return authWrap(`<a data-go="/forgot" class="row small bold">${icon('back', 'sm')} Back</a><h2 class="mt16">Verify your code</h2>
      <p class="muted small mt8">Enter the 6-digit code for <b>${esc(id)}</b>. In development it is shown on screen and printed in the server console.</p>
      <form data-form="otp" class="mt24"><label class="fld">Verification code<input class="otp-input" name="code" inputmode="numeric" maxlength="6" pattern="[0-9]{6}" required autocomplete="one-time-code"></label>
      <button class="btn" type="submit">Verify</button></form>`);
    },
  });
  SC.forms.otp = (form) => SC.run(form.querySelector('button[type=submit]'), async () => {
    const code = SC.formData(form).code;
    await SC.api('/auth/verify-otp/', { method: 'POST', body: { identifier: SC.state.resetId, code }, auth: false });
    SC.state.resetCode = code;
    try { sessionStorage.setItem('rv_resetCode', code); } catch (e) {}
    SC.go('/reset');
  });
  SC.route('/reset', {
    public: true, chrome: false,
    render: async () => {
      const id = SC.state.resetId || (() => { try { return sessionStorage.getItem('rv_resetId'); } catch (e) { return ''; } })();
      const code = SC.state.resetCode || (() => { try { return sessionStorage.getItem('rv_resetCode'); } catch (e) { return ''; } })();
      if (!id || !code) { setTimeout(() => SC.go('/forgot'), 0); return ''; }
      SC.state.resetId = id; SC.state.resetCode = code;
      return authWrap(`<h2>Set a new password</h2><p class="muted small mt8">Choose a strong password of at least 8 characters.</p>
      <form data-form="reset" class="mt24">${SC.ui.field({ label: 'New password', name: 'p1', type: 'password', required: true, autocomplete: 'new-password' })}${SC.ui.field({ label: 'Confirm password', name: 'p2', type: 'password', required: true, autocomplete: 'new-password' })}<button class="btn" type="submit">Update password</button></form>`);
    },
  });
  SC.forms.reset = (form) => SC.run(form.querySelector('button[type=submit]'), async () => {
    const d = SC.formData(form);
    if (d.p1 !== d.p2) throw new Error('Passwords do not match.');
    const res = await SC.api('/auth/reset-password/', { method: 'POST', body: { identifier: SC.state.resetId, code: SC.state.resetCode, new_password: d.p1 }, auth: false });
    try { sessionStorage.removeItem('rv_resetId'); sessionStorage.removeItem('rv_resetCode'); } catch (e) {}
    SC.toast(res.detail, 'success');
    SC.go('/login');
  });

  /* 7. Profile */
  SC.route('/profile', {
    title: 'Profile', tab: '/profile',
    render: async () => {
      const u = SC.state.user;
      const org = u.police_station_name || u.hospital_name || '';
      const roleLabel = { admin: 'Administrator', police: 'Police', hospital: 'Hospital', ambulance: 'Ambulance' }[u.role];
      return `<div class="cols2">
        <div>
          <div class="card center"><div class="avatar">${esc(SC.fmt.initials(u.full_name))}</div><h2 class="mt12">${esc(u.full_name)}</h2><p class="muted small">${esc(u.email || u.username)}</p>
            <div class="row wrap mt12" style="justify-content:center"><span class="badge">${esc(roleLabel)}</span>${org ? `<span class="badge gray">${esc(org)}</span>` : ''}</div></div>
          <div class="card mt16"><dl class="kv"><dt>Username</dt><dd>${esc(u.username)}</dd><dt>Phone</dt><dd>${esc(u.phone || '-')}</dd><dt>Member since</dt><dd>${SC.fmt.dt(u.date_joined)}</dd></dl></div>
        </div>
        <div>
          <div class="card menu">
            <div class="mi" data-act="edit-profile">${icon('edit')}<span class="grow">Edit profile</span>${icon('chevron')}</div>
            <div class="mi" data-act="change-password">${icon('lock')}<span class="grow">Change password</span>${icon('chevron')}</div>
            <a data-go="/settings">${icon('settings')}<span class="grow">Preferences</span>${icon('chevron')}</a>
            ${u.role === 'admin' ? `<a data-go="/admin/settings">${icon('server')}<span class="grow">System settings</span>${icon('chevron')}</a>` : ''}
            <div class="mi" data-act="logout" style="color:var(--red)">${icon('logout')}<span class="grow">Sign out</span></div>
          </div>
        </div>
      </div>`;
    },
  });
  SC.actions['edit-profile'] = () => {
    const u = SC.state.user;
    SC.formModal({
      title: 'Edit profile', submit: 'Save changes', values: { first_name: u.first_name, last_name: u.last_name, email: u.email, phone: u.phone },
      fields: [{ label: 'First name', name: 'first_name', required: true }, { label: 'Last name', name: 'last_name' }, { label: 'Email', name: 'email', type: 'email' }, { label: 'Phone', name: 'phone', type: 'tel' }],
      onSubmit: async (d) => { SC.state.user = await SC.patch('/auth/me/', d); SC.toast('Profile updated', 'success'); SC.render(); },
    });
  };
  SC.actions['change-password'] = () => SC.formModal({ title: 'Change password', submit: 'Update password', fields: [{ label: 'Current password', name: 'old_password', type: 'password', required: true }, { label: 'New password', name: 'new_password', type: 'password', required: true }], onSubmit: async (d) => { await SC.post('/auth/change-password/', d); SC.toast('Password changed', 'success'); } });

  /* 8. Settings (per-device preferences) */
  SC.route('/settings', {
    title: 'Preferences', back: '/profile', tab: '/profile',
    render: async () => {
      const row = (key, label, sub, def) => `<div class="row between" style="padding:12px 0;border-bottom:1px solid var(--line)"><div><div class="bold">${label}</div><div class="small muted">${sub}</div></div><label class="switch"><input type="checkbox" data-pref="${key}" ${SC.store.get(key, def) ? 'checked' : ''}><span></span></label></div>`;
      return `<div class="card">${row('sound', 'Alert sound', 'Play a tone when a new emergency alert arrives', true)}${row('live', 'Auto-refresh', 'Keep lists and dashboards updated every few seconds', true)}${row('desktop_notif', 'Desktop notifications', 'Show OS browser notifications for incoming emergency alerts', false)}</div>
        <div class="card mt16"><h3>About</h3><p class="small muted mt8">ResQVision &middot; AI-based road accident detection and emergency response. AI severity values are estimates, not confirmed medical assessments.</p>
        ${SC.state.user.role === 'admin' ? `<a class="btn light mt12" href="/admin/" target="_blank">Open Django admin</a>` : ''}</div>`;
    },
    mount: (el) => el.querySelectorAll('[data-pref]').forEach((c) => (c.onchange = async () => {
      if (c.dataset.pref === 'desktop_notif' && c.checked && 'Notification' in window && Notification.permission !== 'granted') {
        const perm = await Notification.requestPermission();
        if (perm !== 'granted') { c.checked = false; SC.toast('Browser notification permission was denied.', 'error'); return; }
      }
      SC.store.set(c.dataset.pref, c.checked);
      SC.toast('Preference saved', 'success');
    })),
  });

  /* 9. Notifications */
  SC.state.notifFilter = 'all';
  SC.route('/notifications', {
    title: 'Notifications', tab: '/notifications', live: 10000,
    render: async () => {
      const res = await SC.get('/notifications/');
      const filter = SC.state.notifFilter || 'all';
      const list = filter === 'unread' ? res.items.filter((n) => !n.is_read) : res.items;
      SC.state.unread = res.unread; SC.updateBadges();
      const alertish = (n) => n.title.indexOf('🚨') === 0;
      return `<div class="toolbar"><div class="chips" style="padding:0"><span class="chip ${filter === 'all' ? 'active' : ''}" data-act="notif-filter" data-val="all">All (${res.items.length})</span><span class="chip ${filter === 'unread' ? 'active' : ''}" data-act="notif-filter" data-val="unread">Unread (${res.unread})</span></div>${res.unread ? '<button class="btn sm light" data-act="read-all">Mark all read</button>' : ''}</div>
        <div class="list">${list.length ? list.map((n) => `<div class="card clickable notif ${n.is_read ? '' : 'unread'}" data-act="open-notif" data-id="${n.id}" data-acc="${n.accident_id || ''}">
          <div class="row" style="align-items:flex-start"><span style="color:${alertish(n) ? 'var(--red)' : 'var(--navy)'}">${icon(alertish(n) ? 'alert' : 'info')}</span>
          <div class="grow"><div class="row between"><b class="small">${esc(n.title)}</b><span class="tiny muted">${SC.fmt.ago(n.created_at)}</span></div>
          <div class="small muted mt8">${esc(n.message)}</div></div></div></div>`).join('') : SC.ui.empty(filter === 'unread' ? 'No unread notifications' : 'No notifications', 'New emergency alerts will appear here.', 'bell')}</div>`;
    },
  });
  SC.actions['notif-filter'] = (el) => { SC.state.notifFilter = el.dataset.val; SC.render(); };
  SC.actions['read-all'] = async () => { await SC.post('/notifications/read/'); SC.state.unread = 0; SC.render(); };
  SC.actions['open-notif'] = async (el) => {
    SC.post(`/notifications/${el.dataset.id}/read/`).catch(() => {});
    if (el.dataset.acc) SC.go('/accident/' + el.dataset.acc);
    else el.classList.remove('unread');
  };
})();
