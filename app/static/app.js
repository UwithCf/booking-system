/* 前端逻辑：原生 JS，无构建步骤。
 *
 * 安全约定（改代码时请保持）：
 * 所有来自服务端的数据（房名、姓名、预约码）一律用 textContent 写入，
 * 或用 document.createElement 构造节点。绝不把数据拼进 innerHTML ——
 * 那些字段是用户可控的，拼字符串等于开放 XSS。
 */

const state = {
  user: null,
  day: null,
  rooms: [],
  bookings: [],
};

const $ = (sel) => document.querySelector(sel);

// ---------------------------------------------------------------- 网络

async function api(method, path, body) {
  const init = { method, headers: {}, credentials: 'same-origin' };
  if (body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  const res = await fetch(path, init);
  let payload = null;
  try {
    payload = await res.json();
  } catch {
    throw new Error('服务器返回了无法解析的内容');
  }
  if (!res.ok || !payload.ok) {
    const msg = payload?.error || `请求失败（${res.status}）`;
    const err = new Error(msg);
    err.code = payload?.code;
    throw err;
  }
  return payload.data;
}

function toast(message, kind = '') {
  const el = $('#toast');
  el.textContent = message;
  el.className = 'toast show ' + kind;
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => { el.className = 'toast ' + kind; }, 2400);
}

// ---------------------------------------------------------------- 渲染

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function renderUser() {
  const box = $('#userbox');
  box.replaceChildren();
  if (!state.user) return;

  box.append(el('span', '', `${state.user.name}（${state.user.student_no}）`));
  const logout = el('button', 'ghost', '退出');
  logout.addEventListener('click', async () => {
    await api('POST', '/api/logout');
    state.user = null;
    boot();
  });
  box.append(logout);
}

function renderGrid() {
  const grid = $('#grid');
  grid.replaceChildren();

  if (!state.rooms.length) {
    grid.append(el('div', 'empty', '暂无可用房间。管理员可在后台添加。'));
    return;
  }

  // 已约的时段，用于标记「我的」
  const mine = new Set(
    state.bookings
      .filter((b) => b.status === 'confirmed' && b.day === state.day)
      .map((b) => `${b.room_name}|${b.period}`)
  );

  for (const room of state.rooms) {
    const row = el('div', 'room-row');
    const head = el('div', 'room-head');
    head.append(el('span', 'room-name', room.name));
    const cap = room.capacity > 1 ? `${room.capacity} 座` : '整间';
    head.append(el('span', 'room-meta', `${room.building || '未标注'} · ${cap} · ${room.kind === 'lab' ? '实验室' : '自习室'}`));
    row.append(head);

    const slots = el('div', 'slots');
    for (const slot of room.slots) {
      const btn = el('button', 'slot');
      btn.append(el('span', 'time', slot.label));

      let stateText;
      let cls = 'slot';
      if (slot.closed) {
        cls += ' closed';
        stateText = '已关闭';
      } else if (slot.full) {
        cls += ' full';
        stateText = '已满';
      } else {
        cls += ' available';
        stateText = `剩 ${slot.capacity - slot.booked}`;
        btn.addEventListener('click', () => book(room.room_id, slot.period));
      }
      if (mine.has(`${room.name}|${slot.period}`)) {
        cls += ' mine';
        stateText += ' · 已约';
      }
      btn.className = cls;
      btn.append(el('span', 'state', stateText));
      btn.disabled = slot.closed || slot.full;
      slots.append(btn);
    }
    row.append(slots);
    grid.append(row);
  }
}

function renderBookings() {
  const box = $('#my-bookings');
  box.replaceChildren();

  if (!state.bookings.length) {
    box.append(el('div', 'empty', '还没有预约。'));
    return;
  }

  const STATUS = {
    confirmed: '已确认',
    cancelled: '已取消',
    released: '已释放（未签到）',
    completed: '已完成',
  };

  for (const b of state.bookings) {
    const item = el('div', 'booking');
    const left = el('div');
    left.append(el('span', 'code', b.code));
    left.append(el('span', 'status', `  ${b.room_name} · ${b.day} ${String(b.period).padStart(2, '0')}:00-${String(b.period + 1).padStart(2, '0')}:00 · ${STATUS[b.status] || b.status}`));
    item.append(left);

    if (b.status === 'confirmed') {
      const actions = el('div', 'actions');
      if (!b.checked_in_at) {
        const checkin = el('button', '', '签到');
        checkin.addEventListener('click', () => doCheckIn(b.id));
        actions.append(checkin);
      }
      const cancel = el('button', 'ghost', '取消');
      cancel.addEventListener('click', () => doCancel(b.id));
      actions.append(cancel);
      item.append(actions);
    }
    box.append(item);
  }
}

// ---------------------------------------------------------------- 动作

async function book(roomId, period) {
  try {
    const data = await api('POST', '/api/bookings', {
      room_id: roomId,
      day: state.day,
      period,
    });
    toast(`预约成功，取书码 ${data.code}`, 'ok');
    await refresh();
  } catch (err) {
    // 失败原因是业务性的（已满 / 重复），直接展示服务端文案即可
    toast(err.message, 'error');
    await refresh();
  }
}

