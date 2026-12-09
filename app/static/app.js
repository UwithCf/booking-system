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
  totalBookings: 0,
  pages: 1,
  page: 1,
};

const PAGE_SIZE = 20;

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
      // 「已约」标记来自服务端，不能用分页后的预约列表反推
      if (slot.mine) {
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

function renderBookings(payload) {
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

  // 分页控件：只有一页时完全不渲染，避免占地方
  if (payload && payload.pages > 1) {
    const nav = el('div', 'pager');
    const prev = el('button', 'ghost', '上一页');
    prev.disabled = payload.page <= 1;
    prev.addEventListener('click', () => gotoPage(payload.page - 1));

    const next = el('button', 'ghost', '下一页');
    next.disabled = payload.page >= payload.pages;
    next.addEventListener('click', () => gotoPage(payload.page + 1));

    nav.append(prev);
    nav.append(el('span', 'pageinfo', `${payload.page} / ${payload.pages}（共 ${payload.total} 条）`));
    nav.append(next);
    box.append(nav);
  }
}

function gotoPage(page) {
  state.page = page;
  refresh().catch((err) => toast(err.message, 'error'));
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
  } catch (err) {
    toast(err.message, 'error');
  } finally {
    // 无论成功失败都刷新。失败多半是「已超过签到时间，预约已被释放」，
    // 这时界面上那条预约已经不该存在了；不刷新的话用户会盯着一个
    // 已经不存在的预约反复点签到。
    await refresh().catch((e) => toast(e.message, 'error'));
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
  const qs = new URLSearchParams({
    page: String(state.page),
    per_page: String(PAGE_SIZE),
  });
  if (all) qs.set('all', '1');

  const [avail, bookings] = await Promise.all([
    api('GET', `/api/availability?day=${encodeURIComponent(state.day)}`),
    api('GET', `/api/bookings?${qs}`),
  ]);
  state.rooms = avail.rooms;
  state.bookings = bookings.items;
  state.totalBookings = bookings.total;
  state.pages = bookings.pages;
  renderGrid();
  renderBookings(bookings);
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
    return;
  }
  await renderAdminRooms();
  await refreshSettings();
}

function renderAdminVisibility() {
  $('#admin-card').classList.toggle('hidden', !state.user?.is_admin);
}

async function renderAdminRooms() {
  const box = $('#admin-rooms');
  const rooms = await api('GET', '/api/admin/rooms');
  box.replaceChildren();

  // 关闭时段表单的房间下拉框复用同一份数据：这里每渲染一次房间列表，
  // 就把最新的房间集合同步过去，避免出现「刚建的房间不在下拉框里」。
  const closeSelect = $('#close-room');
  const previous = closeSelect.value;
  closeSelect.replaceChildren();
  for (const room of rooms) {
    if (!room.active) continue; // 停用的房间没有可关闭的时段
    const opt = el('option', '', `${room.name}（${room.building || '未标注'}）`);
    opt.value = String(room.id);
    closeSelect.append(opt);
  }
  if (previous && rooms.some((r) => String(r.id) === previous && r.active)) {
    closeSelect.value = previous;
  }

  $('#close-day').value = state.day || new Date().toISOString().slice(0, 10);

  if (!rooms.length) {
    box.append(el('div', 'empty', '还没有房间。'));
    return;
  }

  for (const room of rooms) {
    const row = el('div', 'admin-room');
    if (!room.active) row.classList.add('inactive');

    const meta = el('div', 'meta');
    meta.append(el('span', 'name', room.name));
    meta.append(el('span', 'sub',
      `${room.building || '未标注'} · ${room.capacity} 座 · `
      + `${String(room.open_period).padStart(2, '0')}:00-${String(room.close_period).padStart(2, '0')}:00`
      + (room.active ? '' : ' · 已停用')));
    row.append(meta);

    const btn = el('button', room.active ? 'ghost' : 'primary',
      room.active ? '停用' : '恢复');
    btn.addEventListener('click', () => toggleRoom(room));
    row.append(btn);
    box.append(row);
  }
}

async function toggleRoom(room) {
  const turningOff = room.active;
  if (turningOff && !confirm(`停用「${room.name}」？\n已有预约不会被取消，但用户不能再预约。`)) {
    return;
  }
  try {
    const res = await api('POST', `/api/admin/rooms/${room.id}/active`, {
      active: !room.active,
    });
    if (turningOff) {
      // affected 是管理员去通知用户的依据，必须说清楚
      toast(res.affected > 0
        ? `已停用，还有 ${res.affected} 条有效预约受影响`
        : '已停用', 'ok');
    } else {
      toast('已恢复', 'ok');
    }
  } catch (err) {
    toast(err.message, 'error');
  } finally {
    // 失败时同样要刷新：比如房间已被别的管理员删掉，界面还挂着一个
    // 点不动的「恢复」按钮，用户会以为是自己网络问题。
    await renderAdminRooms().catch(() => {});
    await refresh().catch(() => {});
  }
}

async function refreshSettings() {
  if (!state.user?.is_admin) return;
  const data = await api('GET', '/api/admin/settings');
  const form = $('#settings-form');
  form.elements.max_advance_days.value = data.max_advance_days;
  form.elements.hold_minutes.value = data.hold_minutes;
  // 把服务端允许的范围同步到 input 的 min/max 上，前端提示和后端校验
  // 用的是同一组数字，改后端常量时前端不用跟着改。
  form.elements.max_advance_days.min = data.limits.max_advance_days.min;
  form.elements.max_advance_days.max = data.limits.max_advance_days.max;
  form.elements.hold_minutes.min = data.limits.hold_minutes.min;
  form.elements.hold_minutes.max = data.limits.hold_minutes.max;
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
      const parts = [`释放 ${res.released} 条超时预约`];
      if (res.completed) parts.push(`结束 ${res.completed} 条已签到预约`);
      toast(parts.join('，'), 'ok');
      await refresh();
      await refreshAdmin();
    } catch (err) {
      toast(err.message, 'error');
    }
  });

  $('#close-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    // submit 按钮的 value 区分「关闭」和「重新开放」两个动作
    const action = e.submitter?.value || 'close';
    const fd = new FormData(e.target);
    const body = {
      room_id: Number(fd.get('room_id')),
      day: String(fd.get('day') || ''),
    };
    const from = fd.get('period_from');
    const to = fd.get('period_to');
    // 起止都填了才转成时段列表；只填一个算输入不完整，提示而不是猜
    if (from !== '' || to !== '') {
      if (from === '' || to === '') {
        toast('起止时段要么都填，要么都留空（表示全天）', 'error');
        return;
      }
      const start = Number(from);
      const end = Number(to);
      if (!(end > start)) {
        toast('结束时段必须大于起始时段', 'error');
        return;
      }
      const periods = [];
      for (let p = start; p < end; p += 1) periods.push(p);
      body.periods = periods;
    }
    try {
      const res = await api(
        'POST',
        action === 'open' ? '/api/admin/slots/open' : '/api/admin/slots/close',
        body,
      );
      const verb = action === 'open' ? '开放' : '关闭';
      toast(res.affected > 0
        ? `已${verb} ${res.closed} 个时段，还有 ${res.affected} 条有效预约受影响`
        : `已${verb} ${res.closed} 个时段`, 'ok');
      await refresh();
    } catch (err) {
      toast(err.message, 'error');
    }
  });

  $('#settings-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      await api('POST', '/api/admin/settings', {
        max_advance_days: Number(fd.get('max_advance_days')),
        hold_minutes: Number(fd.get('hold_minutes')),
      });
      toast('策略已保存', 'ok');
      await loadDays();
      await refresh();
      await refreshSettings();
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

  $('#password-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      await api('POST', '/api/password', {
        old_password: fd.get('old_password'),
        new_password: fd.get('new_password'),
      });
      e.target.reset();
      toast('密码已修改', 'ok');
    } catch (err) {
      // 原密码错、新密码太短都在这里显示，不清空输入让用户可以直接改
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
    state.page = 1; // 换日期回到第一页
    refresh().catch((err) => toast(err.message, 'error'));
  });
  $('#refresh-btn').addEventListener('click', () => {
    refresh().catch((err) => toast(err.message, 'error'));
  });
  $('#show-all').addEventListener('change', () => {
    state.page = 1; // 过滤条件变了，旧页码可能已越界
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