async function doCancel(id) {
  if (!confirm('确定取消这个预约？')) return;
  try {
    await api('DELETE', `/api/bookings/${id}`);
    toast('已取消', 'ok');
    await refresh();
  } catch (err) {
    toast(err.message, 'error');
    await refresh();
  }
}

async function doCheckIn(id) {
  try {
    await api('POST', `/api/bookings/${id}/checkin`);
    toast('签到成功', 'ok');
    await refresh();
  } catch (err) {
    toast(err.message, 'error');
  }
}

// ---------------------------------------------------------------- 加载

async function loadDays() {
  const days = await api('GET', '/api/days');
  const select = $('#day-select');
  select.replaceChildren();
  for (const d of days) {
    const opt = el('option', '', d.label);
    opt.value = d.day;
    select.append(opt);
  }
  if (!state.day) state.day = days[0]?.day;
  select.value = state.day;
}

async function refresh() {
  const all = $('#show-all').checked;
  const [avail, bookings] = await Promise.all([
    api('GET', `/api/availability?day=${encodeURIComponent(state.day)}`),
    api('GET', `/api/bookings${all ? '?all=1' : ''}`),
  ]);
  state.rooms = avail.rooms;
  state.bookings = bookings;
  renderGrid();
  renderBookings();
}

// ---------------------------------------------------------------- 管理

async function refreshAdmin() {
  if (!state.user?.is_admin) return;
  try {
    const stats = await api('GET', '/api/admin/stats');
    const box = $('#admin-stats');
    box.replaceChildren();
    const items = [
      ['有效预约', stats.active_bookings],
      ['累计预约', stats.total_bookings],
      ['注册用户', stats.users],
      ['房间数', stats.rooms],
    ];
    for (const [label, value] of items) {
      const wrap = el('div', 'stat');
      wrap.append(el('span', 'num', String(value)));
      wrap.append(el('span', 'lbl', label));
      box.append(wrap);
    }
  } catch (err) {
    toast(err.message, 'error');
  }
}

function renderAdminVisibility() {
  $('#admin-card').classList.toggle('hidden', !state.user?.is_admin);
}

function bindAdmin() {
  $('#room-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const data = Object.fromEntries(new FormData(e.target).entries());
    try {
      await api('POST', '/api/admin/rooms', data);
      toast('房间已创建', 'ok');
      e.target.reset();
      await refresh();
      await refreshAdmin();
    } catch (err) {
      toast(err.message, 'error');
    }
  });

  $('#release-btn').addEventListener('click', async () => {
    try {
      const res = await api('POST', '/api/admin/release-expired');
      toast(`已释放 ${res.released} 条超时预约`, 'ok');
      await refresh();
      await refreshAdmin();
    } catch (err) {
      toast(err.message, 'error');
    }
  });
}


function boot() {
  renderUser();
  const loggedIn = Boolean(state.user);
  $('#auth-view').classList.toggle('hidden', loggedIn);
  $('#main-view').classList.toggle('hidden', !loggedIn);
  renderAdminVisibility();
  if (loggedIn) {
    loadDays()
      .then(refresh)
      .then(refreshAdmin)
      .catch((err) => toast(err.message, 'error'));
  }
}

// ---------------------------------------------------------------- 绑定

function bindTabs() {
  for (const tab of document.querySelectorAll('.tab')) {
    tab.addEventListener('click', () => {
      for (const t of document.querySelectorAll('.tab')) t.classList.remove('active');
      tab.classList.add('active');
      const target = tab.dataset.tab;
      $('#login-form').classList.toggle('hidden', target !== 'login');
      $('#register-form').classList.toggle('hidden', target !== 'register');
    });
  }
}

function bindForms() {
  $('#login-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      state.user = await api('POST', '/api/login', {
        student_no: fd.get('student_no'),
        password: fd.get('password'),
      });
      e.target.reset();
      boot();
    } catch (err) {
      toast(err.message, 'error');
    }
  });

  $('#register-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      state.user = await api('POST', '/api/register', {
        student_no: fd.get('student_no'),
        name: fd.get('name'),
        password: fd.get('password'),
      });
      e.target.reset();
      boot();
      toast('注册成功', 'ok');
    } catch (err) {
      toast(err.message, 'error');
    }
  });
}

async function init() {
  bindTabs();
  bindForms();
  bindAdmin();

  $('#day-select').addEventListener('change', (e) => {
    state.day = e.target.value;
    refresh().catch((err) => toast(err.message, 'error'));
  });
  $('#refresh-btn').addEventListener('click', () => {
    refresh().catch((err) => toast(err.message, 'error'));
  });
  $('#show-all').addEventListener('change', () => {
    refresh().catch((err) => toast(err.message, 'error'));
  });

  try {
    state.user = await api('GET', '/api/me');
  } catch {
    state.user = null;
  }
  boot();
}

document.addEventListener('DOMContentLoaded', init);
